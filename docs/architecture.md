# Проектирование

Диаграммы описывают текущую версию. Исходники находятся прямо на этой странице в Mermaid и отображаются на GitHub. Облачная схема соответствует подготовленному запуску в Cloud Functions и YDB Serverless. Факт развёртывания подтверждается публичной ссылкой в отчёте.

## Концептуальная модель

Один пользователь создаёт несколько заявок. В заявку включается одна или несколько единиц оборудования на общий период и с общей целью. Состав хранится в `booking_equipment`. Категория пользователя — студент или сотрудник. Администратор принимает решение в панели или Telegram, фиксирует выдачу и возврат всего комплекта в панели. Состояние при возврате хранится для каждой единицы. История событий сохраняет переходы заявки. Избранное и профиль участвуют в подборе техники. Уведомление создаётся вместе с событием и доставляется обработчиком таймера.

Тип ERD, нотация Mermaid ER. Нужна для согласования сущностей и связей перед работой с БД и аналитикой.

```mermaid
erDiagram
    users ||--o{ bookings : creates
    equipment ||--o{ booking_equipment : reserved
    bookings ||--|{ booking_equipment : contains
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
        datetime start_at
        datetime end_at
        string purpose
        string status
    }
    booking_equipment {
        int booking_id PK,FK
        int equipment_id PK,FK
        int position
        string return_condition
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

Совместимое поле `bookings.equipment_id` содержит первую единицу. Полный состав возвращается в API как `equipment_ids`.
Существующие одиночные заявки автоматически получают одну строку состава. Изменения всего комплекта выполняются атомарно.
Повреждение отмечается для выбранных единиц; исправные элементы комплекта остаются доступными после возврата.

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

Тип C4 Container, нотация Mermaid C4. Распределяет ответственность между клиентами, шлюзом, функцией, хранилищем и аналитикой. Полезна для запуска и диагностики. API и команды бота являются модулями одного исполняемого контейнера Cloud Functions.

```mermaid
C4Container
    title ЦАВТ в Cloud Functions и YDB Serverless
    Person(user, "Студент или сотрудник")
    Person(admin, "Администратор")
    System_Ext(tg, "Telegram Bot API")
    System_Ext(dl, "DataLens")
    System_Boundary(cloud, "Yandex Cloud") {
        Container(web, "Веб-панель", "HTML / CSS / JavaScript", "Каталог и формы администратора")
        Container(gateway, "Публичный шлюз", "API Gateway / HTTPS", "Страницы, REST и webhook")
        Container(api, "API и Telegram-клиент", "Cloud Functions / Python / FastAPI", "Правила, команды, диалоги, уведомления, CSV")
        Container(timer, "Таймер", "Cloud Functions trigger", "Проверка просрочек и доставка уведомлений")
        ContainerDb(db, "Постоянный снимок", "YDB Serverless", "Заявки, история, настройки, диалоги и очереди")
    }
    Rel(user, tg, "Команды")
    Rel(admin, web, "Действия в браузере")
    Rel(admin, tg, "Вход и решения по заявкам")
    Rel(user, web, "Каталог и заявки")
    Rel(web, gateway, "REST", "HTTPS / JSON")
    Rel(tg, gateway, "Webhook", "HTTPS / JSON")
    Rel(gateway, api, "Вызывает приватную функцию", "IAM")
    Rel(timer, api, "Событие по расписанию", "IAM")
    Rel(api, tg, "sendMessage / answerCallbackQuery", "HTTPS / JSON")
    Rel(api, db, "Читает и сохраняет state-v1", "SerializableRW")
    Rel(admin, dl, "Загружает CSV и строит дашборд")
    Rel(api, dl, "CSV через ручную выгрузку")
