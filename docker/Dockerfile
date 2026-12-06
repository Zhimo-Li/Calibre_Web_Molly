FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

# Install system dependencies + calibre (for /usr/bin/ebook-convert format conversion)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libmagic1 \
    libmagickwand-dev \
    calibre \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY calibre-web/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY calibre-web /app/calibre-web
COPY scripts /app/scripts

WORKDIR /app/calibre-web

EXPOSE 8083

CMD ["python", "cps.py", "-p", "/config/app.db", "-g", "/config/gdrive.db"]
