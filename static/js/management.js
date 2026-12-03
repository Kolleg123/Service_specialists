function openNotificationDetails({message, subject, event, created_at, target}) {
 const item = target?.item;
 const titles = {
  specialist_approved:'Заявка специалиста одобрена', specialist_rejected:'Заявка специалиста отклонена',
  specialist_revoked:'Права специалиста сняты', service_approved:'Услуга одобрена', service_rejected:'Услуга отклонена',
  confirmed:message.startsWith('Новая запись клиента') ? 'Новая запись клиента' : 'Запись подтверждена',
  cancelled:'Запись отменена', completed:'Встреча завершена',
  support_created:'Новое обращение в поддержку', support_resolved:'Поддержка ответила',
  payment_pending:'Платёж ожидает подтверждения', payment_succeeded:'Платёж подтверждён',
  payment_canceled:'Платёж отменён', payment_failed:'Ошибка оплаты',
  refund_pending:'Ожидается возврат', refund_succeeded:'Возврат выполнен', refund_canceled:'Возврат отменён'
 };
 const title = subject || titles[event] || 'Уведомление';
 let copy = message;
 let fields = [];
 let content = '';
 let label;
 if (target?.kind === 'booking') {
  fields = [['Услуга',item.title], ['Специалист',item.specialist],
   ['Встреча', date(item.starts_at) + (item.booking_mode === 'day' ? '' : ' · ' + time(item.starts_at))],
   ['Причина отмены',item.cancel_reason]];
  if (['confirmed','cancelled','completed'].includes(event)) copy = '';
  label = 'Открыть запись';
 } else if (target?.kind === 'service') {
  fields = [['Услуга',item.draft?.title || item.title], ['Формат',item.mode],
   ['Длительность',item.duration + ' мин'], ['Цена',money(item.price)],
   ['Причина отклонения',event === 'service_rejected' ? (item.draft_reason || item.moderation_reason) : null]];
  copy = '';
  label = 'Открыть услуги';
 } else if (target?.kind === 'application') {
  if (event === 'specialist_approved' && state.user.role === 'master') {
   copy = 'Вам доступен режим «Специалист».';
   label = 'Открыть кабинет специалиста';
  } else if (event === 'specialist_rejected') {
   copy = '';
   fields = [['Причина отклонения',item.reason]];
   label = 'Открыть заявку';
  }
 } else if (target?.kind === 'support') {
  fields = [['Тема',item.title]];
  if (state.user.role === 'admin') fields.push(['Автор',item.sender_name]);
  content = supportDetails(item);
  copy = '';
  label = 'Открыть обращение';
 } else if (!['specialist_revoked','admin_message'].includes(event)) {
  content = '<p class="muted">Связанный объект больше недоступен.</p>';
 }
 const status = event.endsWith('_approved') ? ['Одобрено','approved'] :
  event.endsWith('_rejected') ? ['Отклонено','rejected'] :
  event === 'specialist_revoked' ? ['Клиент','rejected'] : null;
 modal(`<article class="notice-detail">
  <h2>${esc(title)}</h2>
  <div class="notice-meta"><time datetime="${esc(created_at)}">${date(created_at)} · ${time(created_at)} (Киров)</time>
   ${status ? `<span class="badge ${status[1]}">${status[0]}</span>` : ''}</div>
  ${event === 'admin_message' ? '<p class="muted">Сообщение администрации</p>' : ''}
  ${copy ? `<p class="notice-copy">${esc(copy)}</p>` : ''}
  ${fields.some(([,value]) => value) ? `<dl class="detail-grid">${fields.filter(([,value]) => value)
   .map(([key,value]) => `<dt>${esc(key)}</dt><dd>${esc(value)}</dd>`).join('')}</dl>` : ''}
  ${content}
  ${label ? `<button id="${target.kind === 'support' ? 'support-go' : 'notification-go'}" class="button">${label}</button>` : ''}
 </article>`);
 const go = $('#notification-go, #support-go');
 if (!go) return;
 go.onclick = async () => {
  dashboardMode = target.mode;
  dashboardTab = target.tab;
  dashboardStatusFilter = 'all';
  if (event === 'specialist_approved') {
   dashboardMode = 'master';
   dashboardTab = 'bookings';
  }
  if (target.kind === 'support') {
   supportView.status = 'all';
   supportView.open.add(item.id);
  }
  closeModal();
  try {
   await dashboard();
   const attribute = {booking:'data-booking-id', service:'data-service-id', support:'data-support-id'}[target.kind];
   if (attribute) $(`[${attribute}="${item.id}"]`)?.scrollIntoView({block:'center'});
  } catch (error) {
   toast(error.message, 'error');
  }
 };
}

