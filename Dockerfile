FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    libreoffice-writer fonts-noto-cjk fonts-noto-cjk-extra fonts-liberation \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 app

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
COPY templates/ templates/
COPY static/ static/

ENV PORT=10000 PYTHONUNBUFFERED=1 HOME=/home/app
USER app
EXPOSE 10000
# In-memory job state requires exactly one worker, no --preload.
CMD ["sh", "-c", "exec gunicorn app:app --bind 0.0.0.0:$PORT --timeout 300 --workers 1 --threads 8"]
