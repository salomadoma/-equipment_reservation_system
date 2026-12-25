import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
from fastapi.testclient import TestClient

from api.main import create_app
from bot.main import Bot
from tests.test_api import window

BOT_HEADERS = {'X-Bot-Key': 'isolated-bot-key'}


def test_admin_login_permissions_expiry_and_revocation(tmp_path, monkeypatch):
    path = str(tmp_path / 'admin-sessions.db')
    with TestClient(create_app(path)) as client:
        client.post('/telegram/users', headers=BOT_HEADERS,
                    json={'chat_id': 9000, 'display_name': 'Администратор'})
        assert client.post('/telegram/admin/login', headers=BOT_HEADERS,
                           json={'chat_id': 9000}).status_code == 403
        monkeypatch.setenv('TELEGRAM_ADMIN_IDS', '9000,9001')
        assert client.post('/telegram/admin/login', json={'chat_id': 9000}).status_code == 403
        assert client.post('/telegram/admin/login', headers=BOT_HEADERS,
                           json={'chat_id': 9000}).status_code == 200
        headers = {**BOT_HEADERS, 'X-Actor-Id': 'tg-9000'}
        assert client.get('/directory', headers=headers).status_code == 200

    with TestClient(create_app(path)) as client:
        assert client.get('/directory', headers=headers).status_code == 200
        with sqlite3.connect(path) as cx:
            cx.execute("UPDATE users SET admin_until=? WHERE id='tg-9000'",
                       ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),))
        assert client.get('/directory', headers=headers).status_code == 401
        client.post('/telegram/admin/login', headers=BOT_HEADERS, json={'chat_id': 9000})
        monkeypatch.setenv('TELEGRAM_ADMIN_IDS', '9001')
        assert client.get('/directory', headers=headers).status_code == 401
        assert client.post('/telegram/admin/logout', headers=BOT_HEADERS,
                           json={'chat_id': 9000}).status_code == 200
        assert client.get('/profile', headers=headers).json()['role'] == 'student'
        assert client.get('/directory', headers=headers).status_code == 403


def test_admin_commands_and_buttons_use_shared_decisions(tmp_path, monkeypatch):
    monkeypatch.setenv('API_BASE_URL', 'http://test')
    monkeypatch.setenv('TELEGRAM_ADMIN_IDS', '9000,9001')
    app = create_app(str(tmp_path / 'admin-bot.db'))
    calls = []

    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, req):
            if req.url.host == 'api.telegram.org':
                calls.append((req.url.path.rsplit('/', 1)[-1], json.loads(req.content)))
                return httpx.Response(200, json={'ok': True, 'result': {'message_id': len(calls)}})
            return await httpx.ASGITransport(app=app).handle_async_request(req)

    def message(chat_id, text):
        return {'update_id': 1, 'message': {'chat': {'id': chat_id, 'type': 'private'},
                'from': {'id': chat_id, 'first_name': 'Участник'}, 'text': text}}

    def callback(chat_id, sender_id, action, booking_id):
        return {'update_id': 2, 'callback_query': {'id': 'button-1', 'from': {'id': sender_id},
                'message': {'chat': {'id': chat_id, 'type': 'private'}},
                'data': f'review:{action}:{booking_id}'}}

    async def scenario():
        async with httpx.AsyncClient(transport=Transport()) as client:
            bot = Bot(client)
            await bot.handle(message(123, '/start'))
            payload = {'equipment_id': 1, 'purpose': 'Съёмка интервью', **window()}
            first = await bot.api('POST', '/bookings', 'tg-123', payload)
            second = await bot.api('POST', '/bookings', 'tg-123', {**payload, 'equipment_id': 2})
            await bot.handle(message(9000, f"/approve {first['id']}"))
            assert (await bot.api('GET', f"/bookings/{first['id']}", 'tg-123'))['status'] == 'pending'
            await bot.handle(message(123, '/admin'))
            assert (await bot.api('GET', '/profile', 'tg-123'))['role'] == 'student'

            await bot.handle(message(9000, '/admin'))
            await bot.handle(message(9000, '/requests'))
            cards = [body for method, body in calls if method == 'sendMessage' and 'reply_markup' in body]
            assert len(cards) == 2
            assert {button['text'] for button in cards[0]['reply_markup']['inline_keyboard'][0]} == {'Одобрить', 'Отклонить'}
            await bot.handle(callback(9000, 123, 'approve', first['id']))
            await bot.handle(callback(123, 123, 'approve', first['id']))
            assert (await bot.api('GET', f"/bookings/{first['id']}", 'tg-123'))['status'] == 'pending'

            await bot.handle(callback(9000, 9000, 'approve', first['id']))
            assert (await bot.api('GET', f"/bookings/{first['id']}", 'tg-123'))['status'] == 'approved'
            await bot.handle(callback(9000, 9000, 'approve', first['id']))
            history = await bot.api('GET', f"/bookings/{first['id']}/history", 'tg-123')
            assert sum(event['action'] == 'approve' for event in history) == 1

            await bot.handle(callback(9000, 9000, 'reject', second['id']))
            await bot.handle(message(9000, '   '))
            assert (await bot.api('GET', f"/bookings/{second['id']}", 'tg-123'))['status'] == 'pending'
            await bot.handle(message(9000, 'Не указано место съёмки'))
            declined = await bot.api('GET', f"/bookings/{second['id']}", 'tg-123')
            assert declined['status'] == 'rejected'
            assert declined['review_comment'] == 'Не указано место съёмки'

            third = await bot.api('POST', '/bookings', 'tg-123', {**payload, 'equipment_id': 3})
            await bot.handle(message(9000, '/logout'))
            await bot.handle(callback(9000, 9000, 'approve', third['id']))
            assert (await bot.api('GET', f"/bookings/{third['id']}", 'tg-123'))['status'] == 'pending'
            await bot.handle(message(9001, '/admin'))
            await bot.handle(message(9001, f"/reject {third['id']} Измените период"))
            assert (await bot.api('GET', f"/bookings/{third['id']}", 'tg-123'))['status'] == 'rejected'
            notification = await bot.api('POST', '/telegram/notifications/claim')
            assert notification['telegram_chat_id'] == 123
            await bot.handle(message(9001, '/approve 99999999999999999999999999999999999999'))
            assert (await client.get('http://test/health')).status_code == 200
    asyncio.run(scenario())
