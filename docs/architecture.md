# Проектирование

Диаграммы описывают текущую учебную версию. Исходники находятся прямо на этой странице в Mermaid и отображаются на GitHub. Облачный узел показывает предложенное размещение на VM. Факт развёртывания подтверждается публичной ссылкой в отчёте.

## Концептуальная модель

Один пользователь создаёт несколько заявок. В заявке выбирается одна конкретная единица оборудования и интервал. Категория пользователя — студент или сотрудник. Администратор принимает решение в панели или Telegram, фиксирует выдачу и возврат в панели. История событий сохраняет фактические переходы. Избранное и профиль участвуют в подборе техники. Уведомление создаётся вместе с событием и доставляется отдельным процессом бота.

Тип ERD, нотация Mermaid ER. Нужна для согласования сущностей и связей перед работой с БД и аналитикой.

```mermaid
erDiagram
    users ||--o{ bookings : creates
    equipment ||--o{ bookings : reserved
    bookings ||--o{ booking_events : records
    users ||--o{ favorites : saves
    equipment ||--o{ favorites : included
    users ||--o{ notifications : receives
    bookings ||--o{ notifications : produces
    users ||--o{ usage_events : interacts
    bookings ||--o{ booking_keys : deduplicates
    users {
        string id PK
        string role
        string user_type
        string preferred_category
        int telegram_chat_id
        boolean subscribed
    }
    equipment {
        int id PK
        string inventory_code
        string name
        string category
        string condition
    }
    bookings {
        int id PK
        string student_id FK
        int equipment_id FK
        datetime start_at
        datetime end_at
        string purpose
        string status
    }
    booking_events {
        int id PK
        int booking_id FK
        string actor_id
        string action
        datetime at
    }
    notifications {
        int id PK
        string user_id FK
        int booking_id FK
        string text
        string status
        int attempts
    }
```

Поле `student_id` сохраняет имя из первого модуля. В текущей версии оно используется и для сотрудников. `users.role` отвечает за доступ, `users.user_type` — за категорию заявителя. Это позволяет сохранить прежний API.

## C4, контекст

Тип C4 System Context, нотация Mermaid C4. Показывает границы сервиса и внешние системы. Полезна для обсуждения состава проекта с преподавателем и участниками.

```mermaid
C4Context
    title Сервис бронирования оборудования ЦАВТ
    Person(requester, "Студент или сотрудник", "Выбирает технику, создаёт и отслеживает заявки")
    Person(admin, "Администратор ЦАВТ", "Рассматривает заявки, оформляет выдачу и возврат")
    System(system, "Сервис бронирования", "Каталог, заявки, история, уведомления и аналитика")
    System_Ext(telegram, "Telegram Bot API", "Приём команд и доставка уведомлений")
    System_Ext(datalens, "Yandex DataLens", "Пять графиков по выгрузке заявок")
    Rel(requester, system, "Использует веб-профиль")
    Rel(requester, telegram, "Отправляет команды")
    Rel(admin, system, "Работает в веб-панели")
    Rel(admin, telegram, "Авторизуется и рассматривает заявки")
    Rel(system, telegram, "Получает команды и отправляет ответы", "HTTPS / JSON")
    Rel(system, datalens, "Экспортирует данные через CSV")
```

## C4, контейнеры

Тип C4 Container, нотация Mermaid C4. Распределяет ответственность между клиентами, API, хранилищем и внешним сервисом аналитики. Полезна для запуска и диагностики. В терминах C4 SQLite показана контейнером хранения, физически это файл в volume.

```mermaid
C4Container
    title Учебная версия ЦАВТ на одной виртуальной машине
    Person(user, "Студент или сотрудник")
    Person(admin, "Администратор")
    System_Ext(tg, "Telegram Bot API")
    System_Ext(dl, "DataLens")
    System_Boundary(vm, "Yandex Compute Cloud VM — предлагаемое размещение") {
        Container(web, "Веб-панель", "HTML / CSS / JavaScript", "Каталог и формы администратора")
        Container(api, "API и проверка сроков", "Python / FastAPI", "Бизнес-правила, профиль, уведомления, CSV")
        Container(bot, "Telegram-клиент", "Python / HTTPX", "Long polling и доставка уведомлений")
        ContainerDb(db, "База", "SQLite / Docker volume", "Заявки, история, настройки, очередь уведомлений")
    }
    Rel(user, tg, "Команды")
    Rel(admin, web, "Действия в браузере")
    Rel(admin, tg, "Вход и решения по заявкам")
    Rel(user, web, "Учебный профиль")
    Rel(web, api, "REST", "HTTP / JSON")
    Rel(bot, api, "REST и ключ сервиса", "HTTP / JSON")
    Rel(bot, tg, "getUpdates / sendMessage", "HTTPS / JSON")
    Rel(api, db, "Читает и изменяет", "SQL")
    Rel(admin, dl, "Загружает CSV и строит дашборд")
    Rel(api, dl, "CSV через ручную выгрузку")
```

