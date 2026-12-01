# Схема базы данных «Свободно.»

## Запись на услугу

```mermaid
erDiagram
    SPECIALISTS ||--o{ SERVICES : offers
    SERVICES ||--o{ SLOTS : has
    SLOTS ||--o{ BOOKINGS : reserves
    USERS ||--o{ BOOKINGS : creates

    SPECIALISTS {
        integer id PK
        text name
        text photo
    }
    SERVICES {
        integer id PK
        integer specialist_id FK
        text mode
        text contact_phone
    }
    SLOTS {
        integer id PK
        integer service_id FK
        text starts_at
        text ends_at
        text booking_mode
        integer capacity
        integer active
    }
    USERS {
        integer id PK
        integer specialist_id FK
        text role
    }
    BOOKINGS {
        integer id PK
        integer slot_id FK
        integer user_id FK
        text status
        text address
        text address_source
        text service_details
    }
```

- Специалист слота определяется по `slots.service_id → services.id → services.specialist_id`. Поле `slots.specialist_id` и прежний индекс удалены. API свободных слотов вычисляет `specialist_id` через услугу.
- Индексы `slot_service_start (service_id, starts_at)` и `service_specialist (specialist_id)` поддерживают поиск по услугам и специалисту. Частичный уникальный индекс `booking_active_user_slot (user_id, slot_id)` действует для подтверждённых записей. Вместимость и пересечения между услугами проверяются в транзакции.
- Для выезда `bookings.address_source` принимает `geocoded` после проверки геокодером или `manual` при резервном вводе. Для старых записей и других форматов значение `NULL`. Поле `service_details` хранит снимок условий визита на момент записи.
- Новые российские контактные телефоны услуг хранятся как `+7XXXXXXXXXX`. Старые номера, соответствующие маске, приводятся к этому виду. Остальные сохранённые значения и исторические снимки остаются доступны. В демо прежние вымышленные номера оставлены без изменений.

## Модерация фото

```mermaid
erDiagram
    SPECIALISTS ||--o| SPECIALIST_PHOTOS : submits
    USERS ||--o{ SPECIALIST_PHOTOS : uploads
    SPECIALIST_PHOTOS {
        integer id PK
        integer specialist_id FK,UK
        integer user_id FK
        text url UK
        text status
        text reason
        text created_at
    }
```

У специалиста хранится максимум одна актуальная версия заявки со статусом `pending`, `approved` или `rejected`. Каталог берёт опубликованное фото из `specialists.photo`. После одобрения приложение записывает тот же URL в `users.avatar`. Прежние и демонстрационные изображения остаются опубликованными до замены или удаления. Файлы лежат отдельно от SQLite и выдаются через Flask.

## Остальные связи

| Таблица | Внешние ключи или связь |
| --- | --- |
| `users` | `specialist_id → specialists.id` для аккаунта специалиста |
| `specialist_schedules` | `specialist_id → specialists.id`, одновременно первичный ключ |
| `service_categories` | `parent_id` и `replacement_id → service_categories.id`. Услуги ссылаются через `category_id`, специалисты через `category_group_id`. |
| `booking_payments` | `booking_id → bookings.id`. Хранит состояние попытки оплаты и возврата ЮKassa. |
| `reviews` | `user_id → users.id`, `specialist_id → specialists.id`, уникальный `booking_id → bookings.id` |
| `specialist_applications`, `searches`, `password_reset_tokens`, `idempotent_operations` | `user_id → users.id` |
| `support_requests` | `user_id` и `admin_id → users.id` |
| `notifications` | `user_id → users.id`. По типу события возможна ссылка на запись, услугу, заявку специалиста, обращение или платёж. |
| `outgoing_notifications` | `recipient_id → users.id`, `booking_id → bookings.id` |
| `notification_reminders` | `booking_id → bookings.id` |
| `audit_log` | `actor_id → users.id`. Объект действия хранится как тип и ID. |
| `seed_meta`, `seed_entities` | Режим базы, применённые обновления и манифест демоданных |
| `revoked_sessions`, `password_reset_requests` | Отозванные сеансы и счётчики запросов восстановления |

Для слайда со схемой оставьте цепочку `specialists → services → slots → bookings`, связь `users → bookings` и блок `specialist_photos`. На слайде со сценарием записи покажите выбор адреса на карте и резервный ручной ввод. На слайде кабинета администратора можно показать очередь фото со статусами.
