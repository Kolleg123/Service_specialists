let yandexMapsLoading;

function loadYandexMaps(key) {
 if (yandexMapsLoading) return yandexMapsLoading;
 yandexMapsLoading = new Promise((resolve, reject) => {
  const script = document.createElement('script');
  const timeout = setTimeout(failed, 9000);
  function failed() {
   clearTimeout(timeout);
   script.remove();
   reject(new Error('Яндекс Карты недоступны'));
  }
  script.onerror = failed;
  script.onload = () => {
   if (!window.ymaps) return failed();
   ymaps.ready(api => { clearTimeout(timeout); resolve(api); }, failed);
  };
  script.src = 'https://api-maps.yandex.ru/2.1/?' + new URLSearchParams({apikey:key, lang:'ru_RU'});
  document.head.append(script);
 }).catch(error => {
  yandexMapsLoading = null;
  throw error;
 });
 return yandexMapsLoading;
}

function renderTravelAddress(root, initial, select, readOnly) {
 let map, marker, disposed = false, lookup = 0;
 const connected = () => !disposed && root.isConnected;
 const destroy = () => { map?.destroy(); map = null; };

 function fallback(token) {
  destroy();
  root.innerHTML = `<p class="muted" role="status">Яндекс Карты недоступны. Введите адрес вручную.</p>
   <label class="field">Адрес выезда<input name="address" placeholder="Город, улица, дом, квартира"
    minlength="5" maxlength="250" required ${readOnly ? 'readonly' : ''}></label>`;
  const input = root.querySelector('input');
  input.value = initial.manual ? initial.address : '';
  const update = () => select({address:input.value, token, manual:true});
  if (!readOnly) {
   update();
   input.addEventListener('input', update);
  }
 }

 if (!state.yandexMapsKey || initial.manual) {
  fallback(initial.token);
 } else if (readOnly) {
  root.textContent = initial.address;
 } else {
  root.innerHTML = `<div class="travel-map-tools">
   <label class="field">Поиск адреса на карте<input type="search" maxlength="250" placeholder="Улица и номер дома"></label>
   <button type="button" class="button outline">Найти адрес</button>
   </div><div class="travel-map" aria-label="Яндекс Карта"></div>
   <p class="travel-map-status" role="status">Загружаем Яндекс Карты…</p>`;
  const canvas = $('.travel-map', root);
  const input = $('input', root);
  const button = $('button', root);
  const status = $('[role=status]', root);
  input.disabled = button.disabled = true;

  const geocode = async (data, zoom = false) => {
   if (root.inert) return;
   const request = ++lookup;
   select({address:''});
   status.textContent = 'Проверяем адрес…';
   try {
    const result = await api('/booking-address', data);
    if (!connected() || request !== lookup) return;
    if (!result.available) { fallback(result.token); return; }
    marker.geometry.setCoordinates(result.coordinates);
    if (!map.geoObjects.getLength()) map.geoObjects.add(marker);
    if (zoom) map.setCenter(result.coordinates, 17);
    select({address:result.address, token:result.token, point:result.coordinates});
    status.textContent = 'Адрес выезда · ' + result.address;
   } catch (error) {
    if (connected() && request === lookup) status.textContent = error.message;
   }
  };
  const search = () => geocode({query:input.value}, true);
  input.addEventListener('keydown', event => {
   if (event.key === 'Enter') { event.preventDefault(); search(); }
  });
  button.onclick = search;
  loadYandexMaps(state.yandexMapsKey).then(maps => {
   if (!connected()) return;
   map = new maps.Map(canvas, {center:initial.point || [58.6035, 49.6679], zoom:initial.point ? 17 : 12,
    controls:['zoomControl']}, {suppressMapOpenBlock:true});
   const putMarker = point => {
    marker.geometry.setCoordinates(point);
    if (!map.geoObjects.getLength()) map.geoObjects.add(marker);
   };
   marker = new maps.Placemark(initial.point || [58.6035, 49.6679], {}, {draggable:true});
   if (initial.point) putMarker(initial.point);
   map.events.add('click', event => {
    if (root.inert) return;
    const point = event.get('coords');
    putMarker(point);
    geocode({coordinates:point});
   });
   marker.events.add('dragend', () => geocode({coordinates:marker.geometry.getCoordinates()}));
   input.disabled = button.disabled = false;
   status.textContent = initial.address ? 'Адрес выезда · ' + initial.address :
    'Найдите адрес, нажмите на здание или переместите метку.';
  }).catch(async () => {
   if (!connected()) return;
   try {
    const result = await api('/booking-address', {map_load_failed:true});
    if (connected() && !result.available) fallback(result.token);
   } catch (error) {
    if (connected()) status.textContent = error.message;
   }
  });
 }
 return () => { disposed = true; destroy(); };
}