function managementConfirmation(title, description, reason, action, options = {}) {
 modal(`<h2>${esc(title)}</h2><p>${esc(description)}</p>
  <form id="management-confirmation">
   ${reason ? `<label class="field">${options.reasonLabel || 'Причина отмены (необязательно)'}<textarea name="reason" maxlength="500" ${options.reasonLabel ? 'required' : ''}></textarea></label>` : ''}
   <div class="dialog-actions">
    <button id="keep-booking" class="button outline" type="button">${esc(options.back ?? 'Назад')}</button>
    <button id="confirm-cancel" class="button ${options.confirmClass || ''}">${esc(options.confirm ?? 'Да, подтвердить')}</button>
   </div>
   <p class="form-error" role="alert"></p>
  </form>`);
 $('#keep-booking').onclick = closeModal;
 const form = $('#management-confirmation');
 form.onsubmit = async event => {
  event.preventDefault();
  const button = $('#confirm-cancel', form);
  if (button.disabled) return;
  button.disabled = true;
  if (options.lockWhilePending) form.setAttribute('data-pending-deletion', '');
  try {
   const message = await action(form.elements.reason?.value ?? '');
   form.removeAttribute('data-pending-deletion');
   if (form.isConnected) closeModal();
   toast(message, 'success');
   if (location.hash === '#dashboard') await dashboard();
  } catch (error) {
   $('.form-error', form).textContent = error.message;
  } finally {
   form.removeAttribute('data-pending-deletion');
   button.disabled = false;
  }
 };
}

function serviceFormFields(profilePhone, service = {}) {
 return `<label class="field service-title-field">Название<input name="title" minlength="3" maxlength="100" required value="${esc(service.title)}"></label>
  <label class="field">Стоимость, ₽<input name="price" type="number" min="0" max="1000000" required value="${service.price ?? ''}"></label>
  <label class="field">Длительность, мин<input name="duration" type="number" min="15" max="480" required value="${service.duration ?? 60}"></label>
  ${serviceCategoryFields()}
  <label class="field">Формат<select name="mode">${['Выезд','У специалиста','Онлайн','Группа'].map(mode =>
   `<option ${mode === service.mode ? 'selected' : ''}>${mode}</option>`).join('')}</select></label>
  <div class="service-phone-field">
   <label class="phone-override"><input name="override_phone" type="checkbox" ${service.contact_phone ? 'checked' : ''}>
    Указать другой номер для этой услуги</label>
   <p class="muted phone-default">${profilePhone ? 'Номер из профиля: ' + esc(profilePhone) : 'Добавьте номер в профиле специалиста или укажите его для этой услуги.'}</p>
   <label class="field">Контактный телефон
    <input name="contact_phone" type="tel" inputmode="numeric" autocomplete="tel" placeholder="+7 (___) ___-__-__" value="${esc(service.contact_phone)}"></label>
  </div>
  <label class="field service-address-field"><span>Адрес оказания услуги</span>
   <input name="service_address" minlength="5" maxlength="250" value="${esc(service.service_address)}">
   <small class="muted">Этот адрес увидят посетители каталога.</small></label>
  <label class="field service-instructions-field">Инструкции для клиента
   <textarea name="contact_instructions" maxlength="1000" placeholder="Например, как найти вход или подключиться к встрече">${esc(service.contact_instructions)}</textarea>
   <small class="muted">Телефон и инструкции доступны участникам после записи.</small></label>`;
}

