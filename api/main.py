"""API бронирования оборудования ЦАВТ."""
from __future__ import annotations

import os
import hashlib
import json
from datetime import datetime, timezone, timedelta
from typing import Annotated, Literal
from dotenv import load_dotenv

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field, field_validator, model_validator

load_dotenv()

ACTIVE = ('pending', 'needs_info', 'approved', 'issued', 'overdue')
MAX_ACTIVE = 3
EquipmentId = Annotated[int, Field(ge=1)]


def unique_equipment_ids(ids):
    if len(ids) != len(set(ids)):
        raise ValueError('Одна единица оборудования не может повторяться в заявке')
    return ids


def now():
    return datetime.now(timezone.utc)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds')


def require_aware(value: datetime):
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('Дата и время должны содержать часовой пояс (например, +03:00 или Z)')
    return value


class BookingCreate(BaseModel):
    equipment_id: EquipmentId | None = None
    start_at: datetime
    end_at: datetime
    purpose: str = Field(min_length=5, max_length=300)
    equipment_ids: list[EquipmentId] | None = Field(default=None, min_length=1, max_length=70)

    @field_validator('purpose')
    @classmethod
    def meaningful_purpose(cls, value):
        if len(value.strip()) < 5:
            raise ValueError('Опишите цель использования, минимум 5 символов')
        return value.strip()

    @model_validator(mode='after')
    def select_equipment(self):
        if self.equipment_ids is None:
            if self.equipment_id is None:
                raise ValueError('Выберите оборудование для заявки')
            self.equipment_ids = [self.equipment_id]
        unique_equipment_ids(self.equipment_ids)
        if self.equipment_id is not None and self.equipment_id != self.equipment_ids[0]:
            raise ValueError('equipment_id должен совпадать с первой единицей equipment_ids')
        self.equipment_id = self.equipment_ids[0]
        return self

    @model_validator(mode='after')
    def validate_period(self):
        require_aware(self.start_at)
        require_aware(self.end_at)
        if self.end_at <= self.start_at:
            raise ValueError('end_at должно быть позже start_at')
        return self


class BookingUpdate(BaseModel):
    start_at: datetime
    end_at: datetime
    purpose: str = Field(min_length=5, max_length=300)
    equipment_ids: list[EquipmentId] | None = Field(default=None, min_length=1, max_length=70)

    @model_validator(mode='after')
    def valid(self):
        if self.equipment_ids is not None:
            unique_equipment_ids(self.equipment_ids)
        self.purpose = BookingCreate.meaningful_purpose(self.purpose)
        return BookingCreate.validate_period(self)


class DecisionRequest(BaseModel):
    decision: Literal['approve', 'reject', 'needs_info']
    comment: str | None = Field(default=None, max_length=500)


class ReturnRequest(BaseModel):
    condition: Literal['good', 'damaged']
    comment: str | None = Field(default=None, max_length=500)
    damaged_equipment_ids: list[EquipmentId] | None = Field(default=None, max_length=70)

    @model_validator(mode='after')
    def valid_damage(self):
        if self.damaged_equipment_ids is not None:
            unique_equipment_ids(self.damaged_equipment_ids)
            if self.condition == 'good' and self.damaged_equipment_ids:
                raise ValueError('При исправном возврате повреждённые единицы не указываются')
            if self.condition == 'damaged' and not self.damaged_equipment_ids:
                raise ValueError('Выберите повреждённое оборудование')
        return self


class EquipmentOut(BaseModel):
    id: int
    name: str
    category: str
    description: str
    condition: str
    available_now: bool
    available_for_period: bool | None = None
    inventory_code: str = ''


class BookingOut(BaseModel):
    id: int
    student_id: str
    equipment_id: int
    equipment_ids: list[int]
    damaged_equipment_ids: list[int]
    start_at: str
    end_at: str
    purpose: str
    status: str
    review_comment: str | None = None
    return_condition: str | None = None
    created_at: str
    issued_at: str | None = None
    returned_at: str | None = None


class EventOut(BaseModel):
    id: int
    booking_id: int
    actor_id: str
    action: str
    at: str
    note: str | None = None


class JobOut(BaseModel):
    checked: int
    newly_overdue: int


