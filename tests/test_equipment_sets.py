import asyncio
import base64
import hashlib
import json
import sqlite3
import zlib
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from api.main import BookingCreate, create_app
from api.storage import RecordDatabase
from bot.main import Bot, MOSCOW
from tests.test_api import request, window
from tests.test_serverless import MemoryBackend, cloud


@pytest.fixture(params=['sqlite', 'records'])
def client(request, tmp_path):
    database = RecordDatabase(MemoryBackend()) if request.param == 'records' else None
    app = create_app(str(tmp_path/'sets.db'), database=database)
    with TestClient(app) as client:
        yield client


def reserve(client, ids, actor='student-1', **kwargs):
    return request(client, 'POST', '/bookings', actor=actor,
                   json={'equipment_ids':ids, 'purpose':'Съёмка интервью', **window(), **kwargs})


def available_for_booking(client, equipment_id, booking):
    items = request(client, 'GET', '/equipment', params={
        key:booking[key] for key in ('start_at','end_at')}).json()
    return next(item for item in items if item['id'] == equipment_id)['available_for_period']


def test_set_is_one_booking_and_blocks_every_item(client):
    response = reserve(client, [1,2,3])
    assert response.status_code == 201, response.text
    booking = response.json()
    assert booking['equipment_ids'] == [1,2,3]
    assert len(request(client, 'GET', '/bookings').json()) == 1
    for equipment_id in [1,2,3]:
        assert not available_for_booking(client, equipment_id, booking)
        assert reserve(client, [equipment_id,4], actor='student-2').status_code == 409
    assert reserve(client, [4,5]).status_code == 201
    assert reserve(client, [6,7]).status_code == 201
    assert reserve(client, [8]).status_code == 403
    rows = request(client, 'GET', '/admin/analytics', actor='admin-1').json()['bookings']
    assert len(rows) == 7 and len({row['booking_id'] for row in rows}) == 3
    assert sum(row['booking_weight'] for row in rows) == pytest.approx(3)


def test_conflicting_or_invalid_set_is_not_partially_reserved(client):
    assert reserve(client, [2], actor='student-2').status_code == 201
    result = reserve(client, [1,2,3])
    assert result.status_code == 409
    assert request(client, 'GET', '/bookings').json() == []
    assert request(client, 'GET', '/equipment/1').json()['available_now']
    assert reserve(client, [1,999999]).status_code == 404
    assert request(client, 'GET', '/equipment/1').json()['available_now']
    for invalid in ([], [1,1], [0,1], [-1], [1]*71):
        assert reserve(client, invalid).status_code == 422


def test_revise_set_release_old_items_and_reject_bad_revision(client):
    booking = reserve(client, [1,2]).json()
    path = f"/bookings/{booking['id']}"
    body = {'equipment_ids':[2,3], 'purpose':'Запись учебного интервью', **window()}
    assert request(client, 'PATCH', path, json=body).status_code == 200
    assert request(client, 'GET', '/equipment/1').json()['available_now']
    assert not available_for_booking(client, 3, body)
    assert reserve(client, [4], actor='student-2').status_code == 201
    assert request(client, 'PATCH', path, json={**body, 'equipment_ids':[3,4]}).status_code == 409
    assert request(client, 'GET', path).json()['equipment_ids'] == [2,3]
    assert 'Состав:' in request(client,'GET',path+'/history').json()[-1]['note']
    assert request(client, 'POST', path+'/cancel').status_code == 200
    assert request(client, 'GET', '/equipment/2').json()['available_now']
    assert request(client, 'GET', '/equipment/3').json()['available_now']