function bindServicePhone(input) {
 const initial = input.value;
 const localDigits = value => {
  const digits = value.replace(/[^0-9]/g, '');
  return value.startsWith('+7') || /^[78][0-9]{10}$/.test(digits)
   ? digits.slice(1) : digits;
 };
 const format = digits => digits
  ? '+7 (' + digits.slice(0, 3) + (digits.length >= 3 ? ') ' : '') +
    digits.slice(3, 6) + (digits.length > 6 ? '-' + digits.slice(6, 8) : '') +
    (digits.length > 8 ? '-' + digits.slice(8, 10) : '') : '';
 const complete = digits => /^[3489][0-9]{9}$/.test(digits);
 const originalDigits = localDigits(initial);
 if (complete(originalDigits) && (!initial.startsWith('+') || initial.startsWith('+7'))) {
  input.defaultValue = format(originalDigits);
 }
 const update = (digits, count = digits.length) => {
  input.value = format(digits);
  input.setCustomValidity(!digits || complete(digits) ? '' : 'Введите 10 цифр российского номера после +7.');
  let position = digits && count ? input.value.length : Math.min(4, input.value.length);
  if (digits && count < digits.length) {
   for (let i = 4, seen = 0; i < input.value.length; i++) {
    if (/[0-9]/.test(input.value[i]) && ++seen >= count) { position = i + 1; break; }
   }
  }
  input.setSelectionRange(position, position);
 };
 input.addEventListener('beforeinput', event => {
  if (event.inputType !== 'deleteContentBackward' || input.selectionStart !== input.selectionEnd ||
      !input.value.startsWith('+7 (') || input.selectionStart < 4 ||
      /[0-9]/.test(input.value[input.selectionStart - 1])) return;
  event.preventDefault();
  const digits = localDigits(input.value);
  const count = localDigits(input.value.slice(0, input.selectionStart)).length;
  update(count ? digits.slice(0, count - 1) + digits.slice(count) : digits, Math.max(0, count - 1));
 });
 input.addEventListener('input', () => {
  const count = localDigits(input.value.slice(0, input.selectionStart)).length;
  update(localDigits(input.value).slice(0, 10), count);
 });
 input.addEventListener('paste', event => {
  const pasted = event.clipboardData.getData('text').trim();
  if (!pasted) return;
  event.preventDefault();
  const digits = localDigits(pasted);
  if ((pasted.startsWith('+') && !pasted.startsWith('+7')) || digits.length > 10) {
   input.setCustomValidity('Вставьте российский номер в формате +7 (___) ___-__-__.');
   input.reportValidity();
   return;
  }
  const wholeNumber = digits.length === 10;
  const before = wholeNumber ? '' : localDigits(input.value.slice(0, input.selectionStart));
  const after = wholeNumber ? '' : input.value.slice(Math.max(4, input.selectionEnd)).replace(/[^0-9]/g, '');
  update((before + digits + after).slice(0, 10), before.length + digits.length);
 });
}

function bindServiceForm(form, path, categories, initialCategory, inModal = false) {
 bindServiceCategories(form, categories, initialCategory);
 const phone = form.elements.contact_phone;
 bindServicePhone(phone);
 const override = form.elements.override_phone;
 const syncPhone = () => {
  phone.required = override.checked;
  phone.disabled = !override.checked;
  phone.closest('label').hidden = !override.checked;
  $('.phone-default', form).hidden = override.checked;
 };
 override.onchange = syncPhone;
 syncPhone();
 const mode = form.elements.mode;
 const address = form.elements.service_address;
 const syncAddress = () => {
  const visible = ['У специалиста', 'Группа'].includes(mode.value);
  address.required = mode.value === 'У специалиста';
  address.disabled = !visible;
  address.closest('label').classList.toggle('hidden', !visible);
 };
 mode.addEventListener('change', syncAddress);
 syncAddress();
 $('[data-suggest-category]', form).onclick = () => showSupportForm('Предложение новой категории', form);
 form.onsubmit = async event => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(form));
  delete data.category_group;
  delete data.override_phone;
  data.contact_phone = override.checked ? data.contact_phone : null;
  data.price = Number(data.price);
  data.duration = Number(data.duration);
  const button = $('button[type=submit]', form);
  if (button.disabled) return;
  button.disabled = true;
  try {
   if (path === '/master/services') {
    await submitOperation(path, data);
    form.reset();
    phone.setCustomValidity('');
    syncPhone();
    syncAddress();
    form.updateServiceDirectory(categories);
   } else {
    await api(path, data);
   }
   if (inModal && form.isConnected) closeModal();
   toast('Услуга отправлена на проверку', 'success');
   dashboard().catch(error => toast(error.message, 'error'));
  } catch (error) {
   $('.form-error', form).textContent = error.message;
  } finally {
   button.disabled = false;
  }
 };
}

