"""Подготовить локальные настройки для переноса в Cloud Functions."""
import getpass
import os
import re
import secrets
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]


def configure():
    directory = ROOT / '.secrets'
    directory.mkdir(exist_ok=True)
    output = directory / 'serverless.env'
    if output.exists():
        raise SystemExit('Настройки уже есть в .secrets/serverless.env. Отредактируйте этот файл в VS Code.')
    local = dotenv_values(ROOT / '.env')
    endpoint = input('YDB_ENDPOINT (grpcs://...:2135): ').strip()
    database = input('YDB_DATABASE (/ru-central1/...): ').strip()
    if '/?database=' in endpoint:
        endpoint, database_from_endpoint = endpoint.split('/?database=', 1)
        database = database or database_from_endpoint
    if not endpoint.startswith('grpcs://') or not database.startswith('/'):
        raise SystemExit('Проверьте адрес и путь базы на вкладке «Обзор» YDB.')
    token = getpass.getpass('Токен нового Telegram-бота: ').strip()
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]+', token):
        raise SystemExit('Нужна полная строка токена BotFather с двоеточием.')
    admins = input('Telegram ID администраторов через запятую, Enter — указать позже: ').strip()
    if admins and any(not part.strip().isdigit() or int(part.strip()) <= 0 for part in admins.split(',')):
        raise SystemExit('Telegram ID должны быть положительными числами.')
    values = {
        'CLOUD_FUNCTIONS_MODE': 'true', 'STORAGE_BACKEND': 'ydb',
        'YDB_ENDPOINT': endpoint.rstrip('/'), 'YDB_DATABASE': database, 'YDB_TABLE': 'cavt_records',
        'DEMO_ACCESS_KEY': local.get('DEMO_ACCESS_KEY') or secrets.token_urlsafe(24),
        'BOT_API_KEY': local.get('BOT_API_KEY') or secrets.token_urlsafe(32),
        'TELEGRAM_BOT_TOKEN': token, 'TELEGRAM_ADMIN_IDS': admins,
        'TELEGRAM_WEBHOOK_SECRET': secrets.token_urlsafe(32), 'SCHEDULER_ENABLED': 'false',
    }
    content = ''.join(f'{name}={value}\n' for name,value in values.items())
    with output.open('x', encoding='utf-8', newline='\n') as file:
        file.write(content)
    if os.name != 'nt':
        output.chmod(0o600)
    print('Настройки записаны в .secrets/serverless.env. Значения секретов в терминал не выводятся.')


if __name__ == '__main__':
    configure()
