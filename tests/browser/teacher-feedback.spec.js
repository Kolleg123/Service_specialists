const {test, expect} = require('@playwright/test');

const viewports = [
  {name:'desktop', width:1440, height:1000},
  {name:'mobile', width:390, height:844}
];

for (const {name, width, height} of viewports) {
  test(`guest, client, specialist and admin can reach their main tasks on ${name}`, async ({browser, baseURL}) => {
    const roles = [
      {login:'Клиент', tab:'Мои отзывы', content:'#dashboard-content h2'},
      {login:'Мастер', tab:'Моё расписание', content:'#slot-form'},
      {login:'Администратор', tab:'Пользователи', content:'.admin-user'}
    ];
    const viewport = {width, height};
    const guest = await browser.newPage({viewport, baseURL});
    await guest.goto('/');
    await guest.locator('.specialist-card').first().getByRole('button', {name:'Выбрать время'}).click();
    await guest.getByRole('button', {name:'Выбрать дату и время'}).click();
    await expect(guest.locator('[data-day]').first()).toBeVisible();
    await expect(guest.getByText('Время Кирова · UTC+3.')).toBeVisible();
    expect(await guest.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    await guest.close();

    for (const role of roles) {
      const page = await browser.newPage({viewport, baseURL});
      await page.goto('/');
      await page.locator('#account').click();
      await page.getByRole('button', {name:role.login, exact:true}).click();
      await expect(page.locator('.dashboard')).toBeVisible();
      await page.getByRole('button', {name:role.tab, exact:true}).click();
      await expect(page.locator(role.content).first()).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
      await page.close();
    }
  });
}

test('calendar day and appointment time agree across device timezones', async ({browser, baseURL}) => {
  const opening = [];
  for (const timezoneId of ['Pacific/Apia', 'America/Los_Angeles', 'Europe/Kirov']) {
    const page = await browser.newPage({timezoneId, baseURL});
    await page.goto('/');
    await page.locator('.specialist-card').first().getByRole('button', {name:'Выбрать время'}).click();
    await page.getByRole('button', {name:'Выбрать дату и время'}).click();
    const day = page.locator('[data-day]').first();
    await day.click();
    opening.push([await day.innerText(), await page.locator('[data-slot]:enabled').first().innerText()]);
    const calendarDate = await page.evaluate(() => date('2011-12-30T00:30'));
    expect(calendarDate).toBe('30 декабря');
    await page.close();
  }
  expect(opening).toEqual([opening[0], opening[0], opening[0]]);
});
