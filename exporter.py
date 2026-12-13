#!/usr/bin/env python3
"""Exporteur Prometheus de l'abonnement OpenCode Go.

Trois endpoints non documentés d'opencode.ai sont interrogés à intervalle
régulier (``REFRESH_INTERVAL``) ; les valeurs sont mises en cache en mémoire.
Un scrape Prometheus lit donc le cache et ne déclenche aucun appel réseau.

Un échec d'appel ne casse jamais le scrape : la dernière valeur connue est
conservée et ``opencode_go_up{endpoint=…}`` passe à 0 pour l'endpoint fautif.
Une série jamais renseignée reste absente plutôt que d'exposer un faux zéro
(un ``opencode_go_credits_usd 0`` laissé par une clé invalide déclencherait de
fausses alertes).
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from prometheus_client import Counter, REGISTRY, start_http_server
from prometheus_client.core import GaugeMetricFamily

LOG = logging.getLogger("opencode-go-exporter")

## 1 $ = 100 000 000 micro-cents (unité des montants renvoyés par la console).
MICRO_CENTS_PER_DOLLAR = 100_000_000

DEFAULT_BASE_URL = "https://opencode.ai"
## Le User-Agent par défaut de Python (`Python-urllib/3.x`) est refusé en 403 par
## opencode.ai : l'en-tête est donc explicite.
USER_AGENT = "opencode-go-exporter/1.0"
USAGE_PATH = "/zen/go/v1/usage"
GO_STATUS_PATH = "/console/api/go/status"
BILLING_STATUS_PATH = "/console/api/billing/status"

ENDPOINTS = ("go_usage", "console_go", "console_billing")
WINDOWS = ("5h", "weekly", "monthly")

## Chaque API nomme ses fenêtres à sa façon : on accepte toutes les variantes
## connues, la comparaison est insensible à la casse.
USAGE_WINDOW_KEYS = {
    "5h": ("rolling", "fiveHour", "five_hour", "fivehour", "5h"),
    "weekly": ("weekly", "week"),
    "monthly": ("monthly", "month"),
}
METER_WINDOW_KEYS = {
    "5h": ("fiveHour", "five_hour", "fivehour", "rolling", "5h"),
    "weekly": ("week", "weekly"),
    "monthly": ("month", "monthly"),
}

API_ERRORS = Counter(
    "opencode_go_api_errors_total",
    "Appels API en échec, par endpoint et par cause.",
    ["endpoint", "reason"],
)


def _as_float(value):
    """Convertit une valeur JSON numérique (int, float, chaîne) en float."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _first_value(mapping, keys):
    """Rend la première valeur trouvée pour une des clés (casse ignorée)."""
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        if key in mapping:
            return mapping[key]
    lowered = {str(key).lower(): value for key, value in mapping.items()}
    for key in keys:
        if key.lower() in lowered:
            return lowered[key.lower()]
    return None


