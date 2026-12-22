# Musikquiz i webbläge (v3). Byggs från repots rot:
#   docker compose -f deploy/docker-compose.yml up -d --build
# Bara Pythons standardbibliotek, så inga paket installeras.
FROM python:3.12-slim

ENV MUSIKQUIZ_DATA=/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
RUN useradd -u 10001 -M -s /usr/sbin/nologin quiz && mkdir -p /data && chown quiz /data

COPY src ./src

USER quiz
# 8080 är spelporten (publiceras). 8081 är quizmasterporten och nås bara av grinden på Compose-nätet.
EXPOSE 8080 8081
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=2)" || exit 1
CMD ["python", "src/hosted.py"]
