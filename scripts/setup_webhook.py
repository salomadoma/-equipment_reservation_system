"""Подключить нового бота к опубликованному шлюзу."""
import asyncio
import re
from pathlib import Path
from urllib.parse import urlparse

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]


async def setup():
    settings = dotenv_values(ROOT / '.secrets/serverless.env')
    token = settings.get('TELEGRAM_BOT_TOKEN', '')
    secret = settings.get('TELEGRAM_WEBHOOK_SECRET', '')
    if not token or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', secret):
        raise SystemExit('Сначала выполните scripts/configure_cloud.py.')
    host = input('Служебный домен шлюза целиком с https://: ').strip()
    parsed = urlparse(host)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
        raise SystemExit('Нужен корневой HTTPS-адрес шлюза без /telegram и других путей.')
    base = host.rstrip('/')
    async with httpx.AsyncClient(timeout=30) as client:
        health = await client.get(base + '/health')
        if health.status_code != 200 or health.json().get('status') != 'ok':
            raise SystemExit('Сначала добейтесь ответа ok по адресу шлюза /health.')
        async def telegram(method, **body):
            response = await client.post(f'https://api.telegram.org/bot{token}/{method}', json=body)
            result = response.json()
            if not result.get('ok'):
                raise SystemExit(f"Telegram не принял {method}, код {result.get('error_code')}. Проверьте токен и настройки.")
            return result['result']
        me = await telegram('getMe')
        existing = await telegram('getWebhookInfo')
        url = base + '/telegram'
        if existing.get('url') and existing['url'] != url:
            raise SystemExit('У этого бота уже подключён другой webhook. Используйте отдельного нового бота.')
        await telegram('setWebhook', url=url, secret_token=secret, max_connections=1,
                       allowed_updates=['message', 'callback_query'])
        commands = (await client.get(base + '/commands')).json()
        await telegram('setMyCommands', commands=[{'command': item['command'].lstrip('/'),
                                                   'description': item['description']} for item in commands])
        info = await telegram('getWebhookInfo')
        print(f"Бот: https://t.me/{me['username']}")
        print(f"Панель: {base}/")
        print(f"Webhook: {info.get('url')}")
        print(f"Ожидают обработки: {info.get('pending_update_count', 0)}")
        print('Отправьте /start и /id своему боту, затем проверьте доставку ответа.')


if __name__ == '__main__':
    try:
        asyncio.run(setup())
    except (httpx.HTTPError, ValueError, KeyError):
        raise SystemExit('Не удалось выполнить настройку. Проверьте интернет, адрес шлюза и доступ к Telegram.') from None
