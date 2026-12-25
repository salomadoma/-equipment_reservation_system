import asyncio
import csv
import io
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx
from fastapi.testclient import TestClient

from api.main import create_app
from bot.main import Bot
from tests.test_api import request, window


def test_profile_changes_recommendations_and_favorites_survive_restart(tmp_path):
    path = str(tmp_path / 'profiles.db')
    with TestClient(create_app(path)) as client:
        sound = next(item for item in request(client, 'GET', '/equipment').json() if item['category'] == 'Звук')
        assert request(client, 'PATCH', '/profile', json={
            'user_type': 'staff', 'preferred_category': 'Звук', 'subscribed': False}).status_code == 200
        assert request(client, 'GET', '/recommendations').json()[0]['category'] == 'Звук'
        request(client, 'PUT', f"/favorites/{sound['id']}")
    with TestClient(create_app(path)) as client:
        assert request(client, 'GET', '/profile').json()['user_type'] == 'staff'
        assert request(client, 'GET', '/favorites').json()[0]['id'] == sound['id']
        assert request(client, 'GET', '/favorites', actor='student-2').json() == []


def test_concurrent_requests_and_idempotency(tmp_path, monkeypatch):
    with TestClient(create_app(str(tmp_path / 'concurrent.db'))) as client:
        payload = {'equipment_id': 1, 'purpose': 'Съёмка интервью', **window()}
        def reserve(actor):
            return request(client, 'POST', '/bookings', actor=actor, json=payload).status_code
        with ThreadPoolExecutor(max_workers=2) as executor:
            assert sorted(executor.map(reserve, ['student-1','student-2'])) == [201,409]
        payload['equipment_id'] = 2
        headers = {'X-Actor-Id': 'staff-1', 'Idempotency-Key': 'retry-1'}
        first = client.post('/bookings', headers=headers, json=payload)
        retry = client.post('/bookings', headers=headers, json=payload)
        assert first.status_code == retry.status_code == 201
        assert first.json()['id'] == retry.json()['id']
        payload['purpose'] = 'Совершенно другая цель'
        assert client.post('/bookings', headers=headers, json=payload).status_code == 409
        payload['purpose'] = 'Съёмка интервью'
        later = datetime.fromisoformat(payload['start_at']) + timedelta(minutes=10)
        monkeypatch.setattr('api.main.now', lambda: later)
        assert client.post('/bookings', headers=headers, json=payload).json()['id'] == first.json()['id']
        assert request(client,'POST','/bookings',actor='student-2',json=payload).status_code == 422


def test_analytics_and_invalid_input(tmp_path):
    with TestClient(create_app(str(tmp_path / 'analytics.db'))) as client:
        payload = {'equipment_id': 1, 'purpose': 'Учебная съёмка', **window()}
        booking = request(client, 'POST', '/bookings', json=payload).json()
        request(client, 'POST', f"/bookings/{booking['id']}/decision", actor='admin-1', json={'decision': 'approve'})
        rows = list(csv.DictReader(io.StringIO(request(client, 'GET', '/admin/analytics/bookings.csv', actor='admin-1').text.lstrip('\ufeff'))))
        assert len(rows) == 1 and rows[0]['status'] == 'approved'
        assert rows[0]['created_date'] and float(rows[0]['decision_minutes']) >= 0
        assert 'student_id' not in rows[0]
        assert request(client, 'GET', '/admin/analytics').status_code == 403
        assert request(client, 'GET', '/equipment?start_at=wrong&end_at=wrong').status_code == 422
        assert request(client, 'POST', '/bookings', json={**payload, 'purpose': '     '}).status_code == 422
        assert client.get('/health').json()['status'] == 'ok'


