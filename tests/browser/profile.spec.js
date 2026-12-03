const {test, expect} = require('@playwright/test');

const picture = Buffer.from(
 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC', 'base64'
);

async function post(page, path, data) {
 const session = await page.request.get('/api/session');
 const {csrf} = await session.json();
 return page.request.post('/api' + path, {data, headers: {'X-CSRF-Token': csrf}});
}

async function expectCentered(page, selector) {
 const card = await page.locator('.profile-settings').boundingBox();
 const control = await page.locator(selector).boundingBox();
 expect(Math.abs(control.x + control.width / 2 - card.x - card.width / 2)).toBeLessThan(3);
}

async function register(page, email, name = 'Тестовый пользователь') {
 await page.goto('/');
 const registration = await post(page, '/register', {name, username:email.split('@')[0].replace(/[^a-z0-9]/gi,'').slice(0,20), email, password:'BrowserTest123'});
 expect(registration.status()).toBe(200);
 await page.goto('/#dashboard');
 await page.reload();
 await page.getByRole('button', {name:'Профиль', exact:true}).click();
}

test('password recovery opened from a profile prefills the account email', async ({page}) => {
 const email = 'profile-recovery-with-a-long-local-part-for-mobile@example.test';
 const name = 'Александра Константинопольская Александровна';
 await page.setViewportSize({width:360, height:900});
 await register(page, email, name);
 await expect(page.locator('#avatar-preview')).toHaveText('А');
 await expect(page.locator('#profile-view')).toContainText(name);
 await expect(page.locator('#profile-view')).toContainText(email);
 await expectCentered(page, '#avatar-preview');
 await expectCentered(page, '.file-button');
 await expectCentered(page, '#avatar-form button[type=submit]');
 await expectCentered(page, '#edit-profile');
 await page.getByRole('button', {name:'Изменить данные'}).click();
 const form = page.locator('#profile-form');
 await expect(form.locator('[name=name]')).toHaveValue(name);
 await expect(form.locator('[name=email]')).toHaveValue(email);
 await expect(form.locator('.profile-form-actions')).toHaveCSS('justify-content', 'center');
 expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
 await page.locator('#cancel-profile-edit').click();
 await page.getByRole('button', {name:'Изменить пароль', exact:true}).click();
 await page.locator('#profile-forgot-password').click();
 const emailInput = page.locator('#reset-request-form').getByLabel('Электронная почта');
 await expect(emailInput).toHaveValue(email);
 await emailInput.fill('another@example.test');
 await expect(emailInput).toHaveValue('another@example.test');
});

