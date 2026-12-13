## Exporteur Prometheus de l'abonnement OpenCode Go (voir README.md).
## Image : ghcr.io/nouchka/opencodego_exporter.
FROM python:3.13-alpine

## CA racine pour les appels HTTPS vers opencode.ai.
# hadolint ignore=DL3018
RUN apk add --no-cache ca-certificates

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY exporter.py ./

## Utilisateur non privilégié (aucun accès disque nécessaire).
USER 10001:10001

EXPOSE 8080

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    HTTP_TIMEOUT=15 \
    REFRESH_INTERVAL=900

CMD ["python", "/app/exporter.py"]
