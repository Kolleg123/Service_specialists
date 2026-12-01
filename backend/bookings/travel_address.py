"""Resolve a building via Yandex HTTP Geocoder and sign the booking selection."""
import json
import re
import time
from collections import Counter
from threading import Lock
from urllib.parse import urlencode
from urllib.request import urlopen

from itsdangerous import BadData, URLSafeTimedSerializer


KIROV_CENTER = (58.6035, 49.6679)


class AddressError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class MapsUnavailable(Exception):
    pass


def manual_address(value):
    if (not isinstance(value, str) or not 5 <= len(value.strip()) <= 250
            or not any(char.isalpha() for char in value)
            or re.search(r'[<>\x00-\x1f\x7f]', value)
            or not re.search(r'\d|\S\s+\S', value.strip())):
        raise AddressError('Укажите адрес выезда: город, улицу и дом или уточнённый адрес объекта (5–250 символов)')
    return value.strip()


def coordinates(value):
    if (not isinstance(value, (list, tuple)) or len(value) != 2 or
            not all(type(number) in (float, int) and -bound <= number <= bound
                    for number, bound in zip(value, (90, 180)))):
        raise AddressError('Выберите точку на карте')
    return value


class TravelAddresses:
    def __init__(self, app):
        self.map_key = app.config['YANDEX_MAPS_JS_KEY'] if app.config['YANDEX_GEOCODER_KEY'] else ''
        self.geocoder_key = app.config['YANDEX_GEOCODER_KEY']
        self.signer = URLSafeTimedSerializer(app.secret_key, salt='travel-address-v1')
        self.minute = -1
        self.requests = Counter()
        self.lock = Lock()

    def lookup(self, data, ip):
        if not self.map_key or data.get('map_load_failed') is True:
            # Browser-side script or connectivity failures are only observable by that browser.
            return self.fallback()
        reverse = 'coordinates' in data
        if reverse:
            lat, lon = coordinates(data['coordinates'])
            params = {'geocode': f'{lon:.7f},{lat:.7f}', 'kind': 'house'}
        else:
            query = data.get('query')
            if not isinstance(query, str) or not 3 <= len(query.strip()) <= 250:
                raise AddressError('Введите улицу и номер дома для поиска')
            lat, lon = KIROV_CENTER
            params = {'geocode': query.strip(), 'll': f'{lon},{lat}', 'spn': '0.5,0.5', 'rspn': '0'}
        self.check_limit(ip)
        try:
            address, point = self.geocode(params)
        except MapsUnavailable:
            return self.fallback()
        return {'available': True, 'address': address, 'coordinates': point,
                'token': self.signer.dumps({'address': address})}

    def check_limit(self, ip):
        minute = int(time.monotonic() // 60)
        with self.lock:
            if self.minute != minute:
                self.minute = minute
                self.requests.clear()
            if self.requests[None] >= 180 or self.requests[ip] >= 30:
                raise AddressError('Слишком много запросов к карте. Попробуйте через минуту.', 429)
            self.requests[None] += 1
            self.requests[ip] += 1

    def fallback(self):
        return {'available': False, 'token': self.signer.dumps({'manual': True})}

    def geocode(self, params):
        query = urlencode({**params, 'apikey': self.geocoder_key, 'lang': 'ru_RU', 'format': 'json', 'results': 1})
        try:
            with urlopen('https://geocode-maps.yandex.ru/v1/?' + query, timeout=4) as response:
                payload = json.loads(response.read(256 * 1024))
            members = payload['response']['GeoObjectCollection']['featureMember']
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise MapsUnavailable from error
        failure = 'Не удалось определить точный адрес. Укажите улицу и номер дома или выберите здание на карте.'
        if not members:
            raise AddressError(failure)
        try:
            result = members[0]['GeoObject']
            metadata = result['metaDataProperty']['GeocoderMetaData']
            address = manual_address(metadata['text'])
            house = any(part['kind'] == 'house' and part['name'].strip() for part in metadata['Address']['Components'])
            lon, lat = map(float, result['Point']['pos'].split())
            point = coordinates((lat, lon))
            if metadata['kind'] == 'house' and metadata['precision'] == 'exact' and house:
                return address, point
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            pass
        raise AddressError(failure)

    def validate(self, address, token):
        if not self.map_key and not token:
            return manual_address(address), 'manual'
        try:
            proof = self.signer.loads(token, max_age=2 * 60 * 60) if isinstance(token, str) and len(token) <= 1500 else {}
        except BadData as error:
            raise AddressError('Проверка адреса устарела. Выберите адрес заново.') from error
        if proof.get('manual') is True:
            return manual_address(address), 'manual'
        if address and proof.get('address') == address:
            return address, 'geocoded'
        raise AddressError('Выберите и проверьте адрес выезда на карте')