def test_expired_physical_loan_blocks_future_booking(tmp_path):
    path = str(tmp_path / 'loan.db')
    with TestClient(create_app(path)) as client:
        booking = request(client, 'POST', '/bookings', json={'equipment_id':1, 'purpose':'Съёмка фильма', **window()}).json()
        request(client, 'POST', f"/bookings/{booking['id']}/decision", actor='admin-1', json={'decision':'approve'})
        request(client, 'POST', f"/bookings/{booking['id']}/issue", actor='admin-1')
        now = datetime.now(timezone.utc)
        with sqlite3.connect(path) as cx:
            cx.execute('UPDATE bookings SET start_at=?,end_at=? WHERE id=?',
                       ((now-timedelta(hours=2)).isoformat(),(now-timedelta(hours=1)).isoformat(),booking['id']))
        result = request(client, 'POST', '/bookings', actor='student-2', json={'equipment_id':1,'purpose':'Другая съёмка',**window(hours=5)})
        assert result.status_code == 409


def test_access_key_and_telegram_identity(tmp_path, monkeypatch):
    monkeypatch.setenv('DEMO_ACCESS_KEY', 'test-stand-password')
    with TestClient(create_app(str(tmp_path / 'access.db'))) as client:
        assert request(client, 'GET', '/profile').status_code == 401
        assert client.get('/profile',headers={'X-Actor-Id':'admin-1','X-Access-Key':'test-stand-password'}).status_code == 200
        assert client.post('/telegram/users',json={'chat_id':123,'display_name':'Тест'}).status_code == 403
        headers = {'X-Bot-Key':'isolated-bot-key'}
        assert client.post('/telegram/users',headers=headers,json={'chat_id':123,'display_name':'Тест'}).status_code == 200
        assert client.get('/profile',headers={'X-Actor-Id':'tg-123','X-Access-Key':'test-stand-password'}).status_code == 401


def test_bot_full_booking_flow_and_notification(tmp_path, monkeypatch):
    monkeypatch.setenv('BOT_API_KEY', 'isolated-bot-key')
    monkeypatch.setenv('API_BASE_URL', 'http://test')
    app = create_app(str(tmp_path / 'bot.db'))
    sent = []

    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, req):
            if req.url.host == 'api.telegram.org':
                import json
                sent.append(json.loads(req.content))
                return httpx.Response(200, json={'ok': True, 'result': {'message_id':len(sent)}})
            return await httpx.ASGITransport(app=app).handle_async_request(req)

    async def scenario():
        async with httpx.AsyncClient(transport=Transport()) as client:
            bot = Bot(client)
            def update(number, text):
                return {'update_id': number, 'message': {'chat': {'id':123,'type':'private'}, 'from':{'id':123,'first_name':'Тест'}, 'text':text}}
            await bot.handle(update(1,'/book CM3'))
            start = datetime.now(timezone.utc) + timedelta(minutes=5)
            from bot.main import MOSCOW
            await bot.handle(update(2,start.astimezone(MOSCOW).strftime('%d.%m.%Y %H:%M')))
            await bot.handle(update(3,(start+timedelta(hours=2)).astimezone(MOSCOW).strftime('%d.%m.%Y %H:%M')))
            await bot.handle(update(4,'Съёмка учебного интервью'))
            assert any('создана' in message.get('text','') for message in sent)
            bookings = await bot.api('GET','/bookings','tg-123')
            booking_id = bookings[0]['id']
            await bot.api('POST',f'/bookings/{booking_id}/decision','admin-1',{'decision':'approve'})
            notification = await bot.api('POST','/telegram/notifications/claim')
            assert notification['telegram_chat_id'] == 123
            second = await bot.api('POST','/telegram/notifications/claim')
            assert second['id'] != notification['id']
            await bot.api('POST',f"/telegram/notifications/{notification['id']}/ack",body={'delivered':True})
            await bot.handle(update(5,'/subscribe'))
            await bot.handle(update(6,'/unsubscribe'))
            assert not (await bot.api('GET','/profile','tg-123'))['subscribed']
            await bot.handle(update(7,'/available мусор'))
            await bot.handle(update(8,'/my'))
            assert any(f'#{booking_id}' in message.get('text','') for message in sent)
    asyncio.run(scenario())
