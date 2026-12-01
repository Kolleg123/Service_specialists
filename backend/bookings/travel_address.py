"""Resolve a building via Yandex HTTP Geocoder and sign the booking selection."""
import json
import re
import time
from collections import Counter
from math import cos, hypot, radians
from threading import Lock
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from itsdangerous import BadData, URLSafeTimedSerializer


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
        self.logger = app.logger
        self.map_key = app.config['YANDEX_MAPS_JS_KEY'] if app.config['YANDEX_GEOCODER_KEY'] else ''
        self.geocoder_key = app.config['YANDEX_GEOCODER_KEY']
        self.signer = URLSafeTimedSerializer(app.secret_key, salt='travel-address-v1')
        self.minute = -1
        self.requests = Counter()
        self.lock = Lock()

    def lookup(self, data, ip):
        if not self.map_key:
            return self.fallback('Карты не настроены.')
        if data.get('map_load_failed') is True:
            # Browser-side script or connectivity failures are only observable by that browser.
            return self.fallback('Не удалось загрузить Яндекс Карты.')
        reverse = 'coordinates' in data
        if reverse:
            lat, lon = coordinates(data['coordinates'])
            params = {'geocode': f'{lon:.7f},{lat:.7f}', 'sco': 'longlat', 'kind': 'house'}
        else:
            query = data.get('query')
            if not isinstance(query, str) or not 2 <= len(query.strip()) <= 250:
                raise AddressError('Введите город или адрес для поиска')
            params = {'geocode': query.strip()}
            if 'near' in data:
                lat, lon = coordinates(data['near'])
                params.update(ll=f'{lon},{lat}', spn='0.5,0.5', rspn='0')
        self.check_limit(ip)
        try:
            result = self.geocode(params, reverse)
        except MapsUnavailable as error:
            return self.fallback(str(error))
        if result['kind'] == 'house':
            result['token'] = self.signer.dumps({'address': result['address']})
        return {'available': True, **result}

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

    def fallback(self, reason):
        return {'available': False, 'reason': reason, 'token': self.signer.dumps({'manual': True})}

    def geocode(self, params, reverse):
        query = urlencode({**params, 'apikey': self.geocoder_key, 'lang': 'ru_RU', 'format': 'json', 'results': 1})
        try:
            with urlopen('https://geocode-maps.yandex.ru/v1/?' + query, timeout=4) as response:
                payload = json.loads(response.read(256 * 1024))
            members = payload['response']['GeoObjectCollection']['featureMember']
            if not isinstance(members, list):
                raise ValueError('Unexpected result list')
        except HTTPError as error:
            self.logger.warning('Yandex Geocoder returned HTTP %d', error.code)
            if error.code in (401, 403):
                raise MapsUnavailable('Геокодер отклонил доступ. Проверьте ключ, его ограничения и тариф.') from None
            if error.code == 429:
                raise MapsUnavailable('Геокодер временно недоступен из-за лимита запросов.') from None
            if error.code >= 500:
                raise MapsUnavailable('Геокодер временно недоступен.') from None
            raise AddressError('Геокодер отклонил запрос. Уточните адрес или выберите другое здание.') from None
        except OSError as error:
            self.logger.warning('Yandex Geocoder connection failed (%s)', type(error).__name__)
            raise MapsUnavailable('Не удалось соединиться с Геокодером.') from None
        except (ValueError, KeyError, TypeError):
            self.logger.warning('Unexpected Yandex Geocoder response format')
            raise AddressError('Не удалось прочитать ответ Геокодера. Попробуйте ещё раз.', 502) from None

        failure = 'Не удалось определить точный адрес. Укажите улицу и номер дома или выберите здание на карте.'
        if not members:
            raise AddressError(failure)
        try:
            result = members[0]['GeoObject']
            metadata = result['metaDataProperty']['GeocoderMetaData']
            lon, lat = map(float, result['Point']['pos'].split())
            point = coordinates((lat, lon))
            if not reverse and metadata['kind'] == 'locality':
                query = params['geocode'].casefold().removeprefix('город ').removeprefix('г. ').strip()
                if query in (result.get('name', '').casefold(), metadata['text'].casefold()):
                    return {'kind': 'locality', 'locality': result.get('name') or metadata['text'], 'coordinates': point}
            if metadata['kind'] == 'house':
                house = any(part['kind'] == 'house' and part['name'].strip()
                            for part in metadata['Address']['Components'])
                # Number matching precision describes a textual query. Reverse
                # geocoding returns the nearest building and can omit precision.
                exact = metadata.get('precision') in ('exact', None) if reverse else metadata.get('precision') == 'exact'
                nearby = True
                if reverse:
                    clicked_lon, clicked_lat = map(float, params['geocode'].split(','))
                    # Yandex can return the nearest building even when the point
                    # is in an open area. Limit automatic selection to 100 m.
                    distance = 111_200 * hypot(lat - clicked_lat, (lon - clicked_lon) * cos(radians(lat)))
                    nearby = distance <= 100
                if house and exact and nearby:
                    return {'kind': 'house', 'address': manual_address(metadata['text']), 'coordinates': point}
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
