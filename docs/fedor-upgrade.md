# Обновление Linux-сервера

1. В SSH перейдите в проект: `cd ~/Service_specialists`. Выполните `git status --short`, `git stash list` и `git rev-parse HEAD`. Сохраните хеш текущего коммита. Если есть изменения в отслеживаемых файлах, сохраните их отдельным `git stash push -m "before-fedor-upgrade"`. Проверьте уже существующие записи stash через `git stash show --stat stash@{0}`. Не применяйте их автоматически после обновления. Сверьте локальные исправления на сервере с новой веткой. Не добавляйте конфигурацию и резервные копии в Git.

2. Уточните файл действующей БД. Обычно это `instance/svobodno.sqlite`, но `DATABASE_PATH` или демо-режим могут указывать на другой файл. Остановите `systemctl --user stop svobodno.service` и фоновые задачи проекта, если они настроены. Сделайте закрытый каталог резервных копий командой `umask 077; BK=$(mktemp -d "$HOME/svobodno-backup.XXXXXXXX")`. Сохраните предыдущий коммит и локальную конфигурацию:
   `git rev-parse HEAD > "$BK/commit"`
   `test ! -f .env || cp -p .env "$BK/env"`
   `test ! -d instance || cp -a instance "$BK/instance"`
   Если БД или загрузки находятся вне `instance`, сохраните их отдельно. Для базы дополнительно сделайте проверенный снимок через Python. Укажите фактический путь к БД:

       DB="$PWD/instance/svobodno.sqlite"
       .venv/bin/python - "$DB" "$BK/database.sqlite" <<'PY'
       import sqlite3
       import sys
       from pathlib import Path
       source = Path(sys.argv[1]).resolve()
       with sqlite3.connect(source.as_uri() + '?mode=ro', uri=True) as db, sqlite3.connect(sys.argv[2]) as copy:
           db.backup(copy)
           if copy.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
               raise SystemExit('Копия SQLite не прошла проверку')
       print('Резервная копия SQLite проверена')
       PY

3. Получите код: `git fetch origin main`, `git switch main`, `git merge --ff-only origin/main`. При ошибке остановитесь и выясните причину. Обновите зависимости в этом окружении: `"$HOME/.local/bin/uv" pip install --python .venv/bin/python -r requirements.txt`. Если в окружении есть pip, подойдёт `.venv/bin/python -m pip install -r requirements.txt`.

4. Проверьте в локальной `.env` публичный `APP_BASE_URL` с HTTPS, путь к БД, `DEMO_MODE` и существующие SMTP/платёжные настройки. Сохраните действующий корректный `APP_SECRET`. Если ключ в `.env` отсутствует или содержит заглушку, команда ниже сгенерирует новый и запишет его без вывода в консоль. Сначала сохраните резервную копию как в шаге 2. Смена секретного ключа завершает открытые сессии. Переменная из окружения systemd имеет приоритет над `.env`. Если там задан старый секрет, исправьте его источник и после правки файла службы выполните `systemctl --user daemon-reload`.

       umask 077
       .venv/bin/python - <<'PY'
       import os
       import secrets
       import tempfile
       from pathlib import Path
       from dotenv import dotenv_values
       path = Path('.env')
       existing = dotenv_values(path).get('APP_SECRET') or ''
       if len(existing) >= 32 and existing != 'replace-with-a-long-random-secret':
           path.chmod(0o600)
           print('Существующий APP_SECRET сохранён')
       else:
           text = path.read_text() if path.exists() else ''
           with tempfile.NamedTemporaryFile(mode='w', dir='.', prefix='.env.', delete=False) as file:
               file.write(text.rstrip() + '\nAPP_SECRET=' + secrets.token_urlsafe(48) + '\n')
               temporary = file.name
           os.replace(temporary, path)
           print('Новый APP_SECRET записан в .env')
       PY

