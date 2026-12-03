const {test, expect} = require('@playwright/test');

async function expectInset(list, element) {
 const parent = await list.boundingBox();
 const child = await element.boundingBox();
 expect(child.x - parent.x).toBeGreaterThanOrEqual(12);
 expect(parent.x + parent.width - child.x - child.width).toBeGreaterThanOrEqual(12);
}

for (const width of [1440, 360, 390]) {
 test(`schedule panel keeps its spacing when closing and reopening a slot at ${width}px`, async ({page}) => {
  await page.setViewportSize({width, height:950});
  await page.goto('/');
  await page.locator('#account').click();
  await page.getByRole('button', {name:'Мастер', exact:true}).click();
  await expect(page.locator('.dashboard')).toBeVisible();
  const master = await (await page.request.get('/api/master')).json();
  const slot = master.slots.find(slot => slot.service_id === 1 && slot.active && !slot.booked);
  const date = slot.starts_at.slice(0, 10);
  await page.route('**/api/master', async route => {
   const response = await route.fetch();
   const data = await response.json();
   const row = data.slots.find(row => row.id === slot.id);
   if (row) row.service = (row.service + ' ').repeat(5).trim();
   await route.fulfill({response, json:data});
  });

  await page.getByRole('button', {name:'Моё расписание'}).click();
  const list = page.locator('.schedule-list');
  await page.locator('[data-schedule-date]:not(.has-schedule)').first().click();
  const empty = list.getByText('На эту дату слотов нет.');
  await expect(empty).toBeVisible();
  expect(await empty.evaluate(element => Number.parseFloat(getComputedStyle(element).paddingLeft))).toBeGreaterThanOrEqual(12);
  expect(await empty.evaluate(element => Number.parseFloat(getComputedStyle(element).paddingTop))).toBeGreaterThanOrEqual(12);

  const day = page.locator(`[data-schedule-date="${date}"]`);
  if (!(await day.count())) await page.getByRole('button', {name:'Следующий месяц'}).click();
  await day.click();
  const row = list.locator('.schedule-row').filter({has:page.locator(`[data-slot-action="${slot.id}"]`)});
  const action = row.locator('button');
  await expect(list.locator('.schedule-row').nth(1)).toBeVisible();
  await expectInset(list, row.locator('.schedule-slot-info'));
  await expectInset(list, action);
  await action.click();
  await expect(row.getByText('Закрыт', {exact:true})).toBeVisible();
  await expect(action).toHaveText('Открыть слот');
  await expectInset(list, action);
  await expect(day).toHaveAttribute('aria-pressed', 'true');
  const publicSlots = async () => (await (await page.request.get('/api/slots/1?service_id=1')).json()).slots;
  expect((await publicSlots()).some(row => row.id === slot.id)).toBe(false);

  const openPath = `**/api/master/slots/${slot.id}/open`;
  await page.route(openPath, route => route.fulfill({status:409, json:{error:'Этот интервал пересекается с другой записью'}}));
  await action.click();
  await expect(row.getByRole('alert')).toContainText('пересекается');
  await expect(action).toBeEnabled();
  await page.unroute(openPath);

  let finishRequest;
  const waitForRelease = new Promise(resolve => {finishRequest = resolve;});
  await page.route(openPath, async route => {
   await waitForRelease;
   await route.continue();
  });
  await action.click();
  try {
   await expect(action).toBeDisabled();
  } finally {
   finishRequest();
  }
  await expect(action).toHaveText('Закрыть слот');
  await expect(row.getByText('Закрыт', {exact:true})).toHaveCount(0);
  await expect(day).toHaveAttribute('aria-pressed', 'true');
  expect((await publicSlots()).find(row => row.id === slot.id)?.remaining).toBe(1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
 });
}
