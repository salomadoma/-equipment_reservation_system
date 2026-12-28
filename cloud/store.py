"""Транзакции существующего облачного хранилища state-v1."""
from functools import lru_cache

import ydb


@lru_cache(maxsize=2)
def pool(endpoint, database):
    driver = ydb.Driver(endpoint=endpoint, database=database,
                        credentials=ydb.iam.MetadataUrlCredentials())
    driver.wait(timeout=8, fail_fast=True)
    return ydb.SessionPool(driver, size=2)


def transaction(endpoint, database, change):
    def run(session):
        write = session.prepare('''DECLARE $data AS Utf8;
            UPSERT INTO cavt_records(record_key,payload) VALUES ("state-v1"u,$data);''')
        with session.transaction(ydb.SerializableReadWrite()) as tx:
            rows = tx.execute('SELECT payload FROM cavt_records WHERE record_key="state-v1"u;')[0].rows
            old = rows[0].payload if rows else None
            new, result = change(old)
            if new != old:
                if len(new.encode('utf-8')) > 6_000_000:
                    raise RuntimeError('Превышен размер состояния')
                tx.execute(write, {'$data': new}, commit_tx=True)
            else:
                tx.commit()
            return result
    return pool(endpoint, database).retry_operation_sync(run, retry_settings=ydb.RetrySettings(max_retries=4))