5. Сначала проверьте миграцию на копии: скопируйте `"$BK/database.sqlite"` в `"$BK/smoke.sqlite"`. Запустите `DATABASE_PATH="$BK/smoke.sqlite" DEMO_MODE=false PAYMENTS_ENABLED=false .venv/bin/python -c 'from app import create_app; create_app()'`. Для демонстрационной БД используйте `DEMO_MODE=true` и `DEMO_DATABASE_PATH` вместо `DATABASE_PATH`. Убедитесь, что окружение ручного запуска соответствует службе. Если копия открывается, запустите службу: `systemctl --user start svobodno.service`. При старте Gunicorn Flask выполнит ту же транзакционную миграцию на настроенной базе. Проверьте `systemctl --user status svobodno.service --no-pager` и `journalctl --user -u svobodno.service -n 40 --no-pager`. Проверьте HTTP 200: `curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/api/session`. Затем откройте публичный сайт, войдите старой учёткой по email и проверьте историю. Проверку почты и тестовой оплаты делайте отдельно.

6. При откате остановите службу и фоновые задания. Сохраните отдельный снимок текущей БД и загрузок, если после обновления успели появиться новые записи: их нужно учесть до восстановления. Переключитесь на прежний коммит командой `git switch --detach "$(cat "$BK/commit")"`, восстановите прежнюю конфигурацию и зависимости. Если откатываете данные, при остановленных процессах восстановите прежнюю БД из `"$BK/database.sqlite"` и согласованные загрузки. Используйте SQLite `.restore` или Python `backup()` из резервной копии в рабочий файл, чтобы не смешать снимок со старыми файлами WAL. Запустите службу и повторите проверку HTTP.

## Автоматическая доставка уведомлений

Выполняйте команды по SSH под тем же пользователем Linux, которому принадлежит `systemctl --user status svobodno.service`. Для установки из `~/Service_specialists` служба берёт Python из `.venv`, а Flask читает локальный `.env` так же, как веб-приложение. Обычная база по умолчанию — `instance/svobodno.sqlite`, демо-база — `instance/svobodno-demo.sqlite`. Запуск каждый календарный минутный интервал управляется одним `Type=oneshot` unit. Идущий запуск systemd параллельно не перезапускает. На время обновления по шагу 2 или отката по шагу 6 сначала остановите таймер, затем службу очереди.

1. Проверьте конфигурацию веб-службы локально через `systemctl --user cat svobodno.service`. Если рабочий каталог, Python или окружение отличаются, перенесите соответствующие директивы (`EnvironmentFile=`, локальные `Environment=` и другие настройки окружения) в drop-in через `systemctl --user edit svobodno-notifications.service` после установки файлов. Для изменения `ExecStart=` сначала сбросьте исходную строку пустой директивой `ExecStart=`. Используйте существующий источник секретов и проверьте совпадение `DEMO_MODE`, пути к SQLite и транспорта. Не копируйте содержимое защищённых файлов в журнал или отчёт.
2. Установите файлы из версии, развёрнутой на стенде:

   ```bash
   cd ~/Service_specialists
   install -d ~/.config/systemd/user
   install -m 0644 deploy/systemd/svobodno-notifications.{service,timer} ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemd-analyze --user verify ~/.config/systemd/user/svobodno-notifications.{service,timer}
   loginctl show-user "$(id -un)" -p Linger
   ```

   Если `Linger=no`, администратор стенда включает запуск менеджера пользователя при загрузке через `sudo loginctl enable-linger "$(id -un)"` из сессии того же пользователя. При обновлении повторите установку файлов, если они изменились. Файлы установлены вне checkout. Связь с `timers.target` и локальный drop-in сохраняются при обновлении кода.
