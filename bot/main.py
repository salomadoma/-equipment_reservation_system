"""Telegram-клиент. Один процесс long polling, бизнес-правила находятся в API."""
import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone

import httpx
from dotenv import load_dotenv

load_dotenv()
MOSCOW = timezone(timedelta(hours=3))
STATUS = {'pending': 'На рассмотрении', 'needs_info': 'Нужно уточнение', 'approved': 'Одобрено',
          'issued': 'Выдано', 'overdue': 'Просрочено', 'returned': 'Возвращено',
          'rejected': 'Отклонено', 'cancelled': 'Отменено'}
HELP = '''ЦАТ · Бронирование оборудования
/help — все команды
/catalog [поиск] — каталог и поиск техники
/available начало | конец — свободная техника на период
/book [код] — создание заявки по шагам
/my — мои заявки
/edit номер | начало | конец | цель — исправить заявку
/cancel номер — отменить заявку
/history номер — история действий
/profile — показать профиль
/profile студент | Камеры — сохранить тип и интересующую категорию
/recommend — подбор по профилю, избранному и истории
/favorite код — добавить в избранное
/favorites — моё избранное
/subscribe — включить уведомления
/unsubscribe — отключить уведомления

Даты по Санкт-Петербургу, UTC+3. Формат 27.12.2026 12:00.
Категория сотрудника выбирается как «сотрудник». Проверка принадлежности к ВШЭ в учебном стенде заменена демо-профилем.
Прервать создание заявки можно командой /stop.'''


def parse_date(value):
    value = value.strip()
    for pattern in ('%d.%m.%Y %H:%M', '%Y-%m-%d %H:%M'):
        try:
            return datetime.strptime(value, pattern).replace(tzinfo=MOSCOW).isoformat()
        except ValueError:
            continue
    raise ValueError('Дата должна выглядеть так — 27.12.2026 12:00')


def format_date(value):
    return datetime.fromisoformat(value).astimezone(MOSCOW).strftime('%d.%m %H:%M')


def booking_text(booking, items):
    equipment = next((item for item in items if item['id'] == booking['equipment_id']), {})
    return (f"#{booking['id']} · {equipment.get('inventory_code', '')} {equipment.get('name', '')}\n"
            f"{format_date(booking['start_at'])} → {format_date(booking['end_at'])}\n"
            f"{STATUS.get(booking['status'], booking['status'])}\n{booking['purpose']}\n"
            f"{booking.get('review_comment') or ''}")


