"""Состав заявки и совместимость с заявками на одну единицу."""


def ensure_booking_items(cx):
    if not cx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bookings'").fetchone():
        return
    cx.execute('''CREATE TABLE IF NOT EXISTS booking_equipment (
        booking_id INTEGER NOT NULL REFERENCES bookings(id),
        equipment_id INTEGER NOT NULL REFERENCES equipment(id),
        position INTEGER NOT NULL DEFAULT 0,
        return_condition TEXT CHECK(return_condition IN ('good','damaged')),
        PRIMARY KEY (booking_id,equipment_id))''')
    cx.execute('CREATE INDEX IF NOT EXISTS idx_booking_equipment_item ON booking_equipment(equipment_id,booking_id)')
    cx.execute('''INSERT INTO booking_equipment(booking_id,equipment_id,position,return_condition)
        SELECT b.id,b.equipment_id,0,b.return_condition FROM bookings b
        WHERE NOT EXISTS(SELECT 1 FROM booking_equipment i WHERE i.booking_id=b.id)''')


def item_ids(cx, booking_id):
    return [row[0] for row in cx.execute('''SELECT equipment_id FROM booking_equipment
        WHERE booking_id=? ORDER BY position,equipment_id''', (booking_id,))]


def replace_items(cx, booking_id, ids):
    cx.execute('DELETE FROM booking_equipment WHERE booking_id=?', (booking_id,))
    cx.executemany('INSERT INTO booking_equipment(booking_id,equipment_id,position) VALUES (?,?,?)',
                   [(booking_id, equipment_id, position) for position,equipment_id in enumerate(ids)])


def booking_dict(cx, row):
    result = dict(row)
    result['equipment_ids'] = item_ids(cx, row['id'])
    result['damaged_equipment_ids'] = [item[0] for item in cx.execute('''
        SELECT equipment_id FROM booking_equipment WHERE booking_id=? AND return_condition='damaged'
        ORDER BY position,equipment_id''', (row['id'],))]
    return result