def _parse_timestamp(value):
    """Convertit un ``resetsAt`` (ISO 8601, epoch s ou ms) en timestamp Unix."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
        return seconds / 1000 if seconds > 100_000_000_000 else seconds
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


class Exporter:
    """Interroge les trois API et garde la dernière valeur connue de chacune."""

    def __init__(self, api_key, base_url, timeout):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        ## None = inconnu : ni série émise, ni faux zéro.
        self.up = {endpoint: None for endpoint in ENDPOINTS}
        self.subscription_active = None
        self.credits_usd = None
        self.last_refresh = None
        self.percent = {}
        self.used_usd = {}
        self.limit_usd = {}
        self.remaining_usd = {}
        self.reset_ts = {}
        self._missing_key_logged = False

    ## ------------------------------------------------------------------ HTTP

    def _fail(self, endpoint, reason, detail=None):
        API_ERRORS.labels(endpoint=endpoint, reason=reason).inc()
        self.up[endpoint] = 0
        if reason == "unauthorized":
            LOG.error(
                "%s: 401 unauthorized — OPENCODE_API_KEY is invalid or expired", endpoint
            )
        elif reason == "entitlement":
            self.subscription_active = 0
            LOG.error(
                "%s: 403 EntitlementError — no active OpenCode Go subscription for "
                "this workspace, keeping last known values",
                endpoint,
            )
        elif reason == "rate_limited":
            LOG.warning("%s: 429 rate limited, keeping last known values", endpoint)
        elif reason == "forbidden":
            LOG.error(
                "%s: 403 forbidden — invalid key or missing Go access for this workspace",
                endpoint,
            )
        else:
            LOG.warning(
                "%s: refresh failed (%s%s), keeping last known values",
                endpoint,
                reason,
                f": {detail}" if detail else "",
            )

    def _http_reason(self, error):
        """Traduit un HTTPError en cause lisible (la clé n'est jamais lue)."""
        if error.code == 401:
            return "unauthorized"
        if error.code == 429:
            return "rate_limited"
        if error.code == 403:
            try:
                body = error.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001 - diagnostic seulement
                body = ""
            return "entitlement" if "EntitlementError" in body else "forbidden"
        return f"http_{error.code}"

    def _fetch(self, endpoint, path):
        """Appelle un endpoint et rend le JSON décodé, ou None en cas d'échec."""
        request = urllib.request.Request(
            self.base_url + path,
            headers={
                "Authorization": "Bearer " + self.api_key,
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read())
        except urllib.error.HTTPError as error:
            self._fail(endpoint, self._http_reason(error), f"HTTP {error.code}")
            return None
        except urllib.error.URLError as error:
            reason = "timeout" if isinstance(error.reason, TimeoutError) else "unreachable"
            self._fail(endpoint, reason, str(error.reason))
            return None
        except ValueError:
            ## json.JSONDecodeError est un ValueError.
            self._fail(endpoint, "invalid_json")
            return None
        except Exception as error:  # noqa: BLE001 - un scrape ne doit jamais casser
            self._fail(endpoint, "error", f"{error.__class__.__name__}: {error}")
            return None
        self.up[endpoint] = 1
        return payload

    ## -------------------------------------------------------------- Refresh

    def refresh(self):
        """Un cycle complet : les trois API, puis mise à jour du cache."""
        if not self.api_key:
            for endpoint in ENDPOINTS:
                self.up[endpoint] = 0
            if not self._missing_key_logged:
                LOG.error(
                    "OPENCODE_API_KEY is empty: no API call, opencode_go_up stays 0"
                )
                self._missing_key_logged = True
            self.last_refresh = time.time()
            return

        usage = self._fetch("go_usage", USAGE_PATH)
        console = self._fetch("console_go", GO_STATUS_PATH)
        billing = self._fetch("console_billing", BILLING_STATUS_PATH)

        usage_percent = {}
        usage_reset = {}
        if isinstance(usage, dict):
            payload = usage["usage"] if isinstance(usage.get("usage"), dict) else usage
            for window, keys in USAGE_WINDOW_KEYS.items():
                entry = _first_value(payload, keys)
                if not isinstance(entry, dict):
                    continue
                percent = _as_float(entry.get("percent"))
                if percent is not None:
                    usage_percent[window] = percent
                reset = _parse_timestamp(entry.get("resetsAt"))
                if reset is not None:
                    usage_reset[window] = reset

        console_percent = {}
        console_reset = {}
        if isinstance(console, dict):
            product = console.get("product")
            if isinstance(product, str) and product.strip():
                self.subscription_active = 1
            access = (
                console.get("access") if isinstance(console.get("access"), dict) else {}
            )
            meters = access.get("meters") if isinstance(access.get("meters"), dict) else {}
            for window, keys in METER_WINDOW_KEYS.items():
                meter = _first_value(meters, keys)
                if not isinstance(meter, dict):
                    continue
                limit_micro = _as_float(meter.get("limitMicroCents"))
                used_micro = _as_float(meter.get("usedMicroCents"))
                if limit_micro is not None:
                    self.limit_usd[window] = limit_micro / MICRO_CENTS_PER_DOLLAR
                if used_micro is not None:
                    self.used_usd[window] = used_micro / MICRO_CENTS_PER_DOLLAR
                if limit_micro is not None and used_micro is not None:
                    self.remaining_usd[window] = (
                        limit_micro - used_micro
                    ) / MICRO_CENTS_PER_DOLLAR
                percent = _as_float(meter.get("percent"))
                if percent is None and used_micro is not None and limit_micro:
                    percent = used_micro / limit_micro * 100
                if percent is not None:
                    console_percent[window] = percent
                reset = _parse_timestamp(meter.get("resetsAt"))
                if reset is not None:
                    console_reset[window] = reset

        if isinstance(billing, dict):
            available = _as_float(billing.get("availableMicroCents"))
            if available is not None:
                self.credits_usd = available / MICRO_CENTS_PER_DOLLAR

        ## Le pourcentage officiel de /zen/go/v1/usage est prioritaire ; la console
        ## ne sert que de repli quand l'API de quota n'a rien rendu.
        for window in WINDOWS:
            if window in usage_percent:
                self.percent[window] = usage_percent[window]
            elif window in console_percent:
                self.percent[window] = console_percent[window]
            if window in usage_reset:
                self.reset_ts[window] = usage_reset[window]
            elif window in console_reset:
                self.reset_ts[window] = console_reset[window]

        self.last_refresh = time.time()


class ExporterCollector:
    """Rend les séries du cache ; une valeur inconnue n'émet aucune série."""

    def __init__(self, exporter):
        self.exporter = exporter

    @staticmethod
    def _windows(name, documentation, values):
        family = GaugeMetricFamily(name, documentation, labels=["window"])
        for window in WINDOWS:
            if window in values:
                family.add_metric([window], values[window])
        return family

    def collect(self):
        exporter = self.exporter

        up = GaugeMetricFamily(
            "opencode_go_up",
            "Dernier appel API réussi (1) ou en échec (0).",
            labels=["endpoint"],
        )
        for endpoint in ENDPOINTS:
            value = exporter.up[endpoint]
            if value is not None:
                up.add_metric([endpoint], value)
        yield up

        yield self._windows(
            "opencode_go_window_used_percent",
            "Part consommée de la fenêtre de quota, en pourcentage.",
            exporter.percent,
        )
        yield self._windows(
            "opencode_go_window_used_usd",
            "Montant consommé dans la fenêtre, en dollars.",
            exporter.used_usd,
        )
        yield self._windows(
            "opencode_go_window_limit_usd",
            "Plafond de la fenêtre de quota, en dollars.",
            exporter.limit_usd,
        )
        yield self._windows(
            "opencode_go_window_remaining_usd",
            "Montant restant dans la fenêtre, en dollars.",
            exporter.remaining_usd,
        )
        yield self._windows(
            "opencode_go_window_reset_timestamp_seconds",
            "Fin de la fenêtre de quota (timestamp Unix).",
            exporter.reset_ts,
        )

        if exporter.credits_usd is not None:
            credits = GaugeMetricFamily(
                "opencode_go_credits_usd",
                "Crédits disponibles sur le compte, en dollars.",
            )
            credits.add_metric([], exporter.credits_usd)
            yield credits

        if exporter.subscription_active is not None:
            subscription = GaugeMetricFamily(
                "opencode_go_subscription_active",
                "Abonnement OpenCode Go actif (1) ou absent (0).",
            )
            subscription.add_metric([], exporter.subscription_active)
            yield subscription

        if exporter.last_refresh is not None:
            refresh = GaugeMetricFamily(
                "opencode_go_last_refresh_timestamp_seconds",
                "Fin du dernier cycle de rafraîchissement (timestamp Unix).",
            )
            refresh.add_metric([], exporter.last_refresh)
            yield refresh


def _env_duration(name, default):
    """Lit une durée en secondes, avec suffixes ``s``, ``m`` ou ``h``."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smh]?)", raw, re.IGNORECASE)
    if not match:
        LOG.warning("invalid %s=%r, using %s", name, raw, default)
        return default
    factor = {"": 1, "s": 1, "m": 60, "h": 3600}[match.group(2).lower()]
    return int(float(match.group(1)) * factor)


def _env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        LOG.warning("invalid %s=%r, using %s", name, raw, default)
        return default


def main():
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    api_key = os.environ.get("OPENCODE_API_KEY", "").strip()
    base_url = (
        os.environ.get("OPENCODE_BASE_URL", DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
    )
    port = _env_int("PORT", 8080)
    timeout = max(1, _env_int("HTTP_TIMEOUT", 15))
    refresh_interval = max(60, _env_duration("REFRESH_INTERVAL", 900))

    exporter = Exporter(api_key, base_url, timeout)
    REGISTRY.register(ExporterCollector(exporter))

    stop = threading.Event()

    def _handle_signal(signum, _frame):
        LOG.info("signal %s received: stopping", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    start_http_server(port, addr="0.0.0.0")
    LOG.info(
        "listening on :%d (metrics), refresh every %ds, timeout %ds, api %s, key %s",
        port,
        refresh_interval,
        timeout,
        base_url,
        "set" if api_key else "missing",
    )

    while not stop.is_set():
        try:
            exporter.refresh()
        except Exception:  # noqa: BLE001 - le processus ne doit jamais mourir
            LOG.exception("refresh cycle failed")
        stop.wait(refresh_interval)


if __name__ == "__main__":
    main()
