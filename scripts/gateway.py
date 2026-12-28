"""Подставляет идентификаторы ресурсов в шаблон API Gateway."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    source = (ROOT/'deploy/gateway-serverless.yaml').read_text(encoding='utf-8')
    for key,label in (('FUNCTION_ID','функции cavt-app'),
                      ('INVOKER_SERVICE_ACCOUNT_ID','аккаунта cavt-invoker')):
        value = input(f'ID {label}: ').strip()
        if not re.fullmatch(r'[a-z0-9]{15,40}',value):
            raise SystemExit('Нужен идентификатор ресурса. Проверьте значение.')
        source = source.replace('__'+key+'__',value)
    (ROOT/'dist').mkdir(exist_ok=True)
    (ROOT/'dist/gateway.yaml').write_text(source,encoding='utf-8')
    print('Скопируйте весь текст dist/gateway.yaml в спецификацию шлюза.')


if __name__ == '__main__':
    main()
