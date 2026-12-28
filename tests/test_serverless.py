import asyncio
import base64
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from api.main import create_app
from api.storage import RecordDatabase, StorageBusy, dump_records, restore_records
from cloud.records_runtime import FunctionsRuntime
from tests.test_api import window


class MemoryBackend:
    def __init__(self):
        self.records = {}
        self.version = 0
        self.lock = threading.Lock()
        self.conflict_next_write = False
        self.read_count = 0

    @contextmanager
    def begin(self):
        backend = self
        with self.lock:
            before, version = dict(self.records), self.version
            self.read_count += 1
        class Transaction:
            def read(self):
                return before

            def commit(self, changed, removed):
                if not changed and not removed:
                    return
                with backend.lock:
                    if backend.conflict_next_write:
                        backend.conflict_next_write = False
                        raise StorageBusy('Повтор транзакции')
                    if backend.version != version:
                        raise StorageBusy('Параллельное изменение')
                    backend.records.update(changed)
                    for key in removed:
                        del backend.records[key]
                    backend.version += 1
        yield Transaction()


def http_event(path, method='GET', body=None, *, actor='student-1', key='panel-key', headers=None):
    return {'httpMethod': method, 'path': path, 'headers': {
        'Content-Type': 'application/json', 'X-Actor-Id': actor, 'X-Access-Key': key, **(headers or {})},
        'body': json.dumps(body, ensure_ascii=False) if body is not None else '', 'isBase64Encoded': False}


def message(number, text, chat=123):
    return {'update_id': number, 'message': {'chat': {'id': chat, 'type': 'private'},
            'from': {'id': chat, 'first_name': 'Участник'}, 'text': text}}


def webhook_event(update, secret='webhook-key'):
    return http_event('/telegram', 'POST', update,
                      headers={'X-Telegram-Bot-Api-Secret-Token': secret})


def timer_event():
    return {'messages': [{'event_metadata': {
        'event_type': 'yandex.cloud.events.serverless.triggers.TimerMessage'}}]}


@pytest.fixture
def cloud(monkeypatch):
    monkeypatch.setenv('DEMO_ACCESS_KEY', 'panel-key')
    monkeypatch.setenv('TELEGRAM_WEBHOOK_SECRET', 'webhook-key')
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', '123:test-token')
    monkeypatch.setenv('TELEGRAM_ADMIN_IDS', '9000,9001')
    backend = MemoryBackend()
    calls = []
    failures = []

    def telegram(request):
        if failures:
            raise httpx.ConnectTimeout('Тест сетевой ошибки', request=request)
        calls.append((request.url.path.rsplit('/', 1)[-1], json.loads(request.content)))
        return httpx.Response(200, json={'ok': True, 'result': {'message_id': len(calls)}})

    def runtime():
        database = RecordDatabase(backend)
        app = create_app(database=database)
        return FunctionsRuntime(app, database, lambda: httpx.MockTransport(telegram))

    return backend, calls, failures, runtime


def invoke(runtime, event):
    return asyncio.run(runtime.handle(event))


def api(runtime, path, method='GET', body=None, **kwargs):
    result = invoke(runtime, http_event(path, method, body, **kwargs))
    return result['statusCode'], json.loads(result['body'])


def test_record_roundtrip_preserves_schema_ids_and_atomic_rollback(cloud):
    backend, _, _, factory = cloud
    runtime = factory()
    payload = {'equipment_id': 1, 'purpose': 'Запись интервью', **window()}
    assert api(runtime, '/bookings', 'POST', payload)[0] == 201
    records = dict(backend.records)
    cx = restore_records(records)
    assert dump_records(cx) == records
    cx.close()
    with pytest.raises(RuntimeError):
        with runtime.database.atomic() as cx:
            cx.execute("UPDATE bookings SET purpose='Не сохранять'")
            raise RuntimeError('Не сохранять изменения')
    assert api(factory(), '/bookings')[1][0]['id'] == 1
    payload['equipment_id'] = 2
    assert api(factory(), '/bookings', 'POST', payload)[1]['id'] == 2
    assert any(key.startswith('bookings:') for key in backend.records)


