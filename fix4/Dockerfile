FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 G7_DATA_DIR=/app/data G7_COOKIE_SECURE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN useradd -r -u 10001 -m app && mkdir -p /app/data && chown -R app:app /app
COPY --chown=app:app . .
USER app
EXPOSE 8080
CMD ["sh", "-c", ": \"${G7_SETUP_TOKEN:?Set G7_SETUP_TOKEN}\" && exec uvicorn server:app --host 0.0.0.0 --port \"${PORT:-8080}\" --proxy-headers --forwarded-allow-ips=\"${FORWARDED_ALLOW_IPS:-127.0.0.1}\" --limit-concurrency 100 --timeout-keep-alive 15"]
