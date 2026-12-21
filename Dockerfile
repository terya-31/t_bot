FROM python:3.11-slim

WORKDIR /app

# Устанавливаем зависимости системы (если нужны)
RUN apt-get update && apt-get install -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

# Устанавливаем pip и зависимости
COPY requirements.txt .
RUN pip install --upgrade pip && \
    pip install https://github.com/Invest-SDK/invest-python/raw/refs/heads/master/t_tech_investments-1.51.0-py3-none-any.whl && \
    pip install python-dotenv grpcio protobuf sentry-sdk python-dateutil cachetools==5.5.2 deprecation aiohttp aiohttp-socks requests

# Копируем код приложения
COPY . .

# Запуск бота
CMD ["python", "bot.py"]