class Bot:
    def __init__(self, client):
        self.client = client
        self.token = os.getenv('TELEGRAM_BOT_TOKEN', '')
        self.api_base = os.getenv('API_BASE_URL', 'http://127.0.0.1:8000').rstrip('/')
        self.bot_key = os.getenv('BOT_API_KEY', '')
        self.dialogs = {}

    async def telegram(self, method, **body):
        response = await self.client.post(f'https://api.telegram.org/bot{self.token}/{method}', json=body)
        result = response.json()
        if not result.get('ok'):
            raise TelegramError(result)
        return result['result']

    async def api(self, method, path, actor=None, body=None, key=None):
        headers = {'X-Bot-Key': self.bot_key}
        if actor:
            headers['X-Actor-Id'] = actor
        if key:
            headers['Idempotency-Key'] = key
        response = await self.client.request(method, self.api_base + path, json=body, headers=headers)
        if response.is_error:
            result = response.json().get('detail', 'Не удалось выполнить запрос')
            if isinstance(result, list):
                result = '\n'.join(item['msg'] for item in result)
            raise ValueError(result)
        return response.json()

    async def send(self, chat, text, **kwargs):
        # Telegram ограничивает длину сообщения. Делим по строкам.
        while text:
            end = min(len(text), 3500)
            if len(text) > 3500:
                end = text.rfind('\n', 0, end) or end
            await self.telegram('sendMessage', chat_id=chat, text=text[:end], **kwargs)
            text = text[end:].lstrip('\n')

    async def handle(self, update):
        message = update.get('message', {})
        chat = message.get('chat', {})
        if chat.get('type') != 'private' or not isinstance(message.get('text'), str):
            return
        chat_id = chat['id']
        actor = f'tg-{chat_id}'
        await self.api('POST', '/telegram/users', body={
            'chat_id': chat_id, 'display_name': (message.get('from', {}).get('first_name') or 'Участник')[:80]})
        text = message['text'].strip()
        try:
            if text.startswith('/'):
                command, _, argument = text.partition(' ')
                command = command.split('@')[0].lower()
                if command == '/stop':
                    self.dialogs.pop(chat_id, None)
                    await self.send(chat_id, 'Создание заявки прервано. /help — список команд.')
                    return
                self.dialogs.pop(chat_id, None)
                await self.command(command, argument.strip(), actor, chat_id)
            elif chat_id in self.dialogs:
                await self.booking_step(chat_id, actor, text, update['update_id'])
            else:
                await self.send(chat_id, 'Выберите команду. /help — список возможностей, /book — новая заявка.')
        except (ValueError, KeyError) as error:
            await self.send(chat_id, str(error))

    async def find_item(self, actor, value):
        items = await self.api('GET', '/equipment', actor)
        item = next((item for item in items if item['inventory_code'].lower() == value.lower() or str(item['id']) == value), None)
        if not item:
            raise ValueError('Не нашёл инвентарный код. Посмотрите /catalog, например CM3.')
        return item

    async def command(self, command, argument, actor, chat):
        if command in ('/start', '/help'):
            await self.send(chat, HELP)
        elif command in ('/catalog', '/available'):
            items = await self.api('GET', '/equipment', actor)
            if command == '/available':
                parts = argument.split('|')
                if len(parts) != 2:
                    raise ValueError('Пример /available 27.12.2026 12:00 | 27.12.2026 16:00')
                params = httpx.QueryParams({'start_at': parse_date(parts[0]), 'end_at': parse_date(parts[1])})
                items = await self.api('GET', '/equipment?' + str(params), actor)
                items = [item for item in items if item['available_for_period']]
            else:
                items = [item for item in items if argument.lower() in (item['name'] + ' ' + item['category'] + ' ' + item['inventory_code']).lower()]
            lines = [f"{item['inventory_code']} · {item['name']} · {'обслуживание' if item['condition'] != 'ready' else 'доступно' if item['available_now'] else 'занято'}" for item in items]
            await self.send(chat, '\n'.join(lines) or 'По этим условиям свободной техники нет.')
        elif command == '/book':
            self.dialogs[chat] = {'step': 'equipment'}
            if argument:
                await self.booking_step(chat, actor, argument, 0)
            else:
                await self.send(chat, 'Введите инвентарный код техники, например CM3. Коды доступны через /catalog.')
        elif command == '/my':
            items = await self.api('GET', '/equipment', actor)
            bookings = await self.api('GET', '/bookings', actor)
            await self.send(chat, '\n\n'.join(booking_text(booking, items) for booking in bookings[:15]) or 'У вас пока нет заявок. /book — создать первую.')
        elif command == '/edit':
            parts = [part.strip() for part in argument.split('|')]
            if len(parts) != 4 or not parts[0].isdigit():
                raise ValueError('Пример /edit 1 | 27.12.2026 12:00 | 27.12.2026 16:00 | Съёмка учебного фильма')
            await self.api('PATCH', f'/bookings/{int(parts[0])}', actor, {'start_at': parse_date(parts[1]), 'end_at': parse_date(parts[2]), 'purpose': parts[3]})
            await self.send(chat, 'Заявка исправлена и отправлена на повторное рассмотрение.')
        elif command in ('/cancel', '/history'):
            if not argument.isdigit():
                raise ValueError(f'После {command} укажите номер заявки, например {command} 1')
            if command == '/cancel':
                await self.api('POST', f'/bookings/{int(argument)}/cancel', actor)
                await self.send(chat, 'Заявка отменена, период освобождён.')
            else:
                events = await self.api('GET', f'/bookings/{int(argument)}/history', actor)
                await self.send(chat, '\n'.join(f"{format_date(item['at'])} · {item['action']} {item['note'] or ''}" for item in events))
        elif command in ('/profile', '/subscribe', '/unsubscribe'):
            profile = await self.api('GET', '/profile', actor)
            if argument or command != '/profile':
                parts = [part.strip() for part in argument.split('|')]
                kind = profile['user_type']
                category = profile['preferred_category']
                if command == '/profile':
                    if len(parts) != 2 or parts[0].lower() not in ('студент', 'сотрудник'):
                        raise ValueError('Пример /profile студент | Камеры. Категории можно посмотреть в веб-каталоге.')
                    kind = 'staff' if parts[0].lower() == 'сотрудник' else 'student'
                    category = parts[1]
                subscribed = profile['subscribed'] if command == '/profile' else command == '/subscribe'
                profile = await self.api('PATCH', '/profile', actor, {'user_type': kind, 'preferred_category': category, 'subscribed': bool(subscribed)})
            await self.send(chat, f"Профиль · {'сотрудник' if profile['user_type'] == 'staff' else 'студент'}\nИнтерес · {profile['preferred_category'] or 'все категории'}\nУведомления · {'включены' if profile['subscribed'] else 'отключены'}")
        elif command in ('/recommend', '/favorites'):
            items = await self.api('GET', '/recommendations' if command == '/recommend' else '/favorites', actor)
            await self.send(chat, '\n'.join(f"{item['inventory_code']} · {item['name']} {item.get('reason', '')}" for item in items) or 'Список пока пуст. /favorite CM3 — добавить технику.')
        elif command == '/favorite':
            item = await self.find_item(actor, argument)
            await self.api('PUT', f"/favorites/{item['id']}", actor)
            await self.send(chat, f"{item['inventory_code']} добавлен в избранное. /favorites — весь список.")
        else:
            await self.send(chat, 'Неизвестная команда. /help — список доступных команд.')

    async def booking_step(self, chat, actor, text, update_id):
        dialog = self.dialogs[chat]
        step = dialog['step']
        if step == 'equipment':
            item = await self.find_item(actor, text.strip())
            if item['condition'] != 'ready':
                raise ValueError('Оборудование на обслуживании. Выберите другой код.')
            dialog.update(equipment_id=item['id'], step='start_at')
            await self.send(chat, f"{item['name']}\nКогда заберёте? Например 27.12.2026 12:00")
        elif step == 'start_at':
            date = parse_date(text)
            if datetime.fromisoformat(date) <= datetime.now(MOSCOW):
                raise ValueError('Выберите будущее время начала.')
            dialog.update(start_at=date, step='end_at')
            await self.send(chat, 'Когда вернёте? Введите дату и время в том же формате.')
        elif step == 'end_at':
            date = parse_date(text)
            if datetime.fromisoformat(date) <= datetime.fromisoformat(dialog['start_at']):
                raise ValueError('Возврат должен быть позже начала. Введите другую дату возврата.')
            dialog.update(end_at=date, step='purpose')
            await self.send(chat, 'Для чего нужна техника? Опишите цель, от 5 до 300 символов.')
        else:
            payload = {key: dialog[key] for key in ('equipment_id','start_at','end_at')}
            payload['purpose'] = text
            booking = await self.api('POST', '/bookings', actor, payload, f'tg-update-{update_id}')
            self.dialogs.pop(chat, None)
            await self.send(chat, f"Заявка #{booking['id']} создана. Администратор увидит её в панели. /my — статус заявки.")

    async def notify(self):
        while True:
            try:
                notification = await self.api('POST', '/telegram/notifications/claim')
                if notification:
                    ack = {'delivered': True}
                    try:
                        await self.send(notification['telegram_chat_id'], notification['text'])
                    except TelegramError as error:
                        ack = {'delivered': False, 'permanent': error.code in (400,403), 'retry_after': error.retry_after}
                    except httpx.HTTPError:
                        ack = {'delivered': False, 'retry_after': 60}
                    await self.api('POST', f"/telegram/notifications/{notification['id']}/ack", body=ack)
            except (httpx.HTTPError, ValueError):
                logging.warning('Доставка уведомлений временно недоступна, повтор через 3 секунды')
            await asyncio.sleep(3)

    async def run(self):
        if not self.token or not self.bot_key:
            raise SystemExit('Заполните TELEGRAM_BOT_TOKEN и BOT_API_KEY в .env. Инструкция в README.md.')
        # При существующем webhook прекращаем запуск, чтобы не менять другого бота.
        info = await self.telegram('getWebhookInfo')
        if info.get('url'):
            raise SystemExit('У бота настроен webhook. Используйте отдельного бота или снимите webhook по инструкции README.')
        me = await self.telegram('getMe')
        logging.info('Запущен @%s', me.get('username'))
        commands = await self.api('GET', '/commands')
        await self.telegram('setMyCommands', commands=[{'command': row['command'][1:], 'description': row['description']} for row in commands])
        offset = (await self.api('GET', '/telegram/offset'))['offset']
        delivery = asyncio.create_task(self.notify())
        try:
            while True:
                try:
                    updates = await self.telegram('getUpdates', offset=offset, timeout=25, allowed_updates=['message'])
                    for update in updates:
                        try:
                            await self.handle(update)
                        except (httpx.HTTPError, TelegramError, ValueError):
                            logging.warning('Не удалось обработать сообщение. Повторите команду в Telegram.')
                        offset = update['update_id'] + 1
                        await self.api('PUT', f'/telegram/offset/{offset}')
                except (httpx.HTTPError, TelegramError, ValueError):
                    logging.warning('Соединение временно недоступно. Повтор через 5 секунд.')
                    await asyncio.sleep(5)
        finally:
            delivery.cancel()
            try:
                await delivery
            except asyncio.CancelledError:
                pass


class TelegramError(Exception):
    def __init__(self, result):
        self.code = result.get('error_code', 500)
        self.retry_after = max(1, min(86400, int(result.get('parameters', {}).get('retry_after', 30))))
        super().__init__(f'Telegram API вернул код {self.code}')


async def main():
    async with httpx.AsyncClient(timeout=40) as client:
        await Bot(client).run()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    logging.getLogger('httpx').setLevel(logging.WARNING)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except (httpx.HTTPError, TelegramError):
        raise SystemExit('Не удалось подключиться к Telegram. Проверьте токен и доступ к api.telegram.org.') from None
