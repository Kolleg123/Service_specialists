const {test, expect} = require('@playwright/test');

async function travelBooking(page) {
 await page.goto('/');
 await page.locator('button.photo-button[data-profile="1"]').click();
 await page.getByRole('button', {name:'Выбрать дату и время'}).click();
 await page.locator('[data-day]').first().click();
 await page.locator('[data-slot]:enabled').first().click();
 await page.getByRole('button', {name:'Продолжить'}).click();
}

async function configureMapsInBrowser(page) {
 await page.route('**/api/session', async route => {
  const response = await route.fetch();
  await route.fulfill({response, json:{...await response.json(), yandex_maps_key:'test-browser-key'}});
 });
}

for (const width of [1440, 768, 390]) {
 test(`service fields and compact consultation at ${width}px`, async ({page}) => {
  await page.setViewportSize({width, height:950});
  await page.goto('/');
  const help = page.getByRole('button', {name:'Открыть онлайн-консультацию'});
  const catalog = page.locator('#catalog-section');
  expect((await help.boundingBox()).width).toBeLessThan((await catalog.boundingBox()).width * .75);
  await help.click();
  await expect(page.getByRole('region', {name:'Онлайн-консультация'})).toBeVisible();
  await page.getByRole('button', {name:'Закрыть чат'}).click();
  await page.locator('#account').click();
  await page.getByRole('button', {name:'Мастер', exact:true}).click();
  await page.getByRole('button', {name:'Мои услуги'}).click();
  const form = page.locator('#service-form');
  const label = form.locator('label:has(select[name=category_id])');
  const suggestion = form.getByRole('button', {name:'Не нашли нужную категорию?'});
  const dropdown = await label.boundingBox();
  const link = await suggestion.boundingBox();
  expect(Math.abs(link.x - dropdown.x)).toBeLessThan(12);
  expect(link.y - dropdown.y - dropdown.height).toBeLessThan(25);
  await expect(form.locator('[name=service_address]')).toBeHidden();
  await form.locator('[name=mode]').selectOption('У специалиста');
  await expect(form.locator('[name=service_address]')).toBeVisible();
  await expect(form.locator('[name=service_address]')).toHaveAttribute('required', '');
  await form.locator('[name=mode]').selectOption('Онлайн');
  await expect(form.locator('[name=service_address]')).toBeHidden();
  await expect(form.locator('[name=service_address]')).toBeDisabled();
  expect(await form.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  if (width === 390) {
   const phone = form.getByLabel('Контактный телефон');
   await expect(phone).toBeHidden();
   await form.getByRole('checkbox', {name:'Указать другой номер для этой услуги'}).check();
   expect(await phone.evaluate(el => el.validity.valueMissing)).toBe(true);
   await phone.pressSequentially('8a3322');
   await expect(phone).toHaveValue('+7 (833) 22');
   expect(await phone.evaluate(el => el.validity.valid)).toBe(false);
   await phone.evaluate(el => {
    const clipboardData = new DataTransfer();
    clipboardData.setData('text/plain', '8 (8332) 25-00-00');
    el.dispatchEvent(new ClipboardEvent('paste', {clipboardData, bubbles:true, cancelable:true}));
   });
   await expect(phone).toHaveValue('+7 (833) 225-00-00');
   expect(await phone.evaluate(el => el.validity.valid)).toBe(true);
  }
 });
}

test('Yandex Maps search, click and marker movement update the verified address', async ({page}) => {
 await page.setViewportSize({width:390, height:900});
 await configureMapsInBrowser(page);
 await page.route('https://api-maps.yandex.ru/**', route => route.fulfill({
  contentType:'application/javascript', body:`
   class EventMap {
    constructor(container) {
     this.geoObjects = {items:[], getLength() {return this.items.length;}, add(item) {this.items.push(item);}, remove(item) {this.items = this.items.filter(value => value !== item);}};
     this.events = {add:(_, fn) => container.onclick = () => fn({get:() => [58.6, 49.7]})};
    }
    setCenter(point, zoom) {window.testMapCenter = {point, zoom};}
    destroy() {}
   }
   class Placemark {
    constructor(point) {
     this.point = point;
     this.geometry = {setCoordinates:point => {this.point = point;}, getCoordinates:() => this.point};
     this.events = {add:(_, fn) => window.moveTestMarker = () => {this.point = [58.61, 49.71]; fn();}};
    }
   }
   window.ymaps = {ready:fn => fn({Map:EventMap, Placemark})};
  `
 }));
 const lookups = [];
 await page.route('**/api/booking-address', route => {
  const body = route.request().postDataJSON();
  lookups.push(body);
  if (body.query === 'Ленина') return route.fulfill({status:400, json:{error:'Нужен номер дома'}});
  if (body.query === 'Казань') return route.fulfill({json:{available:true, kind:'locality',
   locality:'Казань', coordinates:[55.79, 49.12]}});
  if (body.query === 'улица Баумана, 10') return route.fulfill({json:{available:true, kind:'house',
   address:'Казань, улица Баумана, 10', coordinates:[55.79, 49.11], token:'map-fixture'}});
  return route.fulfill({json:{available:true, address:`Киров, улица Ленина, ${lookups.length}`,
   coordinates:body.coordinates || [58.6, 49.7], token:'map-fixture'}});
 });
 await travelBooking(page);
 const search = page.getByLabel('Поиск адреса на карте');
 await expect(search).toBeEnabled();
 await expect(page.getByLabel('Адрес выезда', {exact:true})).toHaveCount(0);
 await page.locator('#confirm-booking').click();
 await expect(page.locator('#book-form [role=alert]')).toContainText('Укажите точный адрес');
 await search.fill('Ленина');
 await search.press('Enter');
 await expect(page.locator('.travel-map-status')).toContainText('Нужен номер дома');
 await search.fill('Ленина, 10');
 await page.getByRole('button', {name:'Найти адрес'}).click();
 await expect(page.locator('.travel-map-status')).toContainText('Киров, улица Ленина, 2');
 await page.locator('.travel-map').click();
 await expect(page.locator('.travel-map-status')).toContainText('Киров, улица Ленина, 3');
 await page.evaluate(() => window.moveTestMarker());
 await expect(page.locator('.travel-map-status')).toContainText('Киров, улица Ленина, 4');
 await expect(page.locator('.travel-map')).toBeVisible();
 await expect(page.getByLabel('Адрес выезда', {exact:true})).toHaveCount(0);
 await search.fill('Казань');
 await search.press('Enter');
 await expect(page.locator('.travel-map-status')).toContainText('Казань · Введите улицу');
 expect(await page.evaluate(() => window.testMapCenter)).toEqual({point:[55.79, 49.12], zoom:12});
 await page.locator('#confirm-booking').click();
 await expect(page.locator('#book-form [role=alert]')).toContainText('Укажите точный адрес');
 await search.fill('улица Баумана, 10');
 await search.press('Enter');
 await expect(page.locator('.travel-map-status')).toContainText('Казань, улица Баумана, 10');
 expect(lookups).toEqual([{query:'Ленина'}, {query:'Ленина, 10'},
  {coordinates:[58.6, 49.7]}, {coordinates:[58.61, 49.71]}, {query:'Казань'},
  {query:'улица Баумана, 10', near:[55.79, 49.12]}]);
});

test('failed map download allows manual input only after the failure', async ({page}) => {
 await configureMapsInBrowser(page);
 await page.route('https://api-maps.yandex.ru/**', route => route.abort());
 await travelBooking(page);
 await expect(page.getByText('Яндекс Карты недоступны. Введите адрес вручную.')).toBeVisible();
 await expect(page.getByLabel('Адрес выезда')).toBeEditable();
 await expect(page.getByLabel('Поиск адреса на карте')).toHaveCount(0);
});
