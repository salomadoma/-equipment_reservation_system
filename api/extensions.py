"""Клиенты, профили, аналитика и доставка уведомлений поверх прежнего API."""
from __future__ import annotations

import asyncio
import csv
import hmac
import io
import json
import os
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
LABELS = {
    'created': 'создана', 'updated': 'исправлена', 'approve': 'одобрена',
    'reject': 'отклонена', 'needs_info': 'требует уточнения', 'issued': 'выдана',
    'returned': 'возвращена', 'cancelled': 'отменена', 'overdue': 'просрочена',
}
COMMANDS = [
    ('help', 'Все команды'), ('catalog', 'Каталог техники'),
    ('available', 'Доступность на период'), ('book', 'Новая заявка'),
    ('my', 'Мои заявки'), ('edit', 'Исправить заявку'), ('cancel', 'Отменить заявку'),
    ('history', 'История заявки'), ('profile', 'Профиль и интересующая категория'),
    ('recommend', 'Подбор по профилю и истории'), ('favorite', 'Добавить технику в избранное'),
    ('favorites', 'Моё избранное'), ('subscribe', 'Включить уведомления'),
    ('unsubscribe', 'Отключить уведомления'),
    ('id', 'Мой Telegram ID'), ('admin', 'Вход администратора'),
    ('requests', 'Заявки на рассмотрении'), ('approve', 'Одобрить заявку'),
    ('reject', 'Отклонить заявку'), ('logout', 'Выйти из режима администратора'),
]


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def telegram_admin_allowed(chat_id):
    allowed = {value.strip() for value in os.getenv('TELEGRAM_ADMIN_IDS', '').split(',') if value.strip()}
    return str(chat_id) in allowed


def initialize(cx):
    additions = {
        'users': {
            'display_name': "TEXT NOT NULL DEFAULT 'Участник'",
            'user_type': "TEXT NOT NULL DEFAULT 'student'",
            'preferred_category': "TEXT NOT NULL DEFAULT ''",
            'telegram_chat_id': 'INTEGER', 'subscribed': 'INTEGER NOT NULL DEFAULT 1',
            'admin_until': 'TEXT',
        },
        'equipment': {'inventory_code': "TEXT NOT NULL DEFAULT ''"},
    }
    for table, columns in additions.items():
        existing = {row['name'] for row in cx.execute(f'PRAGMA table_info({table})')}
        for column, definition in columns.items():
            if column not in existing:
                cx.execute(f'ALTER TABLE {table} ADD COLUMN {column} {definition}')
    cx.executescript('''
        CREATE TABLE IF NOT EXISTS favorites (
            user_id TEXT REFERENCES users(id), equipment_id INTEGER REFERENCES equipment(id),
            PRIMARY KEY(user_id, equipment_id));
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY, user_id TEXT REFERENCES users(id), booking_id INTEGER REFERENCES bookings(id),
            text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS usage_events (
            id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor_id TEXT, source TEXT NOT NULL,
            method TEXT NOT NULL, path TEXT NOT NULL, status INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS bot_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS booking_keys (
            user_id TEXT REFERENCES users(id), key TEXT, digest TEXT NOT NULL,
            booking_id INTEGER REFERENCES bookings(id), PRIMARY KEY(user_id,key));
        CREATE TABLE IF NOT EXISTS telegram_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT, method TEXT NOT NULL, payload TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TEXT NOT NULL, created_at TEXT NOT NULL);
    ''')
    cx.executemany('INSERT OR IGNORE INTO users(id,role,display_name,user_type) VALUES (?,?,?,?)', [
        ('staff-1', 'student', 'Сотрудник ЦАВТ', 'staff'),
    ])
    cx.execute("UPDATE users SET display_name='Студент' WHERE id='student-1'")
    cx.execute("UPDATE users SET display_name='Студент 2' WHERE id='student-2'")
    cx.execute("UPDATE users SET display_name='Администратор' WHERE id='admin-1'")
    cx.execute("UPDATE users SET display_name='Сотрудник ЦАВТ' WHERE id='staff-1'")
    cx.execute("UPDATE equipment SET description='' WHERE description LIKE 'Единица из каталога %'")
    # Каталог добавляется один раз. Изменённое через систему состояние сохраняется.
    if cx.execute('SELECT COUNT(*) FROM equipment').fetchone()[0] == 0:
        items = json.loads((ROOT / 'data/equipment.json').read_text(encoding='utf-8'))
        cx.executemany('''INSERT INTO equipment(id,name,category,description,condition,inventory_code)
            VALUES (:id,:name,:category,:description,:condition,:inventory_code)''', items)


