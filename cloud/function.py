"""HTTP, webhook Telegram и таймер в одной Cloud Function."""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx

from api.storage import StorageBusy
from bot.main import Bot, TelegramError

LOG = logging.getLogger(__name__)
_runtime = None


def stamp(offset=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=offset)).isoformat(timespec='microseconds')


def reply(status, value):
    return {'statusCode': status, 'headers': {'Content-Type': 'application/json; charset=utf-8'},
            'body': json.dumps(value, ensure_ascii=False), 'isBase64Encoded': False}


class RoutingTransport(httpx.AsyncBaseTransport):
    def __init__(self, runtime, external=None):
        self.runtime = runtime
        self.external = external if external is not None else httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request):
        if request.url.host == 'cavt.internal':
            return await self.runtime.api_request(request.method, str(request.url),
                                                  headers=request.headers, content=request.content)
        return await self.external.handle_async_request(request)

    async def aclose(self):
        await self.external.aclose()


class BufferedBot(Bot):
    def __init__(self, client, cx):
        super().__init__(client)
        self.api_base = 'http://cavt.internal'
        self.cx = cx

    async def telegram(self, method, **body):
        if method not in ('sendMessage', 'answerCallbackQuery'):
            raise RuntimeError('Метод Telegram нельзя выполнять внутри транзакции')
        self.cx.execute('''INSERT INTO telegram_outbox(method,payload,next_attempt_at,created_at)
            VALUES (?,?,?,?)''', (method, json.dumps(body, ensure_ascii=False), stamp(), stamp()))
        return {}


