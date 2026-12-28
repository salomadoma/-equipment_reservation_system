# Запуск и сборка на macOS

Откройте корневую папку проекта в VS Code. В терминале:

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
python3 -m scripts.check_cloud
python3 scripts/build_cloud.py
```

Архив для Cloud Functions находится в dist/cavt-functions.zip. Для уже работающего сервиса сохраняйте его переменные, аккаунт и таблицу YDB.

Полная инструкция: docs/deploy-serverless.md. Обновление комплектов: docs/update-equipment-sets.md.
Локальный запуск: README.md. Настройка нового аккаунта: scripts/configure_cloud.py, scripts/gateway.py, scripts/setup_webhook.py.
Секреты не включаются в Git и архивы.