function renderManagedServices(root, services, categories, profilePhone) {
 if (!$('#service-form', root)) {
  root.innerHTML = `<h2>Мои услуги</h2><div class="service-list"></div>
   <h3>Добавить услугу</h3><form id="service-form" class="panel service-form">${serviceFormFields(profilePhone)}
   <button type="submit" class="button">Добавить услугу +</button><p class="form-error" role="alert"></p></form>`;
  bindServiceForm($('#service-form', root), '/master/services', categories);
 } else {
  const form = $('#service-form', root);
  form.updateServiceDirectory(categories);
  $('.phone-default', form).textContent = profilePhone ? 'Номер из профиля: ' + profilePhone :
   'Добавьте номер в профиле специалиста или укажите его для этой услуги.';
 }
 const list = $('.service-list', root);
 const snapshot = JSON.stringify([services, categories, profilePhone]);
 if (list.dataset.snapshot === snapshot) return;
 list.dataset.snapshot = snapshot;
 list.innerHTML = services.map(service => `
  <article class="panel service-row" data-service-id="${service.id}">
   <div><h3>${esc(service.title)}</h3><p>${esc(service.mode)} · ${service.duration} мин ·
    ${serviceStatus[service.moderation_status]}${service.active ? '' : ' · Скрыта'}</p>
   <p>${esc(serviceCategoryLabel(categories, service.category_id))}</p>
   <strong class="service-price">${money(service.price)}</strong>
   <p>${service.contact_phone ? 'Отдельный номер: ' + esc(service.contact_phone) :
    profilePhone ? 'Номер из профиля: ' + esc(profilePhone) : 'Контактный телефон не указан'}</p>
   ${service.draft ? `<p>Изменения «${esc(service.draft.title)}» · ${serviceStatus[service.draft_status]} · ${esc(serviceCategoryLabel(categories, service.draft.category_id))}</p>` : ''}
   ${(service.draft_reason || service.moderation_reason) ? `<p>Причина отклонения: ${esc(service.draft_reason || service.moderation_reason)}</p>` : ''}
   <div class="dialog-actions"><button data-edit-service class="button outline">Изменить</button>
   <button data-delete-service class="button outline">Удалить</button></div></div>
  </article>`).join('');
 for (const service of services) {
  const row = $(`[data-service-id="${service.id}"]`, root);
  $('[data-edit-service]', row).onclick = () => {
   const edited = service.draft ?? service;
   modal(`<h2>Изменить услугу</h2><form id="edit-service-form" class="service-form">${serviceFormFields(profilePhone, edited)}
    <button type="submit" class="button">Отправить на проверку</button><p class="form-error" role="alert"></p></form>`, 'service-editor');
   bindServiceForm($('#edit-service-form'), `/master/services/${service.id}/edit`, categories, edited.category_id, true);
  };
  $('[data-delete-service]', row).onclick = async () => {
   try {
    const {services: updated} = await api('/master');
    if (!row.isConnected) return;
    const current = updated.find(item => item.id === service.id);
    if (!current) return toast('Услуга уже недоступна', 'warning');
    const warning = current.upcoming_count ? `Предстоящих записей: ${current.upcoming_count}. ` : '';
    managementConfirmation('Удалить услугу?', warning + 'Существующие записи сохранятся. Новые записи будут недоступны.',
     false, async () => {
      await api(`/master/services/${service.id}/delete`, {confirm:true, upcoming_count:current.upcoming_count});
      return 'Услуга удалена';
     });
   } catch (error) {
    toast(error.message, 'error');
   }
  };
 }
}