def test_complete_set_lifecycle_and_damage_only_selected_item(client):
    booking = reserve(client, [1,2,3]).json()
    path = f"/bookings/{booking['id']}"
    assert request(client, 'POST', path+'/decision', actor='admin-1', json={'decision':'approve'}).status_code == 200
    assert request(client, 'POST', path+'/issue', actor='admin-1').json()['status'] == 'issued'
    assert request(client, 'POST', path+'/return', actor='admin-1',
                   json={'condition':'damaged','damaged_equipment_ids':[4]}).status_code == 422
    assert request(client, 'GET', path).json()['status'] == 'issued'
    result = request(client, 'POST', path+'/return', actor='admin-1',
                     json={'condition':'damaged','damaged_equipment_ids':[2]})
    assert result.status_code == 200 and result.json()['damaged_equipment_ids'] == [2]
    assert request(client, 'GET', '/equipment/1').json()['available_now']
    assert request(client, 'GET', '/equipment/2').json()['condition'] == 'maintenance'
    assert request(client, 'GET', '/equipment/3').json()['available_now']
    assert len(request(client, 'GET', path+'/history').json()) == 4
    assert reserve(client, [1,3]).status_code == 201


def test_approval_checks_second_item_and_request_privacy(client):
    booking = reserve(client, [1,2]).json()
    database = client.app.state.database
    with database(write=True) as cx:
        cx.execute("UPDATE equipment SET condition='maintenance' WHERE id=2")
    path = f"/bookings/{booking['id']}"
    assert request(client, 'POST', path+'/decision', actor='admin-1', json={'decision':'approve'}).status_code == 409
    assert request(client, 'GET', path).json()['status'] == 'pending'
    assert request(client, 'GET', path, actor='student-2').status_code == 404


def test_expired_second_item_of_set_blocks_new_borrower(client):
    booking = reserve(client, [1,2]).json()
    path = f"/bookings/{booking['id']}"
    request(client, 'POST', path+'/decision', actor='admin-1', json={'decision':'approve'})
    request(client, 'POST', path+'/issue', actor='admin-1')
    with client.app.state.database(write=True) as cx:
        current = datetime.now(timezone.utc)
        cx.execute('UPDATE bookings SET start_at=?,end_at=? WHERE id=?',
                   ((current-timedelta(hours=2)).isoformat(), (current-timedelta(hours=1)).isoformat(), booking['id']))
    assert reserve(client, [2,3], actor='student-2').status_code == 409
    assert request(client,'POST','/admin/jobs/overdue-check',actor='admin-1').json()['newly_overdue'] == 1
    request(client,'POST',path+'/return',actor='admin-1',json={'condition':'good'})
    assert reserve(client, [2,3], actor='student-2').status_code == 201


def test_old_idempotency_key_and_single_request_remain_valid(client):
    payload = {'equipment_id':1, 'purpose':'Съёмка интервью', **window()}
    model = BookingCreate(**payload)
    legacy_digest = hashlib.sha256(model.model_dump_json(exclude={'equipment_ids'}).encode()).hexdigest()
    created = request(client,'POST','/bookings',json=payload).json()
    with client.app.state.database(write=True) as cx:
        cx.execute('INSERT INTO booking_keys VALUES (?,?,?,?)', ('student-1','old-key',legacy_digest,created['id']))
    result = client.post('/bookings', json=payload, headers={'X-Actor-Id':'student-1','Idempotency-Key':'old-key'})
    assert result.status_code == 201 and result.json()['id'] == created['id']
    assert result.json()['equipment_ids'] == [1]
    headers = {'X-Actor-Id':'student-2','Idempotency-Key':'set-key'}
    body = {'equipment_ids':[2,3],'purpose':'Съёмка интервью',**window()}
    first = client.post('/bookings',json=body,headers=headers)
    second = client.post('/bookings',json={**body,'equipment_ids':[3,2]},headers=headers)
    assert first.status_code == second.status_code == 201
    assert first.json()['id'] == second.json()['id']


def test_old_sqlite_snapshot_is_migrated_without_reset(tmp_path):
    path = str(tmp_path/'legacy.db')
    app = create_app(path)
    with TestClient(app) as client:
        booking = reserve(client,[1]).json()
        with sqlite3.connect(path) as cx:
            cx.execute('DROP TABLE booking_equipment')
        # Та же ситуация, что после восстановления старого снимка уже запущенной функцией.
        assert request(client,'GET',f"/bookings/{booking['id']}").json()['equipment_ids'] == [1]
        assert not available_for_booking(client,1,booking)
        assert reserve(client,[2,3]).status_code == 201
    with TestClient(create_app(path)) as client:
        assert len(request(client,'GET','/bookings').json()) == 2