def test_web_ui_all_lifecycle_and_exports_with_persistent_records(cloud):
    _, _, _, factory = cloud
    runtime = factory()
    assert invoke(runtime, http_event('/'))['statusCode'] == 200
    assert invoke(runtime, http_event('/static/app.js'))['statusCode'] == 200
    assert invoke(runtime, http_event('/docs'))['statusCode'] == 200
    assert api(runtime, '/equipment', key='wrong')[0] == 401
    assert len(api(runtime, '/equipment')[1]) == 70
    payload = {'equipment_id': 2, 'purpose': 'Запись интервью', **window(minutes=2)}
    code, booking = api(runtime, '/bookings', 'POST', payload)
    assert code == 201
    path = f"/bookings/{booking['id']}"
    assert api(runtime, path, actor='student-2')[0] == 404
    assert api(runtime, '/bookings', 'POST', payload, actor='student-2')[0] == 409
    assert api(runtime, path+'/decision', 'POST', {'decision':'needs_info','comment':'Уточните цель'},
               actor='admin-1')[1]['status'] == 'needs_info'
    assert api(factory(), path, 'PATCH', {key: payload[key] for key in ('start_at','end_at','purpose')})[0] == 200
    assert api(runtime, path+'/decision', 'POST', {'decision':'approve'}, actor='admin-1')[0] == 200
    assert api(runtime, path+'/issue', 'POST', actor='admin-1')[1]['status'] == 'issued'
    assert api(factory(), path+'/return', 'POST', {'condition':'damaged'}, actor='admin-1')[0] == 200
    assert api(runtime, '/equipment/2')[1]['condition'] == 'maintenance'
    assert len(api(factory(), path+'/history')[1]) == 6
    assert api(runtime, '/admin/analytics', actor='admin-1')[0] == 200
    csv = invoke(runtime, http_event('/admin/analytics/bookings.csv', actor='admin-1'))
    assert csv['statusCode'] == 200 and 'booking_id' in csv['body']
    assert api(factory(), '/favorites/1', 'PUT')[0] == 200
    assert api(factory(), '/favorites')[1][0]['id'] == 1
    assert api(factory(), '/profile', 'PATCH', {'user_type':'staff','preferred_category':'Звук'})[0] == 200
    assert api(factory(), '/recommendations')[1][0]['category'] == 'Звук'


def test_cold_webhooks_dialog_deduplication_admin_buttons_and_notifications(cloud):
    backend, calls, _, factory = cloud
    start = (datetime.now(timezone.utc)+timedelta(minutes=5)).astimezone(timezone(timedelta(hours=3)))
    texts = ['/book CM3', start.strftime('%d.%m.%Y %H:%M'),
             (start+timedelta(hours=2)).strftime('%d.%m.%Y %H:%M'), 'Съёмка интервью']
    for number, text in enumerate(texts, 1):
        assert invoke(factory(), webhook_event(message(number, text)))['statusCode'] == 200
    sent = len(calls)
    assert invoke(factory(), webhook_event(message(4, texts[-1])))['statusCode'] == 200
    assert len(calls) == sent
    bookings = api(factory(), '/bookings', actor='admin-1')[1]
    assert len(bookings) == 1 and bookings[0]['student_id'] == 'tg-123'
    identity_headers = {'X-Bot-Key': 'isolated-bot-key'}
    assert api(factory(), '/profile', actor='tg-123')[0] == 401
    assert api(factory(), '/profile', actor='tg-123', headers=identity_headers)[0] == 200
    for number, command in enumerate(('/admin','/requests'), 10):
        invoke(factory(), webhook_event(message(number, command, 9000)))
    assert any(body.get('reply_markup') for method, body in calls if method == 'sendMessage')
    booking_id = bookings[0]['id']
    callback = {'update_id': 12, 'callback_query': {'id':'callback-12','from':{'id':9000},
                'message':{'chat':{'id':9000,'type':'private'}}, 'data':f'review:approve:{booking_id}'}}
    assert invoke(factory(), webhook_event(callback))['statusCode'] == 200
    assert api(factory(), '/bookings', actor='admin-1')[1][0]['status'] == 'approved'
    assert invoke(factory(), timer_event())['statusCode'] == 200
    assert any('Одобрена' in body.get('text','') and body.get('chat_id') == 123 for _, body in calls)
    assert not any(key == 'bot_state:["dialog:123"]' for key in backend.records)