## Создание заявки и решение

Тип Sequence, нотация Mermaid sequenceDiagram. Нужна при проверке клиент-серверной интеграции и сценария доставки изменений. Показывает взаимодействие Telegram API, серверных компонентов на VM и хранения.

```mermaid
sequenceDiagram
    actor User as Студент или сотрудник
    participant TG as Telegram Bot API
    participant Bot as Telegram-клиент на VM
    participant API as FastAPI на VM
    participant DB as SQLite / volume
    actor Admin as Администратор
    participant Web as Веб-панель
    User->>TG: /book и данные заявки
    Bot->>TG: getUpdates
    TG-->>Bot: Команда с Telegram ID
    Bot->>API: POST /bookings, Idempotency-Key
    API->>DB: BEGIN IMMEDIATE, проверка лимита и пересечений
    alt Интервал доступен
        API->>DB: Заявка, событие и уведомление, COMMIT
        API-->>Bot: 201, ID и pending
        Bot->>TG: sendMessage с подтверждением
        alt Решение в панели
            Admin->>Web: Рассмотреть заявку
            Web->>API: POST /bookings/id/decision
        else Решение в Telegram
            Admin->>TG: /admin, затем /approve или /reject
            Bot->>TG: getUpdates
            TG-->>Bot: Команда с Telegram ID
            Bot->>API: Вход и POST /bookings/id/decision
        end
        API->>DB: Повторная проверка, решение и уведомление
        Bot->>API: Получить уведомление с временной блокировкой
        Bot->>TG: sendMessage с результатом
        Bot->>API: Подтвердить доставку
        TG-->>User: Сообщение о решении
    else Конфликт
        API-->>Bot: 409 и объяснение
        Bot->>TG: sendMessage с причиной
    end
```

## Состояния заявки

Тип State Machine, нотация Mermaid stateDiagram. Используется при разработке и проверке допустимости операций.

```mermaid
stateDiagram-v2
    [*] --> pending: Создание
    pending --> needs_info: Уточнение
    needs_info --> pending: Исправление
    pending --> approved: Одобрение
    pending --> rejected: Отказ
    needs_info --> rejected: Отказ
    pending --> cancelled: Отмена
    needs_info --> cancelled: Отмена
    approved --> cancelled: Отмена до выдачи
    approved --> issued: Выдача
    issued --> overdue: Проверка срока
    issued --> returned: Возврат
    overdue --> returned: Возврат
    returned --> [*]
    cancelled --> [*]
    rejected --> [*]
```

Повреждение при возврате завершает заявку и меняет `equipment.condition` на `maintenance`. Каталог остаётся доступным для просмотра, новое бронирование этой единицы отклоняется.

## Обработчики и экранные формы

Создание заявки выполняет проверку часового пояса и будущего периода, проверяет роль, состояние техники, лимит и просрочки пользователя. В одной транзакции `BEGIN IMMEDIATE` проверяет пересечения активных заявок, сохраняет заявку, событие и уведомление. Повтор запроса с тем же ключом и теми же данными возвращает существующую заявку. Другие данные с уже использованным ключом приводят к 409.

Проверка сроков запускается внутри процесса API раз в минуту, а также вручную через `POST /admin/jobs/overdue-check`. Она переводит истёкшие `issued` в `overdue` и добавляет событие с уведомлением. Повторная проверка сохраняет уже зафиксированную просрочку. Запрет на новые заявки вычисляется по текущим невозвращённым выдачам. После возврата запрет снимается.

Бот забирает уведомление, помечает его как отправляемое с арендой на 120 секунд, обращается к Telegram и подтверждает результат. При временной ошибке предусмотрен повтор, максимум пять попыток. Если отправка удалась, но подтверждение доставки потеряно, уведомление может быть доставлено повторно. В этой учебной реализации гарантируется повторная попытка доставки, полностью исключить дубли Telegram-сообщений нельзя.

| Форма | Элементы | Взаимодействие |
| --- | --- | --- |
| Каталог | Поиск, категория, начало и конец, проверка, избранное | `GET /equipment`, `PUT/DELETE /favorites/id` |
| Новая заявка | Единица, две даты, цель, отправка | `POST /bookings`; ошибка оставляет введённые значения |
| Заявки администратора | Статус, одобрение, уточнение, отказ, выдача, возврат | Методы `/bookings/id/*`; результат обновляет список |
| Профиль | Категория заявителя, интересующая техника, подписка | `PATCH /profile`, затем новый `GET /recommendations` |
| Аналитика | Показатели и выгрузка | `GET /admin/analytics`, `GET /admin/analytics/bookings.csv` |

Административная сессия Telegram хранится в `users.admin_until`. Backend проверяет разрешённый Telegram ID и срок сессии при каждом обращении. Команда `/logout` снимает роль администратора и очищает срок сессии. После перезапуска приложения действующая сессия сохраняется до истечения срока или отзыва доступа.