def test_telegram_comma_codes_booking_and_invalid_codes(tmp_path, monkeypatch):
    monkeypatch.setenv('API_BASE_URL','http://test')
    app = create_app(str(tmp_path/'bot-sets.db'))
    sent = []
    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, req):
            if req.url.host == 'api.telegram.org':
                sent.append(json.loads(req.content))
                return httpx.Response(200,json={'ok':True,'result':{'message_id':len(sent)}})
            return await httpx.ASGITransport(app=app).handle_async_request(req)
    async def scenario():
        async with httpx.AsyncClient(transport=Transport()) as http:
            bot = Bot(http)
            def update(number,text):
                return {'update_id':number,'message':{'chat':{'id':123,'type':'private'},
                        'from':{'id':123,'first_name':'Студент'},'text':text}}
            await bot.handle(update(1,'/book CM8, NO_SUCH_CODE'))
            assert bot.dialogs[123]['step'] == 'equipment'
            await bot.handle(update(2,'CM8, cm8'))
            assert any('дважды' in body['text'] for body in sent)
            await bot.handle(update(3,'cm8, LN6'))
            ids = bot.dialogs[123]['equipment_ids']
            assert len(ids) == 2
            start = datetime.now(MOSCOW)+timedelta(minutes=5)
            await bot.handle(update(4,start.strftime('%d.%m.%Y %H:%M')))
            await bot.handle(update(5,(start+timedelta(hours=2)).strftime('%d.%m.%Y %H:%M')))
            await bot.handle(update(6,'Съёмка учебного интервью'))
            bookings = await bot.api('GET','/bookings','tg-123')
            assert len(bookings) == 1 and bookings[0]['equipment_ids'] == ids
            await bot.handle(update(7,'/my'))
            assert 'CM8' in sent[-1]['text'] and 'LN6' in sent[-1]['text']
            notification = await bot.api('POST','/telegram/notifications/claim')
            assert 'CM8' in notification['text'] and 'LN6' in notification['text']
    asyncio.run(scenario())


def test_snapshot_cloud_update_preserves_existing_bookings_dialog_and_queue(tmp_path, monkeypatch):
    from cloud.snapshot_runtime import SnapshotRuntime
    from tests.test_serverless import http_event
    path = str(tmp_path/'old-production.db')
    with TestClient(create_app(path)) as client:
        existing = reserve(client,[1]).json()
    with sqlite3.connect(path) as cx:
        cx.execute('DROP TABLE booking_equipment')
    old_state = {
        'queue':[{'id':'saved-reply','method':'sendMessage','body':{'chat_id':123,'text':'Сохранённый ответ'},
                  'attempts':1,'due':9999999999}],
        'dialogs':{'123':{'equipment_id':4,'step':'start_at'}}, 'seen':[111],
        'db':base64.b64encode(zlib.compress(__import__('pathlib').Path(path).read_bytes())).decode(),
    }
    holder = [json.dumps(old_state)]
    def transaction(change):
        holder[0],result = change(holder[0])
        return result
    monkeypatch.setenv('DEMO_ACCESS_KEY','panel-key')
    monkeypatch.setenv('TELEGRAM_WEBHOOK_SECRET','webhook-key')
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN','123:token')
    transport = httpx.MockTransport(lambda req:httpx.Response(200,json={'ok':True,'result':{}}))
    runtime = SnapshotRuntime(tmp_path/'new-function.db',change=transaction,telegram_transport=transport)
    result = runtime.handle(http_event('/bookings',actor='admin-1'))
    assert result['statusCode'] == 200
    bookings = json.loads(base64.b64decode(result['body']))
    assert bookings[0]['id'] == existing['id'] and bookings[0]['equipment_ids'] == [1]
    saved = json.loads(holder[0])
    assert saved['dialogs'] == old_state['dialogs'] and saved['queue'] == old_state['queue']
    assert saved['seen'] == [111]
    result = runtime.handle(http_event('/bookings','POST',{'equipment_ids':[2,3],'purpose':'Съёмка интервью',**window()}))
    assert result['statusCode'] == 201
    assert json.loads(base64.b64decode(result['body']))['equipment_ids'] == [2,3]
    from tests.test_serverless import webhook_event,message
    start = datetime.now(MOSCOW)+timedelta(minutes=5)
    for number,text in enumerate((start.strftime('%d.%m.%Y %H:%M'),
                                 (start+timedelta(hours=2)).strftime('%d.%m.%Y %H:%M'),'Запись подкаста'),200):
        assert runtime.handle(webhook_event(message(number,text)))['statusCode'] == 200
    result = runtime.handle(http_event('/bookings',actor='admin-1'))
    saved = json.loads(base64.b64decode(result['body']))
    assert len(saved) == 3 and saved[0]['equipment_ids'] == [4]