def test_reject_dialog_survives_restart_and_telegram_commands(cloud):
    _, calls, _, factory = cloud
    for number, command in enumerate(('/start','/id','/catalog Sony','/profile студент | Звук',
                                       '/favorite CM3','/favorites','/recommend','/unsubscribe','/subscribe'), 1):
        assert invoke(factory(), webhook_event(message(number, command)))['statusCode'] == 200
    runtime = factory()
    payload = {'equipment_id':1, 'purpose':'Запись интервью', **window()}
    code, booking = api(runtime, '/bookings', 'POST', payload, actor='tg-123',
                         headers={'X-Bot-Key':'isolated-bot-key'})
    assert code == 201
    invoke(factory(), webhook_event(message(20, '/admin', 9000)))
    invoke(factory(), webhook_event(message(21, f"/reject {booking['id']}", 9000)))
    invoke(factory(), webhook_event(message(22, 'Измените период', 9000)))
    saved = api(factory(), f"/bookings/{booking['id']}", actor='admin-1')[1]
    assert saved['status'] == 'rejected' and saved['review_comment'] == 'Измените период'
    invoke(factory(), webhook_event(message(23, '/logout', 9000)))
    assert any('вышли' in body.get('text','') for _, body in calls)


def test_retry_does_not_duplicate_booking_or_bot_reply(cloud):
    backend, calls, _, factory = cloud
    runtime = factory()
    backend.conflict_next_write = True
    payload = {'equipment_id':1, 'purpose':'Запись интервью', **window()}
    assert api(runtime, '/bookings', 'POST', payload)[0] == 201
    assert len(api(runtime, '/bookings')[1]) == 1
    backend.conflict_next_write = True
    assert invoke(runtime, webhook_event(message(50, '/start')))['statusCode'] == 200
    assert sum('Бронирование оборудования' in body.get('text','') for _,body in calls) == 1


def test_two_instances_compete_for_same_equipment(cloud):
    _, _, _, factory = cloud
    runtimes = [factory(), factory()]
    payload = {'equipment_id':1,'purpose':'Запись интервью',**window()}
    def book(index):
        return api(runtimes[index], '/bookings', 'POST', payload, actor=f'student-{index+1}')[0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(book, [0,1])) == [201,409]


def test_timer_overdue_idle_cost_and_retry_after_telegram_outage(cloud):
    backend, calls, failures, factory = cloud
    runtime = factory()
    baseline = backend.read_count
    assert invoke(runtime, timer_event())['statusCode'] == 200
    assert backend.read_count == baseline + 1
    assert not any(key.startswith('usage_events:') for key in backend.records)
    payload = {'equipment_id':1,'purpose':'Запись интервью',**window()}
    booking = api(runtime, '/bookings', 'POST', payload)[1]
    api(runtime, f"/bookings/{booking['id']}/decision", 'POST', {'decision':'approve'}, actor='admin-1')
    api(runtime, f"/bookings/{booking['id']}/issue", 'POST', actor='admin-1')
    with runtime.database.atomic() as cx:
        cx.execute('UPDATE bookings SET start_at=?,end_at=? WHERE id=?',
                   ((datetime.now(timezone.utc)-timedelta(hours=2)).isoformat(),
                    (datetime.now(timezone.utc)-timedelta(hours=1)).isoformat(),booking['id']))
    assert json.loads(invoke(factory(), timer_event())['body'])['overdue'] == 1
    assert json.loads(invoke(factory(), timer_event())['body'])['overdue'] == 0
    failures.append(True)
    assert invoke(factory(), webhook_event(message(90, '/id')))['statusCode'] == 200
    assert not calls
    failures.clear()
    runtime = factory()
    with runtime.database.atomic() as cx:
        cx.execute("UPDATE telegram_outbox SET next_attempt_at='2000-01-01T00:00:00+00:00'")
    assert invoke(runtime, timer_event())['statusCode'] == 200
    assert any('Telegram ID' in body.get('text','') for _,body in calls)


