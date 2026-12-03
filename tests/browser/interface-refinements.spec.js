const {test, expect} = require('@playwright/test');

async function login(page, role) {
 await page.locator('#account').click();
 await page.getByRole('button', {name:role, exact:true}).click();
 await expect(page.locator('.dashboard')).toBeVisible();
}

async function expectNoOverflow(page) {
 expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
}

test('consultant ends an unmatched query and can start a new one', async ({page}) => {
 await page.goto('/');
 await page.getByRole('button', {name:'Открыть онлайн-консультацию'}).click();
 const input = page.getByRole('textbox', {name:'Ваш вопрос'});
 const chat = page.locator('#chat-messages');
 await input.fill('Нужен ветеринар для попугая');
 await input.press('Enter');
 await expect(chat).toContainText('Расскажите чуть подробнее');
 await input.fill('Нужен осмотр попугая');
 await input.press('Enter');
 await expect(chat).toContainText('Подходящего специалиста пока не нашли');
 await expect(chat.getByText('Расскажите чуть подробнее', {exact:false})).toHaveCount(1);
 await expect(chat.getByRole('button', {name:'Посмотреть специалиста'})).toHaveCount(0);
 await input.fill('Протекает кран');
 await input.press('Enter');
 await chat.getByRole('button', {name:'Посмотреть специалиста'}).click();
 await expect(page.locator('.profile-head')).toContainText('Алексей Морозов');
});

for (const width of [360, 390]) {
 test(`mobile filters, keyboard access and booking at ${width}px`, async ({page}) => {
  await page.setViewportSize({width, height:850});
  await page.goto('/');
  const count = page.locator('.catalog-count');
  const toggle = page.getByRole('button', {name:'Фильтры', exact:true});
  await expect(count).toHaveText('Найдено: 6');
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  await expect(page.locator('.filter-bar')).toBeHidden();
  await expect(page.getByRole('link', {name:'Как это работает'})).toHaveCount(0);
  await toggle.click();
  await page.getByRole('button', {name:/Направление —/}).click();
  await page.getByRole('option', {name:'Образование и репетиторство', exact:true}).click();
  await expect(count).toHaveText('Найдено: 1');
  await page.getByRole('button', {name:/Формат —/}).click();
  await page.getByRole('option', {name:'Выезд', exact:true}).click();
  await expect(count).toHaveText('Найдено: 0');
  await expectNoOverflow(page);
  await toggle.click();
  await expect(page.locator('.filter-bar')).toBeHidden();
  await expect(count).toHaveText('Найдено: 0');
  await toggle.click();
  await expect(page.getByRole('button', {name:/Формат — Выезд/})).toBeVisible();
  await page.getByRole('button', {name:/Формат —/}).click();
  await page.getByRole('option', {name:'Любой формат'}).click();
  await toggle.click();
  await expect(count).toHaveText('Найдено: 1');
  const card = page.getByRole('button', {name:'Профиль: Анна Лебедева'});
  await expect(card).not.toContainText('↗');
  await card.press('Enter');
  await page.locator('#choose-date').click();
  await page.locator('[data-day]').first().click();
  await page.locator('[data-slot]:enabled').first().click();
  await expect(page.locator('#booking-flow').getByText(/UTC\+3/)).toHaveCount(1);
  await page.getByRole('button', {name:'Продолжить'}).click();
  await expect(page.locator('#booking-flow').getByText(/UTC\+3/)).toHaveCount(1);
  expect(await page.locator('#modal').evaluate(dialog => dialog.scrollWidth <= dialog.clientWidth)).toBe(true);
  await page.locator('#confirm-booking').click();
  await page.getByLabel('Логин или почта').fill('ivan');
  await page.getByLabel('Пароль', {exact:true}).fill('Demo2026!');
  await page.locator('#login-form').getByRole('button', {name:'Войти'}).click();
  await page.locator('#confirm-booking').click();
  await expect(page.locator('#toast')).toContainText('Вы записаны');
  const booking = page.locator('.booking-row').filter({hasText:'Анна Лебедева'}).first();
  await booking.getByRole('button', {name:'Отменить запись', exact:true}).click();
  await page.getByRole('button', {name:'Да, подтвердить'}).click();
  await expect(page.locator('#toast')).toContainText('Запись отменена');
 });
}

