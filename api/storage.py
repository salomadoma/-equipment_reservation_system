"""Транзакции SQLite и постоянное хранение записей в YDB."""
from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path


class StorageBusy(Exception):
    """Транзакцию следует повторить целиком до отправки ответа клиенту."""


class SQLiteDatabase:
    def __init__(self, path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def __call__(self, write=False):
        cx = sqlite3.connect(self.path, timeout=15)
        cx.row_factory = sqlite3.Row
        cx.execute('PRAGMA foreign_keys=ON')
        try:
            from api.booking_items import ensure_booking_items
            ensure_booking_items(cx)
            cx.commit()
            if write:
                cx.execute('BEGIN IMMEDIATE')
            yield cx
            cx.commit()
        except BaseException:
            cx.rollback()
            raise
        finally:
            cx.close()


def dump_records(cx):
    schema = [row[0] for row in cx.execute("""SELECT sql FROM sqlite_master
        WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'
        ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END, name""")]
    records = {'!schema': json.dumps(schema, ensure_ascii=False, separators=(',', ':'))}
    for (table,) in cx.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
        columns = cx.execute(f'PRAGMA table_info("{table}")').fetchall()
        primary = [column['name'] for column in sorted(columns, key=lambda c: c['pk']) if column['pk']]
        if table == 'sqlite_sequence':
            primary = ['name']
        if not primary:
            raise RuntimeError(f'Нет первичного ключа у таблицы {table}')
        for row in cx.execute(f'SELECT * FROM "{table}"'):
            key = json.dumps([row[name] for name in primary], ensure_ascii=False, separators=(',', ':'))
            records[f'{table}:{key}'] = json.dumps(dict(row), ensure_ascii=False, separators=(',', ':'))
    return records


def restore_records(records):
    cx = sqlite3.connect(':memory:', check_same_thread=False)
    cx.row_factory = sqlite3.Row
    try:
        for statement in json.loads(records.get('!schema', '[]')):
            cx.execute(statement)
        tables = {row[0] for row in cx.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in tables:
            cx.execute(f'DELETE FROM "{table}"')
        sequences = []
        for key, value in records.items():
            if key == '!schema':
                continue
            table = key.split(':', 1)[0]
            if table not in tables:
                raise RuntimeError('Некорректная структура постоянного хранилища')
            row = json.loads(value)
            if table == 'sqlite_sequence':
                sequences.append(row)
                continue
            columns = ','.join(f'"{column}"' for column in row)
            placeholders = ','.join('?' for _ in row)
            cx.execute(f'INSERT INTO "{table}" ({columns}) VALUES ({placeholders})', list(row.values()))
        if 'sqlite_sequence' in tables:
            cx.execute('DELETE FROM sqlite_sequence')
            cx.executemany('INSERT INTO sqlite_sequence(name,seq) VALUES (:name,:seq)', sequences)
        cx.commit()
        cx.execute('PRAGMA foreign_keys=ON')
        return cx
    except BaseException:
        cx.close()
        raise


@dataclass
class UnitOfWork:
    connection: sqlite3.Connection
    savepoint: int = 0


class RecordDatabase:
    """В YDB сохраняются отдельные записи, SQL-правила исполняются в памяти.

    Чтение набора записей и запись изменений входят в одну SerializableRW
    транзакцию YDB. При конфликте обработчик повторяет весь запрос.
    """
    def __init__(self, backend):
        self.backend = backend
        self.active = ContextVar(f'cavt_unit_{id(self)}', default=None)

    @contextmanager
    def atomic(self):
        if self.active.get() is not None:
            raise RuntimeError('Вложенная внешняя транзакция')
        with self.backend.begin() as remote:
            before = remote.read()
            cx = restore_records(before)
            token = self.active.set(UnitOfWork(cx))
            try:
                yield cx
                cx.commit()
                after = dump_records(cx)
                changed = {key: value for key, value in after.items() if before.get(key) != value}
                removed = set(before) - set(after)
                remote.commit(changed, removed)
            except BaseException:
                cx.rollback()
                raise
            finally:
                self.active.reset(token)
                cx.close()

    @contextmanager
    def __call__(self, write=False):
        unit = self.active.get()
        if unit is None:
            with self.atomic() as cx:
                yield cx
            return
        unit.savepoint += 1
        name = f'operation_{unit.savepoint}'
        unit.connection.execute(f'SAVEPOINT {name}')
        try:
            yield unit.connection
            unit.connection.execute(f'RELEASE SAVEPOINT {name}')
        except BaseException:
            unit.connection.execute(f'ROLLBACK TO SAVEPOINT {name}')
            unit.connection.execute(f'RELEASE SAVEPOINT {name}')
            raise


class YdbBackend:
    def __init__(self):
        import ydb
        table = os.getenv('YDB_TABLE', 'cavt_records')
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', table):
            raise ValueError('YDB_TABLE должен содержать только латинские буквы, цифры и подчёркивания')
        endpoint = os.environ['YDB_ENDPOINT']
        database = os.environ['YDB_DATABASE']
        self.driver = ydb.Driver(endpoint=endpoint, database=database,
                                 credentials=ydb.iam.MetadataUrlCredentials())
        self.driver.wait(timeout=10, fail_fast=True)
        self.pool = ydb.SessionPool(self.driver, size=5)
        self.table = table

    @contextmanager
    def begin(self):
        import ydb
        transaction = None
        try:
            with self.pool.checkout(timeout=10) as session:
                transaction = session.transaction(ydb.SerializableReadWrite())
                remote = YdbTransaction(session, transaction, self.table)
                try:
                    yield remote
                finally:
                    if not remote.finished:
                        try:
                            transaction.rollback()
                        except (ydb.Error, RuntimeError):
                            pass
        except (ydb.Aborted, ydb.Unavailable, ydb.Overloaded, ydb.BadSession) as error:
            raise StorageBusy('Конфликт или временная недоступность YDB') from error


class YdbTransaction:
    def __init__(self, session, transaction, table):
        self.session = session
        self.transaction = transaction
        self.table = table
        self.finished = False

    def read(self):
        query = self.session.prepare(f'''DECLARE $after AS Utf8;
            SELECT record_key, payload FROM `{self.table}`
            WHERE record_key > $after ORDER BY record_key LIMIT 200;''')
        records = {}
        after = ''
        while True:
            result = self.transaction.execute(query, {'$after': after})[0]
            rows = result.rows
            for row in rows:
                records[row.record_key] = row.payload
            if len(rows) < 200:
                return records
            after = rows[-1].record_key

    def commit(self, changed, removed):
        if changed or removed:
            query = self.session.prepare(f'''
                DECLARE $rows AS List<Struct<record_key:Utf8,payload:Utf8>>;
                DECLARE $keys AS List<Utf8>;
                UPSERT INTO `{self.table}` SELECT record_key,payload FROM AS_TABLE($rows);
                DELETE FROM `{self.table}` WHERE record_key IN $keys;''')
            self.finished = True
            self.transaction.execute(query, {
                '$rows': [{'record_key': key, 'payload': value} for key, value in changed.items()],
                '$keys': sorted(removed),
            }, commit_tx=True)
        else:
            self.finished = True
            self.transaction.commit()


def database_from_settings(path):
    backend = os.getenv('STORAGE_BACKEND', 'sqlite')
    if backend == 'sqlite':
        return SQLiteDatabase(path)
    if backend == 'ydb':
        return RecordDatabase(YdbBackend())
    raise ValueError('Неизвестный STORAGE_BACKEND')
