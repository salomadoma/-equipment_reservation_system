"""Добавляет начальные заявки в пустую базу."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os
import sqlite3
from datetime import timedelta
from api.main import iso, now


def seed():
    path = os.getenv('MEDIALAB_DB', 'data/runtime/equipment.db')
    with sqlite3.connect(path) as cx:
        if cx.execute('SELECT COUNT(*) FROM bookings').fetchone()[0]:
            raise SystemExit('В базе уже есть заявки. Начальные записи добавляются только в пустую базу.')
        equipment_ids = [row[0] for row in cx.execute("SELECT id FROM equipment WHERE condition='ready' ORDER BY id LIMIT 10")]
        statuses = ['returned','returned','cancelled','rejected','returned','approved','needs_info','issued','pending','pending']
        for index, status in enumerate(statuses):
            recent = index >= 5
            start = now() + (timedelta(minutes=5) if recent else timedelta(days=index-7))
            end = start + timedelta(hours=2)
            created = start - timedelta(hours=3)
            owner = 'staff-1' if index in (1,5,9) else 'student-1' if index in (6,7) else 'student-2'
            issued = iso(start) if status in ('issued','returned') else None
            returned = iso(end) if status == 'returned' else None
            # Активная выдача началась 10 минут назад.
            if status == 'issued':
                start = now()-timedelta(minutes=10)
                end = now()+timedelta(minutes=50)
                issued = iso(start)
            cur = cx.execute('''INSERT INTO bookings(student_id,equipment_id,start_at,end_at,purpose,status,
                created_at,issued_at,returned_at,review_comment,return_condition) VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                (owner,equipment_ids[index],iso(start),iso(end),'Съёмка проекта',status,
                 iso(created),issued,returned,'Уточните место съёмки' if status=='needs_info' else None,
                 'good' if status=='returned' else None))
            cx.execute('INSERT INTO booking_events(booking_id,actor_id,action,at,note) VALUES (?,?,?,?,?)',
                       (cur.lastrowid,owner,'created',iso(created),None))
            if status != 'pending':
                decision = {'rejected':'reject','needs_info':'needs_info','cancelled':'cancelled'}.get(status,'approve')
                cx.execute('INSERT INTO booking_events(booking_id,actor_id,action,at,note) VALUES (?,?,?,?,?)',
                           (cur.lastrowid,'admin-1',decision,iso(created+timedelta(minutes=15+index*3)),None))
            if issued:
                cx.execute('INSERT INTO booking_events(booking_id,actor_id,action,at,note) VALUES (?,?,?,?,?)',
                           (cur.lastrowid,'admin-1','issued',issued,None))
            if returned:
                cx.execute('INSERT INTO booking_events(booking_id,actor_id,action,at,note) VALUES (?,?,?,?,?)',
                           (cur.lastrowid,'admin-1','returned',returned,'Исправно'))
    print('Добавлено 10 заявок.')


if __name__ == '__main__':
    seed()