let focusAdminUser = null;

function renderAdminUsers(root, users) {
 const roles = {client:'Клиент',master:'Специалист',admin:'Администратор'};
 root.innerHTML = `<h2>Пользователи</h2>
  <div class="admin-user-filters">
   <label class="field">Поиск<input id="user-query" type="search" placeholder="Имя, логин или почта"></label>
   <label class="field">Роль<select id="user-role"><option value="">Все роли</option>
    ${Object.entries(roles).map(([key, label]) => `<option value="${key}">${label}</option>`).join('')}</select></label>
   <label class="field">Сортировка<select id="user-sort">
    <option value="1">По имени (А–Я)</option><option value="-1">По имени (Я–А)</option>
   </select></label>
  </div>
  <p class="muted" id="user-count" role="status"></p><div id="user-results"></div>`;
 const search = $('#user-query', root);
 const role = $('#user-role', root);
 const sort = $('#user-sort', root);
 const results = $('#user-results', root);
 const open = new Set(focusAdminUser ? [focusAdminUser] : []);
 const draw = () => {
  const query = search.value.trim().toLocaleLowerCase('ru');
  const filtered = users.filter(user => (!role.value || user.role === role.value) &&
   [user.name,user.username,user.email].some(value => value?.toLocaleLowerCase('ru').includes(query)));
  filtered.sort((a,b) => sort.value * a.name.localeCompare(b.name, 'ru') || a.id-b.id);
  $('#user-count', root).textContent = 'Найдено: ' + filtered.length;
  results.innerHTML = filtered.length ? filtered.map(user => `
   <details class="panel admin-user" data-account-id="${user.id}" ${open.has(user.id) ? 'open' : ''}>
    <summary><strong>${esc(user.name)}</strong><span class="badge ${user.role === 'master' ? 'approved' : ''}">${roles[user.role]}</span></summary>
    <div class="admin-user-body">
     <dl class="detail-grid"><dt>Логин</dt><dd>${esc(user.username || '—')}</dd>
      <dt>Почта</dt><dd>${esc(user.email || '—')}</dd></dl>
     ${user.specialist ? `<h3>Профиль специалиста</h3>
      <dl class="detail-grid"><dt>Профессия</dt><dd>${esc(user.specialist.profession || '—')}</dd>
       <dt>Категория</dt><dd>${esc(user.specialist.category || '—')}</dd>
       <dt>Каталог</dt><dd>${user.specialist.active ? 'Опубликован' : 'Скрыт'}</dd>
       <dt>Описание</dt><dd>${esc(user.specialist.bio || '—')}</dd></dl>
      <h3>Услуги</h3>${user.specialist.services.length ? `<ul class="admin-user-services">${user.specialist.services
       .map(service => `<li>${esc(service.title)}${service.active ? '' : ' · Скрыта'}</li>`).join('')}</ul>` :
       '<p class="muted">Услуг пока нет.</p>'}` : ''}
     <div class="dialog-actions admin-user-actions">
      <button class="button outline" data-user-action="message">Написать пользователю</button>
      ${user.id !== state.user.id ? '<button class="button outline" data-user-action="role">Изменить роль</button><button class="button outline danger" data-user-action="delete">Удалить аккаунт</button>' : ''}
     </div>
    </div>
   </details>`).join('') : '<p class="empty">По выбранным условиям пользователей нет.</p>';
 };
 search.oninput = role.onchange = sort.onchange = draw;
 results.addEventListener('toggle', event => {
  const row = event.target;
  const id = Number(row.dataset.accountId);
  if (!id) return;
  if (row.open) open.add(id);
  else open.delete(id);
 }, true);
 results.onclick = event => {
  const action = event.target.closest('[data-user-action]');
  if (action) {
   const user = users.find(user => user.id === Number(action.closest('[data-account-id]').dataset.accountId));
   adminUserAction(user, action.dataset.userAction, roles);
   return;
  }

 };
 draw();
 if (focusAdminUser) {
  const summary = $(`[data-account-id="${focusAdminUser}"] summary`, root);
  summary?.focus();
  focusAdminUser = null;
 }
}

