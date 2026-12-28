"""Проверка облачного обработчика с имитацией YDB и Telegram."""
import base64
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx


def main():
    settings = {'DEMO_ACCESS_KEY':'test','BOT_API_KEY':'test',
                'TELEGRAM_WEBHOOK_SECRET':'test','TELEGRAM_BOT_TOKEN':'123:test',
                'TELEGRAM_ADMIN_IDS':'99','SCHEDULER_ENABLED':'false'}
    previous = {key:os.environ.get(key) for key in settings}
    os.environ.update(settings)
    try:
        from bot.main import MOSCOW
        from cloud.snapshot_runtime import SnapshotRuntime
        saved = [None]
        messages = []
        def memory(change):
            saved[0],result = change(saved[0])
            return result
        def capture(req):
            messages.append(json.loads(req.content))
            return httpx.Response(200,json={'ok':True,'result':{'message_id':len(messages)}})
        with TemporaryDirectory() as directory:
            runtime = SnapshotRuntime(Path(directory)/'check.db',change=memory,
                                      telegram_transport=httpx.MockTransport(capture))
            def web(path):
                return runtime.handle(dict(path=path,httpMethod='GET',headers={
                    'X-Access-Key':'test','X-Actor-Id':'admin-1'}))
            def read(path):
                response=web(path)
                assert response['statusCode']==200
                return json.loads(base64.b64decode(response['body']))
            for path in ('/','/health','/static/app.js','/docs','/openapi.json'):
                assert web(path)['statusCode']==200
            assert len(read('/equipment'))==70
            current=datetime.now(MOSCOW)
            commands=['/start','/book CM8, LN6',
                      (current+timedelta(hours=1)).strftime('%d.%m.%Y %H:%M'),
                      (current+timedelta(hours=2)).strftime('%d.%m.%Y %H:%M'),'Запись интервью']
            def telegram(uid,text,chat=45):
                body=dict(update_id=uid,message={'chat':dict(type='private',id=chat),
                                               'from':dict(id=chat),'text':text})
                event=dict(path='/telegram',httpMethod='POST',body=json.dumps(body),
                           headers={'X-Telegram-Bot-Api-Secret-Token':'test'})
                assert runtime.handle(event)['statusCode']==200
            for uid,text in enumerate(commands):
                telegram(uid,text)
            count=len(messages)
            telegram(4,commands[-1])
            assert len(messages)==count
            bookings=read('/bookings')
            assert len(bookings)==1 and len(bookings[0]['equipment_ids'])==2
            telegram(5,'/admin',99)
            telegram(6,'/approve 1',99)
            assert read('/bookings')[0]['status']=='approved'
            event={'messages':[{'event_metadata':{
                'event_type':'yandex.cloud.events.serverless.triggers.TimerMessage'}}]}
            assert runtime.handle(event)['statusCode']==200
            assert any('Одобрена' in item.get('text','') for item in messages)
            print('Cloud simulation OK: веб, комплект, webhook, повторы, администратор, таймер.')
    finally:
        for key,value in previous.items():
            if value is None:
                os.environ.pop(key,None)
            else:
                os.environ[key]=value


if __name__ == '__main__':
    main()
