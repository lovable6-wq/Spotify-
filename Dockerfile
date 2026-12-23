FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl \
    libnss3 libatk1.0-0 libatk-bridge2.0-0 libcups2 \
    libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 \
    libxfixes3 libxrandr2 libgbm1 libasound2 \
    libpango-1.0-0 libcairo2 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && python -m playwright install chromium \
    && python -m playwright install-deps chromium || true
COPY . .
RUN mkdir -p /app/data
CMD ["bash", "-c", "if [ -f /app/bot.py ]; then exec python /app/bot.py; elif [ -f /app/Bot.py ]; then exec python /app/Bot.py; else echo 'no bot.py or Bot.py'; ls -la /app; exit 1; fi"]
