#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

if [[ ! -f .env ]]; then
    printf '%s\n' 'Создайте .env по .env.example и заполните настройки.'
    exit 1
fi

docker compose -f compose.yaml -f compose.production.yaml --profile telegram up -d --build --wait
docker compose -f compose.yaml -f compose.production.yaml --profile telegram ps