def create_app(db_path: str | None = None, *, database=None) -> FastAPI:
    dbfile = db_path or os.getenv('MEDIALAB_DB', 'data/runtime/equipment.db')
    from api.storage import SQLiteDatabase, database_from_settings
    from api.booking_items import booking_dict, ensure_booking_items, item_ids, replace_items
    db = database if database is not None else (SQLiteDatabase(db_path) if db_path else database_from_settings(dbfile))
    app = FastAPI(
        title='ЦАВТ · Бронирование оборудования', version='2.2.0',
        dependencies=[Depends(APIKeyHeader(name='X-Access-Key', auto_error=False))],
        description='Каталог, бронирование, согласование, выдача и возврат оборудования ЦАВТ.',
        openapi_tags=[
            {'name': 'Equipment', 'description': 'Каталог и доступность на период'},
            {'name': 'Bookings', 'description': 'Заявки студентов'},
            {'name': 'Administration', 'description': 'Решения и физический учет'},
        ],
    )

    app.state.database = db

    with db(write=True) as cx:
        cx.executescript('''
        CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY,
            role TEXT NOT NULL CHECK(role IN ('student','admin'))
        );
        CREATE TABLE IF NOT EXISTS equipment (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            description TEXT NOT NULL,
            condition TEXT NOT NULL DEFAULT 'ready' CHECK(condition IN ('ready','maintenance'))
        );
        CREATE TABLE IF NOT EXISTS bookings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id TEXT NOT NULL REFERENCES users(id),
            equipment_id INTEGER NOT NULL REFERENCES equipment(id),
            start_at TEXT NOT NULL,
            end_at TEXT NOT NULL,
            purpose TEXT NOT NULL,
            status TEXT NOT NULL,
            review_comment TEXT,
            return_condition TEXT,
            created_at TEXT NOT NULL,
            issued_at TEXT,
            returned_at TEXT,
            CHECK(end_at > start_at)
        );
        CREATE INDEX IF NOT EXISTS idx_bookings_equipment_period
            ON bookings(equipment_id, start_at, end_at, status);
        CREATE INDEX IF NOT EXISTS idx_bookings_student_status
            ON bookings(student_id, status);
        CREATE TABLE IF NOT EXISTS booking_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            booking_id INTEGER NOT NULL REFERENCES bookings(id),
            actor_id TEXT NOT NULL,
            action TEXT NOT NULL,
            at TEXT NOT NULL,
            note TEXT
        );
        ''')
        cx.executemany('INSERT OR IGNORE INTO users(id, role) VALUES (?,?)', [
            ('student-1','student'), ('student-2','student'), ('admin-1','admin')])
        from api.extensions import initialize
        initialize(cx)
        ensure_booking_items(cx)

    def actor(cx, actor_id: str, role: str | None = None):
        r = cx.execute('SELECT * FROM users WHERE id=?', (actor_id,)).fetchone()
        if r is None:
            raise HTTPException(401, 'Пользователь не найден')
        if actor_id.startswith('tg-') and r['role'] == 'admin':
            from api.extensions import telegram_admin_allowed
            if (not telegram_admin_allowed(r['telegram_chat_id']) or not r['admin_until']
                    or datetime.fromisoformat(r['admin_until']) <= now()):
                raise HTTPException(401, 'Сессия администратора истекла. Выполните /admin или /logout')
        if role is not None and r['role'] != role:
            raise HTTPException(403, 'Недостаточно прав')
        return r

    def get_booking(cx, booking_id: int, actor_id: str):
        a = actor(cx, actor_id)
        r = cx.execute('SELECT * FROM bookings WHERE id=?', (booking_id,)).fetchone()
        if r is None:
            raise HTTPException(404, 'Заявка не найдена')
        if a['role'] == 'student' and r['student_id'] != actor_id:
            raise HTTPException(404, 'Заявка не найдена')
        return r

    def equipment_exists(cx, equipment_id: int):
        r = cx.execute('SELECT * FROM equipment WHERE id=?', (equipment_id,)).fetchone()
        if r is None:
            raise HTTPException(404, 'Оборудование не найдено')
        if r['condition'] != 'ready':
            raise HTTPException(409, f"{r['inventory_code']}: оборудование на обслуживании")
        return r

    def has_overlap(cx, equipment_id: int, start_at: str, end_at: str, excluding: int = -1):
        placeholders = ','.join('?' for _ in ACTIVE)
        r = cx.execute(f'''SELECT b.id FROM bookings b JOIN booking_equipment i ON i.booking_id=b.id
            WHERE i.equipment_id=? AND b.id!=? AND b.status IN ({placeholders})
            AND b.start_at<? AND b.end_at>? LIMIT 1''',
            (equipment_id, excluding, *ACTIVE, end_at, start_at)).fetchone()
        physical = cx.execute('''SELECT 1 FROM bookings b JOIN booking_equipment i ON i.booking_id=b.id
            WHERE i.equipment_id=? AND b.id!=? AND b.status IN ('issued','overdue')
            AND b.returned_at IS NULL AND b.end_at<=? LIMIT 1''',
            (equipment_id, excluding, iso(now()))).fetchone()
        return r is not None or physical is not None

    def check_student_limits(cx, student_id: str, excluding: int = -1):
        pending = cx.execute('''SELECT COUNT(*) AS n FROM bookings
            WHERE student_id=? AND id!=? AND status IN ('pending','needs_info','approved','issued','overdue')''',
            (student_id, excluding)).fetchone()['n']
        if pending >= MAX_ACTIVE:
            raise HTTPException(403, f'Лимит: не более {MAX_ACTIVE} активных заявок')
        late = cx.execute('''SELECT id FROM bookings WHERE student_id=?
            AND status IN ('issued','overdue') AND end_at<=? LIMIT 1''',
            (student_id, iso(now()))).fetchone()
        if late:
            raise HTTPException(403, 'Новые заявки запрещены до возврата просроченной техники')

    def event(cx, booking_id: int, who: str, action: str, note: str | None = None):
        cx.execute('INSERT INTO booking_events(booking_id,actor_id,action,at,note) VALUES (?,?,?,?,?)',
                   (booking_id, who, action, iso(now()), note))
        from api.extensions import queue_notification
        queue_notification(cx, booking_id, action, note)

    def check_items(cx, ids, start_at=None, end_at=None, excluding=-1):
        for equipment_id in ids:
            item = equipment_exists(cx, equipment_id)
            if start_at is not None and has_overlap(cx, equipment_id, start_at, end_at, excluding):
                raise HTTPException(409, f"{item['inventory_code']}: техника уже забронирована на выбранный период")

    @app.get('/equipment', tags=['Equipment'], response_model=list[EquipmentOut],
             summary='Получить каталог техники')
    def list_equipment(x_actor_id: str = Header(..., alias='X-Actor-Id'),
                       start_at: datetime | None = Query(None), end_at: datetime | None = Query(None)):
        if (start_at is None) != (end_at is None):
            raise HTTPException(422, 'Укажите оба параметра периода')
        if start_at is not None:
            if start_at.tzinfo is None or end_at.tzinfo is None or start_at.utcoffset() is None or end_at.utcoffset() is None:
                raise HTTPException(422, 'Укажите часовой пояс')
            if end_at <= start_at:
                raise HTTPException(422, 'Некорректный период')
        with db() as cx:
            actor(cx, x_actor_id)
            rows = cx.execute('SELECT * FROM equipment ORDER BY id').fetchall()
            result = []
            for r in rows:
                active = cx.execute("""SELECT 1 FROM bookings b JOIN booking_equipment i ON i.booking_id=b.id
                    WHERE i.equipment_id=? AND b.status IN ('pending','needs_info','approved','issued','overdue')
                    AND ((b.start_at<=? AND b.end_at>?) OR (b.status IN ('issued','overdue') AND b.returned_at IS NULL)) LIMIT 1""",
                    (r['id'], iso(now()), iso(now()))).fetchone()
                free = None
                if start_at is not None:
                    free = r['condition']=='ready' and not has_overlap(cx, r['id'], iso(start_at), iso(end_at))
                result.append({**dict(r), 'available_now': r['condition']=='ready' and active is None,
                               'available_for_period': free})
            return result

    @app.get('/equipment/{equipment_id}', tags=['Equipment'], response_model=EquipmentOut,
             summary='Получить информацию об оборудовании')
    def equipment_detail(equipment_id: int, x_actor_id: str = Header(..., alias='X-Actor-Id')):
        with db() as cx:
            actor(cx, x_actor_id)
            r = cx.execute('SELECT * FROM equipment WHERE id=?', (equipment_id,)).fetchone()
            if not r:
                raise HTTPException(404, 'Оборудование не найдено')
            occupied = cx.execute('''SELECT 1 FROM bookings b JOIN booking_equipment i ON i.booking_id=b.id
                WHERE i.equipment_id=? AND b.status IN ('pending','needs_info','approved','issued','overdue')
                AND ((b.start_at<=? AND b.end_at>?) OR (b.status IN ('issued','overdue') AND b.returned_at IS NULL)) LIMIT 1''',
                (equipment_id, iso(now()), iso(now()))).fetchone()
            return {**dict(r), 'available_now': r['condition']=='ready' and occupied is None}

    @app.post('/bookings', tags=['Bookings'], response_model=BookingOut, status_code=201,
              summary='Создать заявку на бронирование',
              description='Проверяет лимит, просрочки и пересечение периодов в одной транзакции.')
    def create_booking(body: BookingCreate, x_actor_id: str = Header(..., alias='X-Actor-Id'),
                       idempotency_key: str | None = Header(default=None, max_length=128)):
        with db(write=True) as cx:
            actor(cx, x_actor_id, 'student')
            digest = hashlib.sha256(json.dumps({
                'equipment_ids': sorted(body.equipment_ids), 'start_at': iso(body.start_at),
                'end_at': iso(body.end_at), 'purpose': body.purpose,
            }, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()
            legacy = body.model_dump_json(exclude={'equipment_ids'})
            legacy_digest = hashlib.sha256(legacy.encode()).hexdigest() if len(body.equipment_ids) == 1 else None
            if idempotency_key:
                previous = cx.execute('SELECT * FROM booking_keys WHERE user_id=? AND key=?',
                                      (x_actor_id,idempotency_key)).fetchone()
                if previous:
                    if previous['digest'] not in (digest, legacy_digest):
                        raise HTTPException(409, 'Этот ключ запроса уже использован с другими данными')
                    return booking_dict(cx, get_booking(cx, previous['booking_id'], x_actor_id))
            if body.start_at < now():
                raise HTTPException(422, 'Нельзя забронировать прошедший период')
            check_student_limits(cx, x_actor_id)
            check_items(cx, body.equipment_ids, iso(body.start_at), iso(body.end_at))
            cur = cx.execute('''INSERT INTO bookings
                (student_id,equipment_id,start_at,end_at,purpose,status,created_at)
                VALUES (?,?,?,?,?,?,?)''', (x_actor_id, body.equipment_id, iso(body.start_at),
                iso(body.end_at), body.purpose, 'pending', iso(now())))
            replace_items(cx, cur.lastrowid, body.equipment_ids)
            event(cx, cur.lastrowid, x_actor_id, 'created')
            if idempotency_key:
                cx.execute('INSERT INTO booking_keys VALUES (?,?,?,?)', (x_actor_id,idempotency_key,digest,cur.lastrowid))
            return booking_dict(cx, cx.execute('SELECT * FROM bookings WHERE id=?', (cur.lastrowid,)).fetchone())

    @app.get('/bookings', tags=['Bookings'], response_model=list[BookingOut],
             summary='Получить список заявок (свои или все для администратора)')
    def list_bookings(x_actor_id: str = Header(..., alias='X-Actor-Id')):
        with db() as cx:
            a = actor(cx, x_actor_id)
            if a['role']=='admin':
                rows = cx.execute('SELECT * FROM bookings ORDER BY id DESC').fetchall()
            else:
                rows = cx.execute('SELECT * FROM bookings WHERE student_id=? ORDER BY id DESC', (x_actor_id,)).fetchall()
            return [booking_dict(cx, r) for r in rows]

    @app.get('/bookings/{booking_id}', tags=['Bookings'], response_model=BookingOut,
             summary='Просмотреть заявку')
    def booking_detail(booking_id: int, x_actor_id: str = Header(..., alias='X-Actor-Id')):
        with db() as cx:
            return booking_dict(cx, get_booking(cx, booking_id, x_actor_id))

    @app.patch('/bookings/{booking_id}', tags=['Bookings'], response_model=BookingOut,
               summary='Исправить ожидающую уточнения заявку')
    def update_booking(booking_id: int, body: BookingUpdate,
                       x_actor_id: str = Header(..., alias='X-Actor-Id')):
        with db(write=True) as cx:
            actor(cx, x_actor_id, 'student')
            r = get_booking(cx, booking_id, x_actor_id)
            if r['status'] not in ('pending','needs_info'):
                raise HTTPException(409, 'Изменение возможно только до решения администратора')
            if body.start_at < now():
                raise HTTPException(422, 'Нельзя забронировать прошедший период')
            previous_items = item_ids(cx, booking_id)
            selected = body.equipment_ids if body.equipment_ids is not None else previous_items
            check_student_limits(cx, x_actor_id, booking_id)
            check_items(cx, selected, iso(body.start_at), iso(body.end_at), booking_id)
            cx.execute('''UPDATE bookings SET equipment_id=?,start_at=?,end_at=?,purpose=?,status='pending',review_comment=NULL
                WHERE id=?''', (selected[0], iso(body.start_at), iso(body.end_at), body.purpose, booking_id))
            replace_items(cx, booking_id, selected)
            note = None
            if selected != previous_items:
                def codes(ids):
                    return ', '.join(cx.execute('SELECT inventory_code FROM equipment WHERE id=?', (item_id,)).fetchone()[0]
                                     for item_id in ids)
                note = f'Состав: {codes(previous_items)} → {codes(selected)}'
            event(cx, booking_id, x_actor_id, 'updated', note)
            return booking_dict(cx, cx.execute('SELECT * FROM bookings WHERE id=?', (booking_id,)).fetchone())

    @app.post('/bookings/{booking_id}/cancel', tags=['Bookings'], response_model=BookingOut,
              summary='Отменить заявку до выдачи')
    def cancel_booking(booking_id: int, x_actor_id: str = Header(..., alias='X-Actor-Id')):
        with db(write=True) as cx:
            actor(cx, x_actor_id, 'student')
            r = get_booking(cx, booking_id, x_actor_id)
            if r['status'] not in ('pending', 'needs_info', 'approved'):
                raise HTTPException(409, 'Отмена возможна только до выдачи')
            cx.execute("UPDATE bookings SET status='cancelled' WHERE id=?", (booking_id,))
            event(cx, booking_id, x_actor_id, 'cancelled')
            return booking_dict(cx, cx.execute('SELECT * FROM bookings WHERE id=?', (booking_id,)).fetchone())

    @app.post('/bookings/{booking_id}/decision', tags=['Administration'], response_model=BookingOut,
              summary='Рассмотреть заявку')
    def decide(booking_id: int, body: DecisionRequest,
               x_actor_id: str = Header(..., alias='X-Actor-Id')):
        with db(write=True) as cx:
            actor(cx, x_actor_id, 'admin')
            r = get_booking(cx, booking_id, x_actor_id)
            if r['status'] not in ('pending','needs_info'):
                raise HTTPException(409, 'Заявка уже обработана')
            if body.decision=='needs_info' and not body.comment:
                raise HTTPException(422, 'Нужно указать, что уточнить')
            if body.decision=='approve':
                if r['status']!='pending':
                    raise HTTPException(409, 'Сначала дождитесь исправления заявки студентом')
                if datetime.fromisoformat(r['end_at']) <= now():
                    raise HTTPException(409, 'Период заявки уже закончился')
                check_items(cx, item_ids(cx, booking_id), r['start_at'], r['end_at'], booking_id)
            new_status = {'approve':'approved','reject':'rejected', 'needs_info':'needs_info'}[body.decision]
            cx.execute('UPDATE bookings SET status=?,review_comment=? WHERE id=?',
                       (new_status, body.comment, booking_id))
            event(cx, booking_id, x_actor_id, body.decision, body.comment)
            return booking_dict(cx, cx.execute('SELECT * FROM bookings WHERE id=?', (booking_id,)).fetchone())

    @app.post('/bookings/{booking_id}/issue', tags=['Administration'], response_model=BookingOut,
              summary='Зафиксировать выдачу техники')
    def issue(booking_id: int, x_actor_id: str = Header(..., alias='X-Actor-Id')):
        with db(write=True) as cx:
            actor(cx, x_actor_id, 'admin')
            r = get_booking(cx, booking_id, x_actor_id)
            if r['status']!='approved':
                raise HTTPException(409, 'Выдать можно только подтвержденную заявку')
            if datetime.fromisoformat(r['start_at']) > now()+timedelta(minutes=15):
                raise HTTPException(409, 'Выдача доступна за 15 минут до начала бронирования')
            selected = item_ids(cx, booking_id)
            check_items(cx, selected)
            if datetime.fromisoformat(r['end_at']) <= now():
                raise HTTPException(409, 'Срок заявки истёк. Создайте новую заявку')
            for equipment_id in selected:
                other_issue = cx.execute('''SELECT 1 FROM bookings b JOIN booking_equipment i ON i.booking_id=b.id
                    WHERE i.equipment_id=? AND b.id!=? AND b.status IN ('issued','overdue')
                    AND b.returned_at IS NULL''', (equipment_id, booking_id)).fetchone()
                if other_issue:
                    raise HTTPException(409, 'Сначала зафиксируйте возврат предыдущей выдачи')
            cx.execute("UPDATE bookings SET status='issued',issued_at=? WHERE id=?", (iso(now()), booking_id))
            event(cx, booking_id, x_actor_id, 'issued')
            return booking_dict(cx, cx.execute('SELECT * FROM bookings WHERE id=?', (booking_id,)).fetchone())

    @app.post('/bookings/{booking_id}/return', tags=['Administration'], response_model=BookingOut,
              summary='Зафиксировать возврат и состояние техники')
    def return_equipment(booking_id: int, body: ReturnRequest,
                         x_actor_id: str = Header(..., alias='X-Actor-Id')):
        with db(write=True) as cx:
            actor(cx, x_actor_id, 'admin')
            r = get_booking(cx, booking_id, x_actor_id)
            if r['status'] not in ('issued', 'overdue'):
                raise HTTPException(409, 'Нельзя вернуть невыданную или уже возвращенную технику')
            selected = item_ids(cx, booking_id)
            damaged = (body.damaged_equipment_ids if body.damaged_equipment_ids is not None else selected) if body.condition == 'damaged' else []
            if not set(damaged).issubset(selected):
                raise HTTPException(422, 'Повреждённая единица должна входить в эту заявку')
            cx.execute("""UPDATE bookings SET status='returned',return_condition=?,returned_at=? WHERE id=?""",
                       (body.condition, iso(now()), booking_id))
            for equipment_id in selected:
                condition = 'damaged' if equipment_id in damaged else 'good'
                cx.execute('UPDATE booking_equipment SET return_condition=? WHERE booking_id=? AND equipment_id=?',
                           (condition, booking_id, equipment_id))
            cx.executemany("UPDATE equipment SET condition='maintenance' WHERE id=?", [(equipment_id,) for equipment_id in damaged])
            damaged_codes = [cx.execute('SELECT inventory_code FROM equipment WHERE id=?', (equipment_id,)).fetchone()[0]
                             for equipment_id in damaged]
            event(cx, booking_id, x_actor_id, 'returned',
                  '; '.join(part for part in (body.condition, ', '.join(damaged_codes), body.comment) if part))
            return booking_dict(cx, cx.execute('SELECT * FROM bookings WHERE id=?', (booking_id,)).fetchone())

    @app.post('/admin/jobs/overdue-check', tags=['Administration'], response_model=JobOut,
              summary='Запустить проверку просрочек вручную (имитация планировщика)')
    def overdue_check(x_actor_id: str = Header(..., alias='X-Actor-Id')):
        with db(write=True) as cx:
            actor(cx, x_actor_id, 'admin')
            rows = cx.execute('''SELECT id FROM bookings WHERE status='issued' AND end_at<=?''',
                              (iso(now()),)).fetchall()
            for r in rows:
                cx.execute("UPDATE bookings SET status='overdue' WHERE id=?", (r['id'],))
                event(cx, r['id'], 'scheduler', 'overdue', 'Просрочен срок возврата')
            checked = cx.execute("SELECT COUNT(*) AS n FROM bookings WHERE status IN ('issued','overdue')").fetchone()['n']
            return {'checked':checked, 'newly_overdue': len(rows)}

    @app.get('/admin/events', tags=['Administration'], response_model=list[EventOut],
             summary='Получить журнал операций')
    def events(x_actor_id: str = Header(..., alias='X-Actor-Id')):
        with db() as cx:
            actor(cx, x_actor_id, 'admin')
            return [dict(r) for r in cx.execute('SELECT * FROM booking_events ORDER BY id DESC').fetchall()]

    from api.extensions import install_extensions
    install_extensions(app, db, actor, get_booking, list_equipment, overdue_check)

    # Explicit common errors in generated OpenAPI and in Swagger UI.
    from fastapi.routing import APIRoute
    for route in app.routes:
        if isinstance(route, APIRoute):
            route.responses.update({
                401: {'description': 'Требуется авторизация'},
                403: {'description': 'Недостаточно прав или бизнес-ограничение'},
                404: {'description': 'Ресурс не найден или недоступен текущему пользователю'},
                409: {'description': 'Конфликт состояния или интервалов бронирования'},
            })
    return app


app = None if os.getenv('CLOUD_FUNCTIONS_MODE') == 'true' else create_app()