function adminUserAction(user, action, roles) {
 const base = `/admin/users/${user.id}`;
 if (action === 'delete') {
  managementConfirmation('Удалить аккаунт?',
   `${user.name} потеряет доступ к аккаунту. Записи и платежи останутся в истории, личные данные будут обезличены.`,
   false, async () => {
    await api(base, undefined, 'DELETE');
    return 'Аккаунт удалён';
   }, {back:'Отмена',confirm:'Удалить аккаунт',confirmClass:'danger-solid',lockWhilePending:true});
  return;
 }
 const messaging = action === 'message';
 const choices = user.role === 'client' ? ['master', 'admin'] : user.role === 'master' ? ['client', 'admin'] : ['client'];
 modal(`<h2>${messaging ? 'Написать пользователю' : 'Изменить роль'}</h2>
  <p>${esc(user.name)} · ${roles[user.role]}</p><form id="admin-user-form">
   ${messaging ? `<label class="field">Тема<input name="subject" required maxlength="120"></label>
    <label class="field">Текст сообщения<textarea name="body" required maxlength="2000"></textarea></label>` :
    `<label class="field">Новая роль<select name="role" required><option value="">Выберите роль</option>
     ${choices.map(role => `<option value="${role}">${roles[role]}</option>`).join('')}</select></label>
    <p data-role-help class="muted"></p><button type="button" class="text-button" data-open-applications hidden>Открыть заявки специалистов</button>
    ${user.role === 'master' ? '<label class="field">Причина снятия прав<textarea name="reason" required maxlength="500"></textarea></label>' : ''}
    <label class="role-confirm" hidden><input type="checkbox" name="confirm"> Подтверждаю выдачу прав администратора</label>`}
   <div class="dialog-actions"><button type="button" class="button outline" data-back>Отмена</button>
    <button type="submit" class="button">${messaging ? 'Отправить' : 'Сохранить роль'}</button></div>
   <p class="form-error" role="alert"></p>
  </form>`);
 const form = $('#admin-user-form');
 $('[data-back]', form).onclick = closeModal;
 if (!messaging) $('[data-open-applications]', form).onclick = () => {
  closeModal();
  specialistApplicationFilter = 'pending';
  dashboardTab = 'specialist-applications';
  dashboard().catch(error => toast(error.message, 'error'));
 };
 if (!messaging) form.elements.role.onchange = () => {
  const role = form.elements.role.value;
  form.elements.confirm.closest('label').hidden = role !== 'admin';
  form.elements.confirm.required = role === 'admin';
  $('[data-open-applications]', form).hidden = role !== 'master';
  $('[data-role-help]', form).textContent = role === 'admin'
   ? 'Пользователь получит доступ к управлению аккаунтами, ролями, заявками и журналом действий.'
   : role === 'master' ? 'Права выдаются через одобрение текущей заявки пользователя. Если заявки нет, попросите его подать её.' : '';
 };
 form.onsubmit = async event => {
  event.preventDefault();
  const button = $('button[type=submit]', form);
  if (button.disabled) return;
  const data = Object.fromEntries(new FormData(form));
  if (!messaging) data.confirm = form.elements.confirm.checked;
  const error = $('.form-error', form);
  error.textContent = '';
  form.setAttribute('data-pending-deletion', '');
  button.disabled = true;
  try {
   if (messaging) await submitOperation(base + '/message', data);
   else await api(base + '/role', data);
   form.removeAttribute('data-pending-deletion');
   closeModal();
   if (!messaging) {
    focusAdminUser = user.id;
    dashboard().catch(error => toast(error.message, 'error'));
   }
   toast(messaging ? 'Сообщение отправлено' : 'Роль изменена', 'success');
  } catch (failure) {
   error.textContent = failure.message;
  } finally {
   form.removeAttribute('data-pending-deletion');
   button.disabled = false;
  }
 };
}
