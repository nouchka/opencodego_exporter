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

## L'exporteur n'écoute qu'en IPv4 (0.0.0.0:8080) : « localhost » résout ::1 en
## premier dans l'image et le healthcheck échouerait, d'où 127.0.0.1.
# hadolint ignore=DL3025
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD wget -q -T 2 --spider http://127.0.0.1:8080/metrics || exit 1

CMD ["python", "/app/exporter.py"]