class FunctionsRuntime:
    def __init__(self, app, database, external_transport_factory=None):
        self.app = app
        self.database = database
        self.external_transport_factory = external_transport_factory

    def client(self):
        external = self.external_transport_factory() if self.external_transport_factory else None
        return httpx.AsyncClient(transport=RoutingTransport(self, external), timeout=8)

    async def retry(self, operation):
        for attempt in range(5):
            try:
                with self.database.atomic() as cx:
                    return await operation(cx)
            except StorageBusy:
                if attempt == 4:
                    raise
                await asyncio.sleep(0.05 * (2 ** attempt))

    async def api_request(self, method, url, **kwargs):
        async def call(_cx):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                          base_url='http://cavt.internal') as client:
                return await client.request(method, url, **kwargs)
        if self.database.active.get() is not None:
            return await call(None)
        path = httpx.URL(url).path
        if path in ('/', '/dashboard', '/docs', '/redoc', '/openapi.json', '/commands') or path.startswith('/static/'):
            return await call(None)
        return await self.retry(call)

    async def webhook(self, update):
        update_id = update.get('update_id')
        if not isinstance(update_id, int) or isinstance(update_id, bool) or not 0 <= update_id <= 9223372036854775807:
            return reply(400, {'detail': 'Некорректный update_id'})
        message = update.get('message') or update.get('callback_query', {}).get('message', {})
        chat_id = message.get('chat', {}).get('id')
        if not isinstance(chat_id, int) or isinstance(chat_id, bool) or chat_id <= 0:
            return reply(200, {'ok': True})

        async with self.client() as client:
            async def process(cx):
                key = f'update:{update_id}'
                if cx.execute('SELECT 1 FROM bot_state WHERE key=?', (key,)).fetchone():
                    return
                bot = BufferedBot(client, cx)
                dialog_key = f'dialog:{chat_id}'
                stored = cx.execute('SELECT value FROM bot_state WHERE key=?', (dialog_key,)).fetchone()
                if stored:
                    bot.dialogs[chat_id] = json.loads(stored['value'])
                await bot.handle(update)
                if chat_id in bot.dialogs:
                    cx.execute('''INSERT INTO bot_state VALUES (?,?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
                               (dialog_key, json.dumps(bot.dialogs[chat_id], ensure_ascii=False)))
                else:
                    cx.execute('DELETE FROM bot_state WHERE key=?', (dialog_key,))
                cx.execute('INSERT INTO bot_state VALUES (?,?)', (key, stamp()))
            await self.retry(process)
            try:
                await self.flush_outbox(client, limit=30, seconds=20)
            except (StorageBusy, httpx.HTTPError):
                LOG.warning('Ответы Telegram сохранены для доставки по таймеру')
        return reply(200, {'ok': True})

    async def flush_outbox(self, client, limit=30, seconds=20):
        bot = Bot(client)
        bot.api_base = 'http://cavt.internal'
        started = time.monotonic()
        sent = 0
        for _ in range(limit):
            if time.monotonic() - started >= seconds:
                break
            async def claim(cx):
                cx.execute("""UPDATE telegram_outbox SET status='failed'
                    WHERE status IN ('pending','sending') AND attempts>=5 AND next_attempt_at<=?""", (stamp(),))
                row = cx.execute("""SELECT * FROM telegram_outbox WHERE status IN ('pending','sending')
                    AND attempts<5 AND next_attempt_at<=? ORDER BY id LIMIT 1""", (stamp(),)).fetchone()
                if row:
                    cx.execute("""UPDATE telegram_outbox SET status='sending',attempts=attempts+1,
                        next_attempt_at=? WHERE id=?""", (stamp(120), row['id']))
                    return dict(row)
            item = await self.retry(claim)
            if not item:
                break
            status, delay = 'delivered', 30
            try:
                await bot.telegram(item['method'], **json.loads(item['payload']))
                sent += 1
            except TelegramError as error:
                status = 'failed' if error.code in (400, 403) else 'pending'
                delay = error.retry_after
            except httpx.HTTPError:
                status, delay = 'pending', 60
            if item['attempts'] + 1 >= 5 and status == 'pending':
                status = 'failed'
            async def acknowledge(cx):
                cx.execute('UPDATE telegram_outbox SET status=?,next_attempt_at=? WHERE id=?',
                           (status, stamp(delay), item['id']))
            await self.retry(acknowledge)
        return sent

    async def tick(self):
        started = time.monotonic()
        headers = {'X-Bot-Key': os.environ['BOT_API_KEY'], 'X-Actor-Id': 'admin-1', 'X-Background-Job': '1'}
        async def prepare(cx):
            result = await self.api_request('POST', '/admin/jobs/overdue-check', headers=headers)
            result.raise_for_status()
            # Обработанные update_id нужны для повторов доставки Telegram за последние 7 суток.
            cx.execute("DELETE FROM bot_state WHERE key LIKE 'update:%' AND value<?", (stamp(-7*86400),))
            cx.execute("DELETE FROM telegram_outbox WHERE status IN ('delivered','failed') AND created_at<?",
                       (stamp(-7*86400),))
            cx.execute('DELETE FROM usage_events WHERE at<?', (stamp(-30*86400),))
            replies = cx.execute("""SELECT 1 FROM telegram_outbox WHERE status IN ('pending','sending')
                AND next_attempt_at<=? LIMIT 1""", (stamp(),)).fetchone() is not None
            notifications = cx.execute("""SELECT 1 FROM notifications n JOIN users u ON u.id=n.user_id
                WHERE u.telegram_chat_id IS NOT NULL AND u.subscribed=1
                AND n.status IN ('pending','sending') AND n.next_attempt_at<=? LIMIT 1""", (stamp(),)).fetchone() is not None
            return result.json()['newly_overdue'], replies, notifications
        overdue, replies, notifications = await self.retry(prepare)
        sent = delivered = 0
        if replies or notifications:
            async with self.client() as client:
                if replies:
                    sent = await self.flush_outbox(client, limit=30, seconds=15)
                if notifications:
                    bot = Bot(client)
                    bot.api_base = 'http://cavt.internal'
                    for _ in range(20):
                        if time.monotonic() - started > 35:
                            break
                        if not await bot.notify_once():
                            break
                        delivered += 1
        return reply(200, {'ok': True, 'overdue': overdue,
                           'replies_sent': sent, 'notifications_processed': delivered})

    async def handle(self, event):
        if isinstance(event.get('httpMethod'), str):
            headers = {key.lower(): value for key, value in (event.get('headers') or {}).items()}
            path = event.get('path', '/')
            body = event.get('body') or ''
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False)
            if event.get('isBase64Encoded'):
                try:
                    body = base64.b64decode(body, validate=True)
                except (ValueError, TypeError):
                    return reply(400, {'detail': 'Некорректное тело запроса'})
            elif isinstance(body, str):
                body = body.encode('utf-8')
            if path == '/telegram':
                if event['httpMethod'].upper() != 'POST':
                    return reply(405, {'detail': 'Используйте POST'})
                secret = os.getenv('TELEGRAM_WEBHOOK_SECRET', '')
                supplied = headers.get('x-telegram-bot-api-secret-token', '')
                if not secret or not hmac.compare_digest(secret, supplied):
                    return reply(403, {'detail': 'Недостаточно прав'})
                try:
                    update = json.loads(body)
                except (ValueError, TypeError, UnicodeError):
                    return reply(400, {'detail': 'Ожидается JSON'})
                if not isinstance(update, dict):
                    return reply(400, {'detail': 'Ожидается объект JSON'})
                return await self.webhook(update)
            parameters = event.get('multiValueQueryStringParameters')
            if parameters is None:
                parameters = event.get('queryStringParameters') or {}
            query = urlencode(parameters, doseq=True)
            url = path + ('?' + query if query else '')
            headers.pop('content-length', None)
            response = await self.api_request(event['httpMethod'], url, headers=headers, content=body)
            response_headers = {key: value for key, value in response.headers.items()
                                if key.lower() not in ('content-length', 'transfer-encoding', 'connection')}
            try:
                content, encoded = response.content.decode('utf-8'), False
            except UnicodeDecodeError:
                content, encoded = base64.b64encode(response.content).decode('ascii'), True
            return {'statusCode': response.status_code, 'headers': response_headers,
                    'body': content, 'isBase64Encoded': encoded}
        messages = event.get('messages')
        if (isinstance(messages, list) and messages and all(
                message.get('event_metadata', {}).get('event_type') ==
                'yandex.cloud.events.serverless.triggers.TimerMessage' for message in messages)):
            return await self.tick()
        return reply(400, {'detail': 'Неизвестный формат события'})


def get_runtime():
    global _runtime
    if _runtime is None:
        if os.getenv('STORAGE_BACKEND') != 'ydb':
            raise ValueError('Для Cloud Functions требуется STORAGE_BACKEND=ydb')
        for name in ('DEMO_ACCESS_KEY', 'BOT_API_KEY', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_WEBHOOK_SECRET'):
            if not os.getenv(name):
                raise ValueError(f'Не задана переменная {name}')
        os.environ['SCHEDULER_ENABLED'] = 'false'
        os.environ['CLOUD_FUNCTIONS_MODE'] = 'true'
        from api.main import create_app
        for attempt in range(5):
            try:
                app = create_app()
                _runtime = FunctionsRuntime(app, app.state.database)
                break
            except StorageBusy:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (2 ** attempt))
    return _runtime


def handler(event, context):
    logging.getLogger('httpx').setLevel(logging.WARNING)
    try:
        return asyncio.run(get_runtime().handle(event))
    except StorageBusy:
        return reply(503, {'detail': 'Хранилище занято. Повторите запрос через несколько секунд'})
    except Exception as error:
        LOG.error('Ошибка Cloud Functions: %s', type(error).__name__)
        return reply(500, {'detail': 'Ошибка обработки запроса. Проверьте настройки и логи функции'})