3. До включения проверьте, что нет второго обработчика. Просмотрите `systemctl --user list-timers --all`, `systemctl list-timers --all`, проверьте `pgrep -f '[p]rocess-notifications'`, пользовательский и системный cron. Если обнаружите прежний запуск очереди, остановите его перед включением нового расписания. Укажите абсолютный путь к фактической базе вместо пути из примера и проверьте очередь в режиме чтения:

   ```bash
   DB="$PWD/instance/svobodno.sqlite"
   .venv/bin/python - "$DB" <<'PY'
   import sqlite3
   import sys
   from pathlib import Path

   with sqlite3.connect(Path(sys.argv[1]).resolve().as_uri() + '?mode=ro', uri=True) as db:
       for row in db.execute("""
           SELECT id, booking_id, recipient_id, event, status, next_attempt_at
           FROM outgoing_notifications
           WHERE status IN ('pending', 'retry')
           ORDER BY id
       """):
           print(*row)
   PY
   ```

   Проверьте также предстоящие подтверждённые записи, для которых команда может создать напоминания. Если в очереди есть события реальных пользователей, сначала согласуйте их отправку или выполняйте тест в изолированном экземпляре с отдельной БД и тестовым транспортом.
4. Включите расписание и проверьте время следующего запуска:

   ```bash
   systemctl --user enable --now svobodno-notifications.timer
   systemctl --user is-enabled svobodno-notifications.timer
   systemctl --user is-active svobodno-notifications.timer
   systemctl --user list-timers --all svobodno-notifications.timer
   journalctl --user -u svobodno-notifications.timer -u svobodno-notifications.service -n 40 --no-pager
   ```

   `Persistent=true` позволяет выполнить пропущенный запуск после выключения, поэтому первый проход может начаться сразу после включения. После остановки на время обычного обновления снова выполните `systemctl --user start svobodno-notifications.timer`.
5. Создайте одну запись через приложение от тестового аккаунта на услугу тестового специалиста. Подойдёт свободный слот через пять минут, чтобы в изолированной базе для него не появилось напоминаний за час или сутки. Подтверждение может создать отдельное событие для клиента и специалиста. Отслеживайте ключ клиента `booking:<ID записи>:confirmed:<ID клиента>`. После срабатывания таймера проверьте `sent` в журнале и статус `delivered` запросом к той же БД в режиме чтения:

   ```sql
   SELECT event_key, status, attempts, delivered_at
   FROM outgoing_notifications
   WHERE booking_id = :booking_id AND recipient_id = :client_id AND event = 'confirmed';
   ```

   Тестовый JSONL подтверждает запись в тестовый транспорт, HTTP 2xx в журнале webhook-провайдера подтверждает приём. Фактическую доставку подтверждает тестовый получатель. Дождитесь следующего запуска. В пустой очереди он даёт `sent=0`, `failed=0`, `processed=0`, а у провайдера остаётся одно событие с тем же `event_key`. Деморежим использует отдельную БД и подавляет внешний транспорт. В нём журнал и SQLite подтверждают только обработку.

   Для сценария ошибки используйте тестовый обработчик webhook с ответом HTTP 503. В журнале ожидается `failed=1`, а строка очереди остаётся в `retry` с заполненными `attempts` и `next_attempt_at`. Детали ошибки хранятся в `last_error`, в журнал команды выводятся счётчики. После пятой ошибки статус становится `failed`. Временные сбои обрабатываются правилами существующей очереди.
6. Для обслуживания приостановите расписание, затем остановите обработчик, если он ещё выполняется. При плановом обновлении дождитесь завершения активного прохода перед остановкой веб-службы. Для постоянного отключения выполните:

   ```bash
   systemctl --user disable --now svobodno-notifications.timer
   systemctl --user stop svobodno-notifications.service
   ```

## Логины существующих пользователей

Миграция добавляет nullable-поле `users.username` и уникальный индекс с игнорированием регистра. Действующие записи без логина получают его из части адреса до @, с суффиксами `_1`, `_2` при совпадении. Если основа короче трёх символов или отсутствует, используется `user<ID>`. Идентификаторы, хеши, роли и связанные данные сохраняются. Повторный запуск оставляет присвоенные логины без изменений. Старый вход по email работает, а назначенный логин показывается в профиле. Давно сохранённые адреса, совпадающие без учёта регистра, сохраняются: войти можно с точным старым адресом либо по логину. Для такого адреса восстановление по email требует сначала уточнить адрес в профиле или у администратора.
