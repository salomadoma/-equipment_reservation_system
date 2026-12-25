import pytest


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    monkeypatch.setenv('SCHEDULER_ENABLED', 'false')
    monkeypatch.setenv('DEMO_ACCESS_KEY', '')
    monkeypatch.setenv('BOT_API_KEY', 'isolated-bot-key')
    monkeypatch.setenv('TELEGRAM_ADMIN_IDS', '')