def queue_notification(cx, booking_id, action, note):
    row = cx.execute('''SELECT b.student_id,u.subscribed FROM bookings b
        JOIN users u ON u.id=b.student_id WHERE b.id=?''',
        (booking_id,)).fetchone()
    if row and row['subscribed']:
        codes = [item[0] for item in cx.execute('''SELECT e.inventory_code FROM booking_equipment i
            JOIN equipment e ON e.id=i.equipment_id WHERE i.booking_id=? ORDER BY i.position''', (booking_id,))]
        text = f"Заявка #{booking_id} · {', '.join(codes)}\n{LABELS.get(action, action).capitalize()}"
        if note:
            text += f'\n{note}'
        cx.execute('''INSERT INTO notifications(user_id,booking_id,text,next_attempt_at,created_at)
            VALUES (?,?,?,?,?)''', (row['student_id'], booking_id, text, timestamp(), timestamp()))


class ProfileUpdate(BaseModel):
    user_type: Literal['student', 'staff'] = 'student'
    preferred_category: str = Field(default='', max_length=60)
    subscribed: bool = True


class TelegramUser(BaseModel):
    chat_id: int = Field(gt=0)
    display_name: str = Field(min_length=1, max_length=80)


class TelegramAdminSession(BaseModel):
    chat_id: int = Field(gt=0)


class Acknowledge(BaseModel):
    delivered: bool
    retry_after: int = Field(default=30, ge=1, le=86400)
    permanent: bool = False


