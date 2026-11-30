# Образ с предустановленными браузерами Playwright той же версии, что в requirements.txt
FROM mcr.microsoft.com/playwright/python:v1.57.0-noble

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/app/data \
    HEADLESS=true \
    PORT=9090 \
    TZ=Europe/Moscow

WORKDIR /app

# xvfb — чтобы при необходимости запускать браузер в «видимом» режиме внутри контейнера
RUN apt-get update \
    && apt-get install -y --no-install-recommends xvfb xauth \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && mkdir -p /app/data

EXPOSE 9090
ENTRYPOINT ["/entrypoint.sh"]