def test_snapshot_cloud_bot_bundle_survives_cold_starts(tmp_path, monkeypatch):
    from cloud.snapshot_runtime import SnapshotRuntime
    from tests.test_serverless import http_event, webhook_event, message
    monkeypatch.setenv('DEMO_ACCESS_KEY','panel-key')
    monkeypatch.setenv('TELEGRAM_WEBHOOK_SECRET','webhook-key')
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN','123:token')
    holder = [None]
    sent = []
    def transaction(change):
        holder[0],result = change(holder[0])
        return result
    def telegram(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200,json={'ok':True,'result':{'message_id':len(sent)}})
    def cold(number):
        return SnapshotRuntime(tmp_path/f'instance-{number}.db',change=transaction,
                               telegram_transport=httpx.MockTransport(telegram))
    start = datetime.now(MOSCOW)+timedelta(minutes=5)
    texts = ['/book CM8, LN6',start.strftime('%d.%m.%Y %H:%M'),
             (start+timedelta(hours=2)).strftime('%d.%m.%Y %H:%M'),'Съёмка интервью']
    for number,text in enumerate(texts,1):
        assert cold(number).handle(webhook_event(message(number,text)))['statusCode'] == 200
    assert any('создана' in body['text'] for body in sent)
    count = len(sent)
    assert cold(5).handle(webhook_event(message(4,texts[-1])))['statusCode'] == 200
    assert len(sent) == count
    result = cold(6).handle(http_event('/bookings',actor='admin-1'))
    bookings = json.loads(base64.b64decode(result['body']))
    assert len(bookings) == 1 and len(bookings[0]['equipment_ids']) == 2
    assert not json.loads(holder[0])['dialogs']


def test_snapshot_build_keeps_entry_point_and_new_api_files(tmp_path):
    from zipfile import ZipFile
    from scripts.build_cloud import build
    path = build(tmp_path/'update.zip',snapshot=True)
    with ZipFile(path) as archive:
        assert archive.read('cloud/function.py').decode() == 'from cloud.snapshot_runtime import handler\n'
        assert {'cloud/snapshot_runtime.py','cloud/store.py','api/storage.py','api/booking_items.py'} <= set(archive.namelist())
        assert b'equipment_ids' in archive.read('api/main.py')
        assert b'/book [\xd0\xba\xd0\xbe\xd0\xb4\xd1\x8b' in archive.read('bot/main.py')


def test_cloud_two_competing_sets_cannot_reserve_shared_second_item(cloud):
    from tests.test_serverless import api
    _,_,_,factory = cloud
    runtimes = [factory(),factory()]
    period = window()
    def book(index):
        ids = [1,2] if index == 0 else [2,3]
        return api(runtimes[index],'/bookings','POST',{'equipment_ids':ids,'purpose':'Съёмка интервью',**period},
                   actor=f'student-{index+1}')[0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(book,[0,1])) == [201,409]
    rows = api(runtimes[0],'/bookings',actor='admin-1')[1]
    assert len(rows) == 1 and len(rows[0]['equipment_ids']) == 2
