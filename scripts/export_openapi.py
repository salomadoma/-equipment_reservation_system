import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import yaml
from api.main import app

if __name__ == '__main__':
    target = Path(__file__).resolve().parents[1] / 'api/openapi.yaml'
    target.write_text(yaml.safe_dump(app.openapi(), allow_unicode=True, sort_keys=False), encoding='utf-8')
    print('Сохранена актуальная спецификация api/openapi.yaml')
