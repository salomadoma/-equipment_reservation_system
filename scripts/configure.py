"""Локально создаёт .env. Токен вводится без отображения и не попадает в Git."""
import getpass
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

if __name__ == '__main__':
    path = ROOT / '.env'
    if path.exists():
        raise SystemExit('.env уже существует. Измените его в VS Code, сохранив текущие секреты.')
    token = getpass.getpass('Токен нового бота из BotFather, Enter — настроить позже: ').strip()
    if token and (':' not in token or not token.split(':')[0].isdigit()):
        raise SystemExit('Токен должен включать числовую часть, двоеточие и секретную часть.')
    password = secrets.token_urlsafe(18)
    text = (ROOT / '.env.example').read_text(encoding='utf-8')
    text = text.replace('DEMO_ACCESS_KEY=\n', f'DEMO_ACCESS_KEY={password}\n')
    text = text.replace('BOT_API_KEY=\n', f'BOT_API_KEY={secrets.token_urlsafe(32)}\n')
    text = text.replace('TELEGRAM_BOT_TOKEN=\n', f'TELEGRAM_BOT_TOKEN={token}\n')
    path.write_text(text, encoding='utf-8')
    print('Настройки записаны в .env. Пароль стенда виден в поле DEMO_ACCESS_KEY этого файла.')