def test_http_adapter_security_query_parameters_and_base64(cloud):
    _, _, _, factory = cloud
    runtime = factory()
    assert invoke(runtime, webhook_event(message(1,'/start'), secret='wrong'))['statusCode'] == 403
    assert invoke(runtime, http_event('/telegram'))['statusCode'] == 405
    assert invoke(runtime, {'messages':[]})['statusCode'] == 400
    event = http_event('/telegram', 'POST', headers={'X-Telegram-Bot-Api-Secret-Token':'webhook-key'})
    event['body'] = base64.b64encode(json.dumps(message(2,'/id')).encode()).decode()
    event['isBase64Encoded'] = True
    assert invoke(runtime, event)['statusCode'] == 200
    event = http_event('/equipment')
    event['multiValueQueryStringParameters'] = {key:[value] for key,value in window().items()}
    result = invoke(runtime, event)
    assert result['statusCode'] == 200
    assert all(item['available_for_period'] is True or item['condition'] == 'maintenance'
               for item in json.loads(result['body']))


def test_ydb_adapter_pagination_and_parameterized_diff():
    from types import SimpleNamespace
    from api.storage import YdbTransaction
    class Session:
        def prepare(self, query):
            return query
    class Transaction:
        def __init__(self):
            self.calls = []
        def execute(self, query, parameters, commit_tx=False):
            self.calls.append((query, parameters, commit_tx))
            if commit_tx:
                return []
            start = int(parameters['$after'] or 0)
            rows = [SimpleNamespace(record_key=f'{number:04}', payload=str(number))
                    for number in range(start+1, min(start+201, 202))]
            return [SimpleNamespace(rows=rows)]
    transaction = Transaction()
    remote = YdbTransaction(Session(), transaction, 'cavt_records')
    assert len(remote.read()) == 201
    assert len(transaction.calls) == 2
    assert transaction.calls[1][1] == {'$after':'0200'}
    remote.commit({'users:["tg-123"]':'{"role":"student"}'}, {'removed'})
    query, parameters, committed = transaction.calls[-1]
    assert committed and remote.finished
    assert parameters['$keys'] == ['removed']
    assert parameters['$rows'][0]['record_key'] == 'users:["tg-123"]'
    assert 'tg-123' not in query


def test_ydb_aborted_commit_preserves_retryable_error():
    import ydb
    from api.storage import YdbBackend
    class Transaction:
        def execute(self, query, parameters=None, commit_tx=False):
            if commit_tx:
                raise ydb.Aborted('Конфликт транзакций')
            return []
        def rollback(self):
            raise AssertionError('SDK не разрешает rollback после попытки commit')
    class Session:
        def transaction(self, mode):
            return Transaction()
        def prepare(self, query):
            return query
    class Pool:
        @contextmanager
        def checkout(self, timeout):
            yield Session()
    backend = YdbBackend.__new__(YdbBackend)
    backend.pool, backend.table = Pool(), 'cavt_records'
    with pytest.raises(StorageBusy):
        with backend.begin() as transaction:
            transaction.commit({'a':'b'}, set())


def test_cloud_archive_and_gateway_contract(tmp_path):
    from pathlib import Path
    from zipfile import ZipFile
    import yaml
    from scripts.build_cloud import build
    root = Path(__file__).resolve().parents[1]
    archive_path = build(tmp_path/'function.zip')
    with ZipFile(archive_path) as archive:
        assert archive.testzip() is None
        names = archive.namelist()
        assert 'cloud/function.py' in names and 'api/storage.py' in names
        assert not any(name.startswith(('.git/','.secrets/','.venv/','data/runtime/')) or name.endswith('.env')
                       for name in names)
        assert 'ydb==3.40.1' in archive.read('requirements.txt').decode()
    gateway = yaml.safe_load((root/'deploy/gateway-serverless.yaml').read_text(encoding='utf-8'))
    assert set(gateway['paths']) == {'/', '/{path+}'}
    for route in gateway['paths'].values():
        integration = route['x-yc-apigateway-any-method']['x-yc-apigateway-integration']
        assert integration['payload_format_version'] == '1.0'
        assert integration['service_account_id']
