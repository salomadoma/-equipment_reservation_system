"""Совместимый запуск поверх опубликованного хранилища state-v1."""
import asyncio
import base64
import hmac
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
import uuid
import zlib
from contextlib import closing
from pathlib import Path

import httpx

from bot.main import Bot

_runtime = None


def reply(status=200, body='ok'):
    return dict(statusCode=status,body=body,headers={'Content-Type':'text/plain; charset=utf-8'},isBase64Encoded=False)


class WebhookBot(Bot):
    async def telegram(self, method, **body):
        if method not in ('sendMessage','answerCallbackQuery'):
            raise RuntimeError('Недопустимый метод в транзакции')
        self.queue.append(dict(method=method,body=body,id=uuid.uuid4().hex,attempts=0,due=0))
        return True


class SnapshotRuntime:
    def __init__(self, path, *, change=None, telegram_transport=None):
        from api.main import create_app
        self.db = Path(path)
        self.app = create_app(str(self.db))
        self.empty = self.db.read_bytes()
        self.lock = threading.Lock()
        self.change = change
        self.telegram_transport = telegram_transport

    def update(self, fn):
        if self.change:
            return self.change(fn)
        from cloud.store import transaction
        return transaction(os.environ['YDB_ENDPOINT'],os.environ['YDB_DATABASE'],fn)

    async def process(self, state, event, path, headers, body):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                     base_url='https://app.local',follow_redirects=False) as client:
            bot = WebhookBot(client)
            bot.api_base = 'https://app.local'
            bot.queue = state['queue']
            if path is None:
                response = await client.post('/admin/jobs/overdue-check', headers={
                    'X-Actor-Id':'admin-1','X-Bot-Key':bot.bot_key,'X-Background-Job':'1'})
                response.raise_for_status()
                for _ in range(5):
                    item = await bot.api('POST','/telegram/notifications/claim')
                    if not item:
                        break
                    await bot.send(item['telegram_chat_id'],item['text'])
                    bot.queue[-1]['notification_id'] = item['id']
                    with closing(sqlite3.connect(self.db)) as cx:
                        cx.execute("UPDATE notifications SET status='queued' WHERE id=?",(item['id'],))
                        cx.commit()
            elif path == '/telegram':
                update = json.loads(body)
                uid = update['update_id']
                if uid not in state['seen']:
                    bot.dialogs = {int(key):value for key,value in state['dialogs'].items()}
                    await bot.handle(update)
                    state['dialogs'] = bot.dialogs
                    state['seen'] = (state['seen']+[uid])[-512:]
            else:
                allowed = ('x-access-key','x-actor-id','idempotency-key','content-type','accept')
                response = await client.request(event['httpMethod'],'https://app.local'+path,
                    headers={key:value for key,value in headers.items() if key in allowed},
                    params=event.get('multiValueQueryStringParameters') or event.get('queryStringParameters') or {},
                    content=body)
                keep = ('content-type','content-disposition','cache-control')
                return dict(statusCode=response.status_code,
                    headers={key:value for key,value in response.headers.items() if key in keep},
                    body=base64.b64encode(response.content).decode(),isBase64Encoded=True), []
            batch = []
            for item in bot.queue:
                if item['due'] <= time.time() and len(batch) < 6:
                    item['due'] = int(time.time())+90
                    item['attempts'] += 1
                    batch.append(item)
            return reply(),batch

    def apply(self, old, event, path, headers, body):
        state = json.loads(old) if old else dict(queue=[],dialogs={},seen=[])
        self.db.write_bytes(zlib.decompress(base64.b64decode(state['db'])) if old else self.empty)
        # Старый снимок восстанавливается после создания приложения, миграция нужна и здесь.
        from api.booking_items import ensure_booking_items
        with closing(sqlite3.connect(self.db)) as cx:
            ensure_booking_items(cx)
            cx.commit()
        result = asyncio.run(self.process(state,event,path,headers,body))
        state['db'] = base64.b64encode(zlib.compress(self.db.read_bytes())).decode()
        return json.dumps(state,separators=(',',':')),result

    def deliver(self, batch):
        done = {}
        with httpx.Client(timeout=4,transport=self.telegram_transport) as client:
            for item in batch:
                try:
                    response = client.post('https://api.telegram.org/bot'+os.environ['TELEGRAM_BOT_TOKEN']+'/'+item['method'],json=item['body'])
                    if response.is_success and response.json().get('ok'):
                        done[item['id']] = 'delivered'
                    elif response.status_code in (400,403):
                        done[item['id']] = 'failed'
                except (httpx.HTTPError,ValueError):
                    pass
                if item['attempts'] >= 5:
                    done.setdefault(item['id'],'failed')
        return done

    def acknowledge(self, old, done):
        state = json.loads(old)
        statuses = [(done[item['id']],item['notification_id']) for item in state['queue']
                    if item['id'] in done and 'notification_id' in item]
        if statuses:
            self.db.write_bytes(zlib.decompress(base64.b64decode(state['db'])))
            with closing(sqlite3.connect(self.db)) as cx:
                cx.executemany('UPDATE notifications SET status=? WHERE id=?',statuses)
                cx.commit()
            state['db'] = base64.b64encode(zlib.compress(self.db.read_bytes())).decode()
        state['queue'] = [item for item in state['queue'] if item['id'] not in done]
        return json.dumps(state,separators=(',',':')),None

    def handle(self, event):
        path = event.get('path')
        headers = {key.lower():value for key,value in (event.get('headers') or {}).items()}
        if path is None:
            if event.get('httpMethod') or not event.get('messages') or not all(
                    message.get('event_metadata',{}).get('event_type') ==
                    'yandex.cloud.events.serverless.triggers.TimerMessage' for message in event['messages']):
                return reply(400,'Unknown event')
        elif path == '/telegram':
            secret = os.getenv('TELEGRAM_WEBHOOK_SECRET','')
            if event.get('httpMethod') != 'POST' or not secret or not hmac.compare_digest(
                    headers.get('x-telegram-bot-api-secret-token','').encode(),secret.encode()):
                return reply(403,'Forbidden')
        elif not path.startswith('/') or path.startswith('/telegram/'):
            return reply(404,'Not found')
        body = event.get('body') or ''
        if event.get('isBase64Encoded'):
            body = base64.b64decode(body)
        elif isinstance(body,str):
            body = body.encode()
        else:
            body = json.dumps(body).encode()
        if path == '/telegram':
            try:
                update = json.loads(body)
                if not isinstance(update,dict) or not isinstance(update.get('update_id'),int):
                    return reply(400,'Invalid update')
            except (ValueError,TypeError):
                return reply(400,'Invalid JSON')
        with self.lock:
            response,batch = self.update(lambda old:self.apply(old,event,path,headers,body))
            if batch:
                done = self.deliver(batch)
                if done:
                    self.update(lambda old:self.acknowledge(old,done))
            return response


def get_runtime():
    global _runtime
    if _runtime is None:
        os.environ['CLOUD_FUNCTIONS_MODE'] = 'true'
        os.environ['SCHEDULER_ENABLED'] = 'false'
        directory = tempfile.TemporaryDirectory()
        _runtime = SnapshotRuntime(Path(directory.name)/'equipment.db')
        _runtime.directory = directory
    return _runtime


def handler(event, context):
    logging.getLogger('httpx').setLevel(logging.WARNING)
    for name in ('DEMO_ACCESS_KEY','BOT_API_KEY','TELEGRAM_WEBHOOK_SECRET','TELEGRAM_BOT_TOKEN','YDB_ENDPOINT','YDB_DATABASE'):
        if not os.getenv(name):
            return reply(503,'Configuration incomplete')
    try:
        return get_runtime().handle(event)
    except Exception as error:
        logging.error('Ошибка обработчика: %s',type(error).__name__)
        return reply(500,'Request failed')
