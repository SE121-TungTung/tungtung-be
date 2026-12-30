FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       libpq-dev gcc python3-dev build-essential \
    && rm -rf /var/lib/apt/lists/*


WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p /app/media/receipts /app/media/certificates

# Expose port 8000
EXPOSE 8000

ENV UVICORN_WORKERS=2

# Run command (supports optional ddtrace-run when DD_TRACE_ENABLED=true)
CMD ["sh", "-c", "if [ \"$DD_TRACE_ENABLED\" = \"true\" ] && command -v ddtrace-run >/dev/null 2>&1; then exec ddtrace-run uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers \"${UVICORN_WORKERS:-2}\" --proxy-headers --forwarded-allow-ips='*'; else exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers \"${UVICORN_WORKERS:-2}\" --proxy-headers --forwarded-allow-ips='*'; fi"]