def install_extensions(app, db, actor, get_booking, list_equipment, overdue_check):
    @app.middleware('http')
    async def protect_and_measure(request: Request, call_next):
        path = request.url.path
        protected = path.startswith(('/equipment', '/bookings', '/admin', '/profile', '/favorites',
                                     '/recommendations', '/notifications', '/directory'))
        identity = request.headers.get('X-Actor-Id', '')
        bot_key = os.getenv('BOT_API_KEY', '')
        supplied_bot_key = request.headers.get('X-Bot-Key', '')
        bot_access = bool(bot_key) and hmac.compare_digest(bot_key, supplied_bot_key)
        access_key = os.getenv('DEMO_ACCESS_KEY', '')
        if protected and ((identity.startswith('tg-') and not bot_access) or
                          (access_key and not bot_access and not hmac.compare_digest(
                              access_key, request.headers.get('X-Access-Key', '')))):
            return JSONResponse(status_code=401, content={'detail': 'Требуется авторизация'})
        result = await call_next(request)
        background_job = (bot_access and request.headers.get('X-Background-Job') == '1'
                          and path == '/admin/jobs/overdue-check')
        if protected and not background_job:
            with db(write=True) as cx:
                cx.execute('''INSERT INTO usage_events(at,actor_id,source,method,path,status)
                    VALUES (?,?,?,?,?,?)''', (timestamp(), identity, 'telegram' if bot_access else 'web',
                                             request.method, path, result.status_code))
        return result

    def require_bot(key):
        configured = os.getenv('BOT_API_KEY', '')
        if not configured or not hmac.compare_digest(configured, key):
            raise HTTPException(403, 'Доступ разрешён только процессу бота')

    @app.get('/health', tags=['Service'])
    def health():
        with db() as cx:
            cx.execute('SELECT 1').fetchone()
        return {'status': 'ok', 'version': app.version}

    @app.get('/commands', tags=['Service'])
    def commands():
        return [{'command': '/' + command, 'description': description} for command, description in COMMANDS]

    @app.get('/profile', tags=['Profile'])
    def profile(x_actor_id: str = Header(...)):
        with db() as cx:
            row = dict(actor(cx, x_actor_id))
            row.pop('telegram_chat_id', None)
            return row

    @app.patch('/profile', tags=['Profile'])
    def update_profile(body: ProfileUpdate, x_actor_id: str = Header(...)):
        with db(write=True) as cx:
            actor(cx, x_actor_id, 'student')
            categories = {row[0] for row in cx.execute('SELECT DISTINCT category FROM equipment')}
            if body.preferred_category and body.preferred_category not in categories:
                raise HTTPException(422, 'Выберите категорию из каталога')
            cx.execute('UPDATE users SET user_type=?,preferred_category=?,subscribed=? WHERE id=?',
                       (body.user_type, body.preferred_category, int(body.subscribed), x_actor_id))
            if not body.subscribed:
                cx.execute("UPDATE notifications SET status='skipped' WHERE user_id=? AND status='pending'", (x_actor_id,))
        return profile(x_actor_id)

    @app.get('/directory', tags=['Administration'])
    def directory(x_actor_id: str = Header(...)):
        with db() as cx:
            actor(cx, x_actor_id, 'admin')
            return [dict(row) for row in cx.execute('SELECT id,display_name,user_type FROM users ORDER BY id')]

    @app.get('/bookings/{booking_id}/history', tags=['Bookings'])
    def booking_history(booking_id: int, x_actor_id: str = Header(...)):
        with db() as cx:
            get_booking(cx, booking_id, x_actor_id)
            return [dict(row) for row in cx.execute('SELECT * FROM booking_events WHERE booking_id=? ORDER BY id', (booking_id,))]

    @app.get('/favorites', tags=['Profile'])
    def favorites(x_actor_id: str = Header(...)):
        with db() as cx:
            actor(cx, x_actor_id)
            return [dict(row) for row in cx.execute('''SELECT e.* FROM favorites f JOIN equipment e
                ON e.id=f.equipment_id WHERE f.user_id=? ORDER BY e.name''', (x_actor_id,))]

    @app.put('/favorites/{equipment_id}', tags=['Profile'])
    def add_favorite(equipment_id: int, x_actor_id: str = Header(...)):
        with db(write=True) as cx:
            actor(cx, x_actor_id, 'student')
            if not cx.execute('SELECT 1 FROM equipment WHERE id=?', (equipment_id,)).fetchone():
                raise HTTPException(404, 'Техника не найдена')
            cx.execute('INSERT OR IGNORE INTO favorites VALUES (?,?)', (x_actor_id, equipment_id))
        return {'saved': True}

    @app.delete('/favorites/{equipment_id}', tags=['Profile'])
    def remove_favorite(equipment_id: int, x_actor_id: str = Header(...)):
        with db(write=True) as cx:
            actor(cx, x_actor_id, 'student')
            cx.execute('DELETE FROM favorites WHERE user_id=? AND equipment_id=?', (x_actor_id, equipment_id))
        return {'saved': False}

    @app.get('/recommendations', tags=['Profile'])
    def recommendations(x_actor_id: str = Header(...)):
        with db() as cx:
            user = actor(cx, x_actor_id)
            favorite_ids = {r[0] for r in cx.execute('SELECT equipment_id FROM favorites WHERE user_id=?', (x_actor_id,))}
            counts = {r['equipment_id']: r['count'] for r in cx.execute('''SELECT i.equipment_id,COUNT(*) AS count
                FROM bookings b JOIN booking_equipment i ON i.booking_id=b.id
                WHERE b.student_id=? GROUP BY i.equipment_id''', (x_actor_id,))}
        items = list_equipment(x_actor_id=x_actor_id, start_at=None, end_at=None)
        for item in items:
            category_match = bool(user['preferred_category']) and item['category'] == user['preferred_category']
            item['score'] = int(category_match) * 20 + int(item['id'] in favorite_ids) * 10 + counts.get(item['id'], 0)
            item['reason'] = 'Категория из профиля' if category_match else ('В избранном' if item['id'] in favorite_ids else
                              ('Вы уже бронировали' if item['id'] in counts else 'Доступно сейчас'))
        return sorted((item for item in items if item['available_now']), key=lambda item: (-item['score'], item['id']))[:6]

    @app.get('/notifications', tags=['Profile'])
    def notifications(x_actor_id: str = Header(...)):
        with db() as cx:
            actor(cx, x_actor_id)
            return [dict(row) for row in cx.execute('''SELECT id,booking_id,text,status,created_at FROM notifications
                WHERE user_id=? ORDER BY id DESC LIMIT 50''', (x_actor_id,))]

    def analytics_rows(cx):
        rows = [dict(row) for row in cx.execute('''SELECT b.id AS booking_id,e.id AS equipment_id,e.inventory_code,e.name AS equipment,
            e.category,u.user_type,b.status,b.created_at,b.start_at,b.end_at,b.issued_at,b.returned_at,
            (SELECT MIN(at) FROM booking_events v WHERE v.booking_id=b.id AND action IN ('approve','reject','needs_info'))
                AS decision_at,
            ROUND((julianday(b.end_at)-julianday(b.start_at))*24,2) AS planned_hours,
            (SELECT COUNT(*) FROM booking_events v WHERE v.booking_id=b.id AND v.action='needs_info') AS clarification_count,
            CASE WHEN b.status='overdue' OR (b.status='issued' AND julianday(b.end_at)<=julianday('now'))
                THEN 1 ELSE 0 END AS currently_overdue,
            CASE WHEN EXISTS(SELECT 1 FROM booking_events v WHERE v.booking_id=b.id AND v.action='overdue')
                THEN 1 ELSE 0 END AS had_overdue
            FROM bookings b JOIN booking_equipment i ON i.booking_id=b.id
            JOIN equipment e ON e.id=i.equipment_id JOIN users u ON u.id=b.student_id
            ORDER BY b.id,i.position''')]
        from collections import Counter
        sizes = Counter(row['booking_id'] for row in rows)
        for row in rows:
            row['equipment_count'] = sizes[row['booking_id']]
            row['booking_weight'] = 1 / row['equipment_count']
            minutes = (round((datetime.fromisoformat(row['decision_at']) -
                              datetime.fromisoformat(row['created_at'])).total_seconds()/60, 2)
                       if row['decision_at'] else None)
            row['decision_weight'] = row['booking_weight'] if minutes is not None else 0
            row['decision_weighted_minutes'] = minutes * row['booking_weight'] if minutes is not None else None
        return rows

    @app.get('/admin/analytics', tags=['Analytics'])
    def analytics(x_actor_id: str = Header(...)):
        with db() as cx:
            actor(cx, x_actor_id, 'admin')
            rows = analytics_rows(cx)
            events = [dict(row) for row in cx.execute('''SELECT date(at) AS day,source,COUNT(*) AS requests
                FROM usage_events GROUP BY day,source ORDER BY day''')]
        return {'bookings': rows, 'requests': events}

    @app.get('/admin/analytics/bookings.csv', tags=['Analytics'])
    def export_csv(x_actor_id: str = Header(...)):
        with db() as cx:
            actor(cx, x_actor_id, 'admin')
            rows = analytics_rows(cx)
        fields = ['booking_id','equipment_id','equipment_count','booking_weight','inventory_code','equipment','category','user_type','status','created_date',
                  'created_at','start_at','end_at','decision_at','decision_minutes','planned_hours',
                  'decision_weight','decision_weighted_minutes','clarification_count','currently_overdue','had_overdue']
        output = io.StringIO(newline='')
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        for row in rows:
            row['created_date'] = row['created_at'][:10]
            row['decision_minutes'] = (round((datetime.fromisoformat(row['decision_at']) -
                                              datetime.fromisoformat(row['created_at'])).total_seconds()/60, 2)
                                       if row['decision_at'] else '')
            writer.writerow(row)
        return Response('\ufeff' + output.getvalue(), media_type='text/csv; charset=utf-8',
                        headers={'Content-Disposition': 'attachment; filename="bookings.csv"'})

    @app.post('/telegram/users', tags=['Telegram'])
    def telegram_user(body: TelegramUser, x_bot_key: str = Header(default='')):
        require_bot(x_bot_key)
        identity = f'tg-{body.chat_id}'
        with db(write=True) as cx:
            cx.execute('''INSERT INTO users(id,role,display_name,telegram_chat_id) VALUES (?,'student',?,?)
                ON CONFLICT(id) DO UPDATE SET display_name=excluded.display_name,telegram_chat_id=excluded.telegram_chat_id''',
                (identity, body.display_name, body.chat_id))
        return {'actor_id': identity}

    @app.post('/telegram/admin/login', tags=['Telegram'])
    def telegram_admin_login(body: TelegramAdminSession, x_bot_key: str = Header(default='')):
        require_bot(x_bot_key)
        if not telegram_admin_allowed(body.chat_id):
            raise HTTPException(403, 'Доступ администратора не выдан')
        expires = (datetime.now(timezone.utc) + timedelta(hours=8)).isoformat(timespec='microseconds')
        identity = f'tg-{body.chat_id}'
        with db(write=True) as cx:
            if not cx.execute('SELECT 1 FROM users WHERE id=?', (identity,)).fetchone():
                raise HTTPException(401, 'Сначала отправьте /start')
            cx.execute("UPDATE users SET role='admin',admin_until=? WHERE id=?", (expires, identity))
        return {'role': 'admin', 'expires_at': expires}

    @app.post('/telegram/admin/logout', tags=['Telegram'])
    def telegram_admin_logout(body: TelegramAdminSession, x_bot_key: str = Header(default='')):
        require_bot(x_bot_key)
        with db(write=True) as cx:
            cx.execute("UPDATE users SET role='student',admin_until=NULL WHERE id=?", (f'tg-{body.chat_id}',))
        return {'role': 'student'}

    @app.post('/telegram/notifications/claim', tags=['Telegram'])
    def claim_notification(x_bot_key: str = Header(default='')):
        require_bot(x_bot_key)
        with db(write=True) as cx:
            cx.execute("""UPDATE notifications SET status='failed' WHERE status='sending'
                AND attempts>=5 AND next_attempt_at<=?""", (timestamp(),))
            row = cx.execute('''SELECT n.*,u.telegram_chat_id FROM notifications n JOIN users u ON u.id=n.user_id
                WHERE u.telegram_chat_id IS NOT NULL AND u.subscribed=1 AND n.status IN ('pending','sending')
                AND n.attempts<5 AND n.next_attempt_at<=? ORDER BY n.id LIMIT 1''', (timestamp(),)).fetchone()
            if not row:
                return None
            lease = (datetime.now(timezone.utc) + timedelta(seconds=120)).isoformat(timespec='microseconds')
            cx.execute("UPDATE notifications SET status='sending',attempts=attempts+1,next_attempt_at=? WHERE id=?", (lease,row['id']))
            return dict(row)

    @app.post('/telegram/notifications/{notification_id}/ack', tags=['Telegram'])
    def acknowledge(notification_id: int, body: Acknowledge, x_bot_key: str = Header(default='')):
        require_bot(x_bot_key)
        with db(write=True) as cx:
            row = cx.execute('SELECT * FROM notifications WHERE id=?', (notification_id,)).fetchone()
            if not row:
                raise HTTPException(404, 'Уведомление не найдено')
            status = 'delivered' if body.delivered else ('failed' if body.permanent or row['attempts'] >= 5 else 'pending')
            retry = (datetime.now(timezone.utc) + timedelta(seconds=body.retry_after)).isoformat(timespec='microseconds')
            cx.execute('UPDATE notifications SET status=?,next_attempt_at=? WHERE id=?', (status,retry,notification_id))
        return {'status': status}

    @app.get('/telegram/offset', tags=['Telegram'])
    def get_offset(x_bot_key: str = Header(default='')):
        require_bot(x_bot_key)
        with db() as cx:
            row = cx.execute("SELECT value FROM bot_state WHERE key='offset'").fetchone()
            return {'offset': int(row['value']) if row else 0}

    @app.put('/telegram/offset/{offset}', tags=['Telegram'])
    def put_offset(offset: int, x_bot_key: str = Header(default='')):
        require_bot(x_bot_key)
        if offset < 0:
            raise HTTPException(422, 'Некорректный offset')
        with db(write=True) as cx:
            cx.execute("INSERT INTO bot_state VALUES ('offset',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(offset),))
        return {'offset': offset}

    @app.get('/', include_in_schema=False)
    def homepage():
        return FileResponse(ROOT / 'web/index.html')

    @app.get('/dashboard', include_in_schema=False)
    def dashboard_page():
        return FileResponse(ROOT / 'web/index.html')

    app.mount('/static', StaticFiles(directory=ROOT / 'web'), name='static')

    @asynccontextmanager
    async def lifespan(_app):
        async def schedule():
            while True:
                try:
                    await asyncio.to_thread(overdue_check, 'admin-1')
                except Exception:
                    logging.exception('Проверка просрочек завершилась ошибкой, повтор через минуту')
                await asyncio.sleep(60)
        task = None
        if os.getenv('SCHEDULER_ENABLED', 'true').lower() == 'true':
            task = asyncio.create_task(schedule())
        try:
            yield
        finally:
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
    app.router.lifespan_context = lifespan