test('master calendar keeps Kirov dates and shows slots on the selected day', async ({browser, baseURL}) => {
 const selections = [];
 for (const [width, timezoneId] of [[360, 'Pacific/Apia'], [390, 'America/Los_Angeles'], [1440, 'Europe/Kirov']]) {
  const page = await browser.newPage({baseURL, viewport:{width, height:900}, timezoneId});
  try {
   await page.route('**/api/master', async route => {
    const response = await route.fetch();
    const data = await response.json();
    for (const slot of data.slots) slot.service = (slot.service + ' ').repeat(4).trim();
    await route.fulfill({response, json:data});
   });
   await page.goto('/');
   await login(page, 'Мастер');
   await page.getByRole('button', {name:'Моё расписание'}).click();
   const month = page.locator('.calendar-navigation h3');
   await expect(month).toBeVisible();
   const navigation = page.locator('.calendar-navigation');
   expect(await navigation.evaluate(node => {
    const title = node.querySelector('h3').getBoundingClientRect();
    return [...node.querySelectorAll('button')].every(button => {
     const box = button.getBoundingClientRect();
     return box.right <= title.left || box.left >= title.right || box.top >= title.bottom;
    });
   })).toBe(true);
   const firstMonth = await month.textContent();
   await page.getByRole('button', {name:'Следующий месяц'}).click();
   await expect(month).not.toHaveText(firstMonth);
   await page.getByRole('button', {name:'Предыдущий месяц'}).click();
   await expect(month).toHaveText(firstMonth);
   const emptyDay = page.locator('.calendar-days button:not(.has-schedule)').first();
   await emptyDay.click();
   await expect(page.locator('.schedule-list')).toContainText('На эту дату слотов нет');
   const marked = page.locator('.calendar-days button.has-schedule').first();
   const key = await marked.getAttribute('data-schedule-date');
   await marked.press('Enter');
   await expect(page.locator(`[data-schedule-date="${key}"]`)).toHaveAttribute('aria-pressed', 'true');
   await expect(page.locator('.schedule-row').nth(1)).toBeVisible();
   await expect(page.locator('#slot-form [name=starts_at]')).toHaveValue(new RegExp(`^${key}T`));
   selections.push([key, await page.locator('#schedule-day-title').textContent()]);
   await expectNoOverflow(page);
   await page.getByRole('button', {name:'Профиль', exact:true}).click();
   await expect(page.locator('#chat-launch')).toBeHidden();
   await expect(page.locator('#avatar-preview')).toBeVisible();
   await page.getByRole('button', {name:'Изменить данные'}).click();
   await expect(page.locator('#profile-form [name=name]')).toBeFocused();
   await expectNoOverflow(page);
  } finally { await page.close(); }
 }
 expect(selections).toEqual([selections[0], selections[0], selections[0]]);
});

test('360px service editor can inherit, override and restore the profile phone', async ({page}) => {
 await page.setViewportSize({width:360, height:850});
 await page.goto('/');
 await login(page, 'Мастер');
 await page.getByRole('button', {name:'Профиль специалиста', exact:true}).click();
 await page.getByLabel('Контактный телефон').fill('+78332251111');
 await page.getByRole('button', {name:'Сохранить профиль'}).click();
 await expect(page.locator('#professional-profile-status')).toContainText('Профиль сохранён');
 await page.getByRole('button', {name:'Мои услуги'}).click();
 const form = page.locator('#service-form');
 await expect(form.getByLabel('Контактный телефон')).toBeHidden();
 await expect(form.locator('.phone-default')).toContainText('+78332251111');
 await form.getByLabel('Название').fill('Длинное название услуги для проверки на узком экране');
 await form.getByLabel('Стоимость').fill('1000000');
 await form.locator('select[name=category_id]').selectOption('plumbing');
 await form.getByRole('button', {name:'Добавить услугу'}).click();
 const row = page.locator('.service-row').filter({hasText:'Длинное название услуги'});
 await expect(row.locator('.service-price')).toHaveText(/1\s000\s000 ₽/);
 await expect(row).toContainText('Номер из профиля: +78332251111');
 await expectNoOverflow(page);
 const edit = page.locator('#edit-service-form');
 const checkbox = edit.getByRole('checkbox', {name:'Указать другой номер для этой услуги'});
 await row.getByRole('button', {name:'Изменить'}).click();
 await checkbox.check();
 await edit.getByLabel('Контактный телефон').fill('+78332253333');
 await edit.getByRole('button', {name:'Отправить на проверку'}).click();
 await expect(edit).toBeHidden();
 await expect(row).toContainText('Отдельный номер: +78332253333');
 await row.getByRole('button', {name:'Изменить'}).click();
 await expect(checkbox).toBeChecked();
 await checkbox.uncheck();
 await expect(edit.getByLabel('Контактный телефон')).toBeHidden();
 await edit.getByRole('button', {name:'Отправить на проверку'}).click();
 await expect(edit).toBeHidden();
 await expect(row).toContainText('Номер из профиля: +78332251111');
 await row.getByRole('button', {name:'Удалить'}).click();
 await page.getByRole('button', {name:'Да, подтвердить'}).click();
 await expect(row).toHaveCount(0);
 await page.getByRole('button', {name:'Профиль специалиста', exact:true}).click();
 await page.getByLabel('Контактный телефон').fill('');
 await page.getByRole('button', {name:'Сохранить профиль'}).click();
 await expect(page.locator('#professional-profile-status')).toContainText('Профиль сохранён');
});

test('client reviews and desktop controls have the expected layout', async ({page}) => {
 await page.goto('/');
 await expect(page.locator('.filter-bar')).toBeVisible();
 await expect(page.getByRole('button', {name:'Фильтры', exact:true})).toBeHidden();
 await expect(page.getByRole('link', {name:'Как это работает'})).toHaveCount(0);
 await login(page, 'Клиент');
 await expect(page.getByRole('button', {name:'История поиска'})).toHaveCount(0);
 await page.getByRole('button', {name:'Мои отзывы'}).click();
 await expect(page.locator('#dashboard-content')).toContainText('Вы можете оставить отзыв после завершения встречи');
 await expectNoOverflow(page);
});