```

## Создание заявки и решение

Тип Sequence, нотация Mermaid sequenceDiagram. Нужна при проверке клиент-серверной интеграции и доставки изменений. Показывает взаимодействие Telegram API, Cloud Functions и YDB.

```mermaid
sequenceDiagram
    actor User as Студент или сотрудник
    participant TG as Telegram Bot API
    participant Bot as Обработчик webhook
    participant API as FastAPI в функции
    participant DB as YDB Serverless
    participant Timer as Облачный таймер
    actor Admin as Администратор
    participant Web as Веб-панель
    User->>TG: /book и данные заявки
    TG->>Bot: Webhook с Telegram ID и секретом
    Bot->>API: POST /bookings, Idempotency-Key
    API->>DB: Начать транзакцию и прочитать записи
    Note over API: Проверить лимит и пересечения в памяти
    alt Интервал доступен
        API->>DB: Заявка, событие и уведомление, COMMIT
        API-->>Bot: 201, ID и pending
        Bot->>TG: sendMessage с подтверждением
        alt Решение в панели
            Admin->>Web: Рассмотреть заявку
            Web->>API: POST /bookings/id/decision
        else Решение в Telegram
            Admin->>TG: /admin, затем /approve или /reject
            TG->>Bot: Webhook с Telegram ID
            Bot->>API: Вход и POST /bookings/id/decision
        end
        API->>DB: Повторная проверка, решение и уведомление
        Timer->>Bot: Запустить доставку уведомлений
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

Создание заявки проверяет часовой пояс и будущий период, роль, состояние техники, лимит и просрочки пользователя. Проверка пересечений и сохранение заявки, события и уведомления входят в одну транзакцию. В облаке это SerializableRW YDB с выполнением SQL-правил в памяти, локально — `BEGIN IMMEDIATE` SQLite. Повтор запроса с тем же ключом и теми же данными возвращает существующую заявку. Другие данные с уже использованным ключом приводят к 409.

Проверка сроков запускается облачным таймером раз в минуту, а также вручную через `POST /admin/jobs/overdue-check`. Локально остаётся планировщик в процессе API. Проверка переводит истёкшие `issued` в `overdue` и добавляет событие с уведомлением. Повторная проверка сохраняет уже зафиксированную просрочку. Запрет на новые заявки вычисляется по текущим невозвращённым выдачам. После возврата запрет снимается.

Бот забирает уведомление, помечает его как отправляемое с арендой на 120 секунд, обращается к Telegram и подтверждает результат. При временной ошибке предусмотрен повтор, максимум пять попыток. Если отправка удалась, но подтверждение доставки потеряно, уведомление может быть доставлено повторно. В этой учебной реализации гарантируется повторная попытка доставки, полностью исключить дубли Telegram-сообщений нельзя.

| Форма | Элементы | Взаимодействие |
| --- | --- | --- |
| Каталог | Поиск, категория, начало и конец, проверка, избранное | `GET /equipment`, `PUT/DELETE /favorites/id` |
| Новая заявка | Единица, две даты, цель, отправка | `POST /bookings`; ошибка оставляет введённые значения |
| Заявки администратора | Статус, одобрение, уточнение, отказ, выдача, возврат | Методы `/bookings/id/*`; результат обновляет список |
| Профиль | Категория заявителя, интересующая техника, подписка | `PATCH /profile`, затем новый `GET /recommendations` |
| Аналитика | Показатели и выгрузка | `GET /admin/analytics`, `GET /admin/analytics/bookings.csv` |

Административная сессия Telegram хранится в `users.admin_until`. Backend проверяет разрешённый Telegram ID и срок сессии при каждом обращении. Команда `/logout` снимает роль администратора и очищает срок сессии. После перезапуска приложения действующая сессия сохраняется до истечения срока или отзыва доступа.

## Физическое хранение опубликованной версии

Логическая ER-модель реализована таблицами SQLite. В облаке файл SQLite временный, а постоянное состояние хранит YDB: таблица `cavt_records`, ключ `state-v1`, JSON-поле `payload`. Снимок базы сжимается zlib и кодируется Base64. В том же JSON находятся диалоги, очередь и обработанные update_id. Изменение снимка сериализуется YDB-транзакцией; отправка Telegram выполняется после неё. Доменная схема выше не означает наличие отдельных таблиц users и bookings непосредственно в облачной YDB.
