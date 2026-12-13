# opencodego_exporter

Exporteur Prometheus de l'abonnement **OpenCode Go** écrit en Python : crédits
restants, montant consommé et fenêtres de quota (5 h glissante, semaine, mois),
en pourcentage et en dollars.

Il interroge trois endpoints d'opencode.ai et expose les séries sur
`:8080/metrics`. Les endpoints ne sont pas documentés officiellement :

| Endpoint | Contenu |
|---|---|
| `GET https://opencode.ai/zen/go/v1/usage` | pourcentage officiel de chaque fenêtre (`usage.rolling`, `usage.weekly`, `usage.monthly`, `resetsAt`, `status`) |
| `GET https://opencode.ai/console/api/go/status` | `product` et montants absolus `access.meters.{fiveHour,week,month}` (`limitMicroCents`, `usedMicroCents`, `percent?`, `resetsAt`) |
| `GET https://opencode.ai/console/api/billing/status` | `availableMicroCents` (crédits restants) |

Les trois répondent `401` sans clé. `1 $ = 100 000 000` micro-cents.

L'exporteur met les réponses en cache : le cycle d'appel est piloté par
`REFRESH_INTERVAL` (15 min par défaut) et un scrape Prometheus ne déclenche
aucun appel réseau. Si un appel échoue, la dernière valeur connue est conservée
et `opencode_go_up{endpoint=…}` passe à `0` : le scrape répond toujours `200`.

Dépôts : [GitLab](https://gitlab.com/japromis/opencodego_exporter) (source) et
[GitHub](https://github.com/nouchka/opencodego_exporter) (miroir, image GHCR).
Le déploiement (service compose et job de scrape Prometheus) vit dans le dépôt
`configurations`.

## Configuration

| Variable | Défaut | Description |
|---|---|---|
| `OPENCODE_API_KEY` | — | clé OpenCode du workspace (obligatoire), injectée par Ansible depuis Vault |
| `PORT` | `8080` | port d'écoute de `/metrics` |
| `REFRESH_INTERVAL` | `900` | intervalle entre deux cycles d'appel ; secondes ou `15m` / `1h`, minimum 60 s |
| `HTTP_TIMEOUT` | `15` | timeout des appels, en secondes |
| `OPENCODE_BASE_URL` | `https://opencode.ai` | base des trois endpoints, à ne changer que pour tester |
| `LOG_LEVEL` | `INFO` | niveau de log |

La clé n'est jamais journalisée ni exposée en métrique ou en label.

## Métriques

| Métrique | Type | Description |
|---|---|---|
| `opencode_go_up{endpoint}` | gauge | dernier appel réussi (1) ou en échec (0) ; `endpoint` = `go_usage`, `console_go`, `console_billing` |
| `opencode_go_api_errors_total{endpoint,reason}` | counter | appels en échec (`unauthorized`, `entitlement`, `rate_limited`, `timeout`, `unreachable`, `invalid_json`, `http_<code>`) |
| `opencode_go_subscription_active` | gauge | abonnement Go actif (1) ou absent (0, sur `403 EntitlementError`) ; absente tant que l'état est inconnu |
| `opencode_go_window_used_percent{window}` | gauge | part consommée de la fenêtre ; pourcentage officiel de `/zen/go/v1/usage`, repli sur la console |
| `opencode_go_window_used_usd{window}` | gauge | montant consommé dans la fenêtre |
| `opencode_go_window_limit_usd{window}` | gauge | plafond de la fenêtre |
| `opencode_go_window_remaining_usd{window}` | gauge | montant restant dans la fenêtre |
| `opencode_go_window_reset_timestamp_seconds{window}` | gauge | fin de la fenêtre (timestamp Unix) |
| `opencode_go_credits_usd` | gauge | crédits disponibles sur le compte |
| `opencode_go_last_refresh_timestamp_seconds` | gauge | fin du dernier cycle de rafraîchissement |

`window` vaut `5h`, `weekly` ou `monthly`. Aucun label ne contient la clé, un
identifiant de compte ou une adresse.

## Run with Docker

```bash
# Image publiée par la GitHub Action (multi-arch amd64/arm64)
docker run -d \
  --name opencodego_exporter \
  -e OPENCODE_API_KEY=sk-xxxxxxxxxxxx \
  -p 9951:8080 \
  -e REFRESH_INTERVAL=900 \
  ghcr.io/nouchka/opencodego_exporter:latest
```

Ou en local, avec `docker compose up -d` (le `docker-compose.yml` du dépôt).
Le service compose s'appelle `opencodego-exporter` et le conteneur
`exporter-opencodego` :

```bash
docker compose up -d
docker inspect -f '{{.State.Health.Status}}' exporter-opencodego
```

```bash
# Build local
docker build -t opencodego_exporter .

# Test local (la clé reste en variable d'environnement, jamais dans un fichier)
docker run --rm -p 9951:8080 -e OPENCODE_API_KEY="$OPENCODE_API_KEY" opencodego_exporter
curl -s localhost:9951/metrics | grep opencode_go_
```

### Healthcheck

L'image embarque un healthcheck Docker :

```dockerfile
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD wget -q -T 2 --spider http://127.0.0.1:8080/metrics || exit 1
```

`docker inspect -f '{{.State.Health.Status}}' exporter-opencodego` doit
afficher `healthy` (ou `opencodego_exporter` pour l'exemple `docker run`
ci-dessus). Le `docker-compose.yml` du dépôt reprend la même commande.

Deux pièges pour qui écrit son propre healthcheck :

- l'image `python:3.13-alpine` n'a que le `wget` de BusyBox : il refuse les
  options longues de GNU wget (`--quiet`, `--tries`, `--timeout`) et n'accepte
  que `-q` et `-T <secondes>` ;
- l'exporteur n'écoute **qu'en IPv4** (`0.0.0.0:8080`). Dans l'image,
  `localhost` résout `::1` en premier : un healthcheck sur
  `http://localhost:8080/metrics` échoue en « Connection refused » et le
  conteneur passe `unhealthy`. Utilisez `127.0.0.1`.

## Run locally

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

export OPENCODE_API_KEY=sk-xxxxxxxxxxxx
export PORT=8080
python3 exporter.py
curl -s localhost:8080/metrics | grep opencode_go_
```

## Limites

- API non officielle : le format peut changer sans préavis ; les parseurs
  tolèrent les variantes de noms de fenêtres (`rolling`/`fiveHour`, `week`/`weekly`,
  `month`/`monthly`) mais pas une refonte de structure.
- `403 EntitlementError` (pas d'abonnement Go actif) est un état valide :
  l'exporteur reste vivant, `opencode_go_up{endpoint="console_go"}` vaut `0`,
  `opencode_go_subscription_active` vaut `0` et un message clair est journalisé.
  Une clé invalide répond `401` (série `opencode_go_api_errors_total{reason="unauthorized"}`),
  un `403` sans `EntitlementError` donne `reason="forbidden"`.
- Le `User-Agent` est positionné explicitement (`opencode-go-exporter/1.0`) : le
  `Python-urllib/3.x` par défaut est refusé en `403` par opencode.ai.
- Pas de retry : un échec attend le cycle suivant.