test('client can cancel account deletion, then confirm and return to the catalog', async ({page}) => {
 const errors = [];
 page.on('pageerror', error => errors.push(error.message));
 await register(page, 'profile-delete@example.test');
 const remove = page.getByRole('button', {name:'Удалить мой аккаунт'});
 const dialog = page.locator('#modal');
 await remove.click();
 await dialog.getByRole('button', {name:'Оставить аккаунт'}).click();
 await expect(dialog).toBeHidden();
 await expect(remove).toBeVisible();

 const requests = [];
 page.on('request', request => {
  if (request.method() === 'DELETE' && request.url().endsWith('/api/account')) requests.push(request);
 });
 await page.route('**/api/account', async route => {
  await expect(dialog.getByRole('button', {name:'Удалить навсегда'})).toBeDisabled();
  await page.keyboard.press('Escape');
  await expect(dialog).toBeVisible();
  await route.continue();
 });
 await remove.click();
 await dialog.getByRole('button', {name:'Удалить навсегда'}).click();
 await expect(page).toHaveURL(/#catalog$/);
 await expect(page.locator('#account')).toContainText('Личный кабинет');
 await expect(dialog).toBeHidden();
 expect(requests).toHaveLength(1);
 expect((await (await page.request.get('/api/session')).json()).user).toBeNull();
 expect(errors).toEqual([]);
});

test('specialist updates their public name and photo, and admin removes only the professional profile', async ({browser, page}) => {
 const admin = await browser.newPage();
 try {
  await register(page, 'profile-master@example.test');
  const application = await post(page, '/specialist-applications', {
   name:'Имя из заявки', profession:'Сантехник', category:'home-repair', experience:3,
   education:'Среднее специальное', skills:'Установка оборудования', bio:'Ремонт сантехники', location:'Киров'
  });
  expect(application.status()).toBe(201);
  const {application:{id: applicationId}} = await application.json();
  await admin.goto('/');
  await admin.locator('#account').click();
  await admin.getByRole('button', {name:'Администратор', exact:true}).click();
  await expect(admin.locator('.dashboard')).toBeVisible();
  expect((await post(admin, `/admin/specialist-applications/${applicationId}/decision`, {status:'approved'})).ok()).toBeTruthy();
  const offer = await post(page, '/master/services', {
   title:'Проверка аватарки специалиста', price:500, duration:60, mode:'Выезд', category_id:'plumbing', contact_phone:'+78332250000'
  });
  expect(offer.status()).toBe(201);
  const {id: serviceId} = await offer.json();
  const applications = await (await admin.request.get('/api/admin/service-applications')).json();
  const {revision} = applications.applications.find(item => item.id === serviceId);
  expect((await post(admin, `/admin/service-applications/${serviceId}/decision`, {status:'approved', revision})).ok()).toBeTruthy();

  await page.reload();
  await page.getByRole('button', {name:'Клиент', exact:true}).click();
  await page.getByRole('button', {name:'Профиль', exact:true}).click();
  await page.getByRole('button', {name:'Изменить данные'}).click();
  await page.getByLabel('ФИО').fill('ФИО после обновления');
  await page.getByLabel('Электронная почта').fill('profile-updated@example.test');
  await page.getByRole('button', {name:'Сохранить изменения'}).click();
  await expect(page.locator('#toast')).toContainText('Профиль сохранён');
  const avatar = page.locator('#avatar-file');
  await avatar.setInputFiles({name:'portrait.png', mimeType:'image/png', buffer:picture});
  await page.getByRole('button', {name:'Сохранить фото'}).click();
  await expect(page.locator('#avatar-moderation')).toContainText('На проверке');
  const accountAvatar = page.locator('#account img');
  await expect(accountAvatar).toHaveCount(0);
  await admin.getByRole('button', {name:'Модерация фотографий'}).click();
  const review = admin.locator('.photo-moderation-card').filter({hasText:'ФИО после обновления'});
  await expect(review.locator('img')).toBeVisible();
  await review.getByRole('button', {name:'Одобрить'}).click();
  await expect(review).toContainText('Одобрено');
  await page.reload();
  await page.getByRole('button', {name:'Профиль', exact:true}).click();
  await expect(accountAvatar).toHaveAttribute('src', /^\/uploads\//);
  const photo = await accountAvatar.getAttribute('src');
  await expect(page.locator('#avatar-preview img')).toHaveAttribute('src', photo);
  for (const width of [360, 390, 1440]) {
   await page.setViewportSize({width, height:900});
   await expect(page.locator('#avatar-preview img')).toBeVisible();
   if (width <= 560) {
    await expectCentered(page, '#avatar-preview');
    await expectCentered(page, '#remove-avatar');
    await expectCentered(page, '#edit-profile');
   }
   expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
   await page.getByRole('button', {name:'Изменить данные'}).click();
   await expect(page.getByRole('textbox', {name:'ФИО', exact:true})).toBeFocused();
   expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
   await page.locator('#cancel-profile-edit').click();
  }
  await page.locator('#avatar-file').setInputFiles({name:'broken.png', mimeType:'image/png', buffer:Buffer.from('bad image')});
  await expect(page.locator('#avatar-form [role=alert]')).toContainText('Не удалось открыть изображение');
  await expect(page.getByRole('button', {name:'Сохранить фото'})).toBeDisabled();
  await expect(accountAvatar).toHaveAttribute('src', photo);
  await page.getByRole('button', {name:'Специалист', exact:true}).click();
  await page.getByRole('button', {name:'Профиль', exact:true}).click();
  await expect(page.locator('#profile-view')).toContainText('ФИО после обновления');
  await expect(page.locator('#profile-view')).toContainText('profile-updated@example.test');
  await expect(page.locator('#profile-view')).toContainText('Неизменяемый логин');
  await expect(page.locator('#profile-form')).toBeHidden();

  await page.goto('/#catalog');
  const publicCard = page.getByRole('button', {name:'Профиль: ФИО после обновления'});
  await expect(publicCard.locator('img')).toHaveAttribute('src', photo);
  await publicCard.first().click();
  await expect(page.locator('#modal .profile-head img')).toHaveAttribute('src', photo);
  await page.reload();
  await expect(accountAvatar).toHaveAttribute('src', photo);

  await admin.getByRole('button', {name:'Специалисты и услуги'}).click();
  const person = admin.locator('.admin-person').filter({hasText:'ФИО после обновления'});
  await person.getByRole('button', {name:'Открыть аккаунт'}).click();
  const account = admin.locator('.admin-user').filter({hasText:'ФИО после обновления'});
  const role = account.getByRole('button', {name:'Изменить роль'});
  await role.click();
  const confirmation = admin.locator('#modal');
  await confirmation.getByRole('button', {name:'Отмена', exact:true}).click();
  await expect(role).toBeVisible();
  await role.click();
  await confirmation.locator('select[name=role]').selectOption('client');
  await confirmation.getByLabel('Причина снятия прав').fill('Профиль закрыт по просьбе специалиста.');
  await confirmation.getByRole('button', {name:'Сохранить роль', exact:true}).click();
  await expect(account.locator('summary')).toContainText('Клиент');
  await admin.getByRole('button', {name:'Журнал действий'}).click();
  await expect(admin.locator('.audit-log')).toContainText('Профиль закрыт по просьбе специалиста.');
  await page.reload();
  await expect(publicCard).toHaveCount(0);
  const session = await (await page.request.get('/api/session')).json();
  expect(session.user.role).toBe('client');
  expect(session.user.avatar).toBe(photo);
 } finally {
  await admin.close();
 }
});
