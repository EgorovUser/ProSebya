#!/bin/bash
# Точка входа: при HEADLESS=false поднимает виртуальный дисплей, затем запускает веб-панель с ботом.
set -e

mkdir -p "${DATA_DIR:-/app/data}"

if [ "${HEADLESS:-true}" = "false" ]; then
  echo "HEADLESS=false — запускаю Xvfb (видимый режим браузера)"
  Xvfb :99 -screen 0 1920x1080x24 -nolisten tcp >/tmp/xvfb.log 2>&1 &
  export DISPLAY=:99
  sleep 1
fi

exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-9090}" --workers 1 --timeout-keep-alive 65
