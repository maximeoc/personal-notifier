"""Détection des nouveautés de liberte-financiere.net que les scripts de synchronisation ne
connaissent pas (nouveau champ, critère, tableau, code...).

Chaque script déclare ce qu'il connaît (lu ou volontairement ignoré). Tout le reste est signalé
une seule fois par email (notify_novelties).

Gère aussi l'anti-spam des emails d'anomalie (report_anomalies) et d'échec de synchronisation
(report_failure / clear_failures)."""
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import requests

from shared.notifier import send_site_novelties_email
from shared.state import load_state, save_state

log = logging.getLogger(__name__)

PREFIX = "Nouveauté du site non intégrée"
# Panne réseau ou serveur (souvent passagère) : email seulement à partir de ce nombre d'échecs sans réussite entre eux.
TRANSIENT_FAILURES_BEFORE_EMAIL = 3
# Une anomalie absente depuis ce délai est oubliée : si elle revient, elle est de nouveau signalée.
ANOMALY_FORGET_AFTER = timedelta(days=7)


def _sample(value) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 80 else text[:79] + "…"


def new_keys(label: str, items: list, known: set[str]) -> list[str]:
    """Clés des dictionnaires `items` absentes de `known`, avec un exemple de valeur."""
    samples: dict[str, object] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        for key, value in item.items():
            if key not in known and (key not in samples or samples[key] in (None, "", [], {})):
                samples[key] = value
    return [f"{PREFIX} : {label}, champ « {key} » (exemple : {_sample(value)})"
            for key, value in sorted(samples.items())]


def new_values(label: str, values, known) -> list[str]:
    """Valeurs observées absentes de `known` (code pays, thème, type de compte...)."""
    unknown = sorted({str(v) for v in values if v not in (None, "")} - {str(k) for k in known})
    return [f"{PREFIX} : {label}, valeur inconnue « {v} »" for v in unknown]


def split_novelties(issues: list[str]) -> tuple[list[str], list[str]]:
    """(anomalies, nouveautés du site)."""
    novelties = [i for i in issues if i.startswith(PREFIX)]
    return [i for i in issues if not i.startswith(PREFIX)], novelties


def _failure_kind(exc: Exception) -> tuple[str, int]:
    """(cause de la panne, nombre d'échecs à partir duquel la signaler)."""
    status = None
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        status = exc.response.status_code
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)) or (status and (status == 429 or status >= 500)):
        return "réseau", TRANSIENT_FAILURES_BEFORE_EMAIL
    if status in (401, 403):
        return "accès refusé", 1
    message = re.sub(r"\d+", "#", str(exc))  # les nombres peuvent varier d'un lancement à l'autre
    return f"{type(exc).__name__} : {message}", 1


def report_failure(state_file: Path, exc: Exception, send_email: Callable[[], bool]) -> bool:
    """Envoie l'email d'échec une seule fois par cause, jusqu'à la prochaine synchronisation réussie.

    Renvoie True si l'échec est pris en charge (email envoyé à l'instant ou auparavant, ou différé pour une panne
    passagère) : le script doit alors se terminer sans erreur, sinon GitHub envoie son propre email à chaque
    lancement. Renvoie False si l'email devait partir et n'est pas parti (`send_email` renvoie False) : le run doit
    rester en échec, et l'envoi sera retenté au prochain."""
    cause, threshold = _failure_kind(exc)
    state = load_state(state_file, {"notified": []})
    failure = state.setdefault("failures", {}).setdefault(cause, {"count": 0, "emailed": False})
    failure["count"] += 1
    handled = True
    if failure["emailed"]:
        log.warning("Panne déjà signalée (échec n°%d) : pas de nouvel email.", failure["count"])
    elif failure["count"] < threshold:
        log.warning("Échec n°%d sur %d avant signalement : pas d'email pour l'instant.", failure["count"], threshold)
    else:
        failure["emailed"] = handled = send_email()
    save_state(state_file, state)
    if handled:
        # Annotation GitHub Actions : le run est vert alors que la synchronisation a échoué.
        print(f"::warning::Synchronisation en échec ({type(exc).__name__}, échec n°{failure['count']}). "
              "Run laissé en succès pour éviter un email GitHub à chaque lancement.", flush=True)
    return handled


def clear_failures(state_file: Path) -> None:
    """À appeler après une synchronisation réussie : la prochaine panne sera de nouveau signalée."""
    state = load_state(state_file, {"notified": []})
    if state.pop("failures", None) is not None:
        save_state(state_file, state)


def _anomaly_identity(issue: str) -> str:
    return issue.split(" illisible (")[0]  # le détail technique de l'erreur peut varier d'un lancement à l'autre


def report_anomalies(state_file: Path, issues: list[str], send_email: Callable[[list[str]], bool]) -> None:
    """Envoie par email les seules anomalies pas encore signalées : une anomalie qui persiste n'est pas renvoyée.
    À appeler même sans anomalie. Elles sont mémorisées dans `state_file` seulement si l'email est parti."""
    now = datetime.now(timezone.utc)
    state = load_state(state_file, {"notified": []})
    had_memory = "anomalies" in state
    seen = {key: when for key, when in state.get("anomalies", {}).items()
            if now - datetime.fromisoformat(when) < ANOMALY_FORGET_AFTER}
    fresh = [i for i in issues if _anomaly_identity(i) not in seen]
    sent = bool(fresh) and send_email(fresh)
    if issues and not fresh:
        log.info("%d anomalie(s) déjà signalée(s) : pas de nouvel email.", len(issues))
    for issue in issues:
        key = _anomaly_identity(issue)
        if sent or key in seen:
            seen[key] = now.isoformat()
    if seen or had_memory:
        state["anomalies"] = seen
        save_state(state_file, state)


def _identity(novelty: str) -> str:
    return novelty.split(" (exemple :")[0]  # l'exemple de valeur peut varier d'un lancement à l'autre


def notify_novelties(site: str, novelties: list[str], state_file: Path, domain: str | None = None) -> None:
    """Envoie un email pour les seules nouveautés jamais signalées. Elles sont mémorisées dans
    `state_file` seulement si l'email est parti : sinon elles seront de nouveau signalées."""
    state = load_state(state_file, {"notified": []})
    notified = set(state["notified"])
    fresh = [n for n in novelties if _identity(n) not in notified]
    if not fresh:
        log.info("Aucune nouvelle nouveauté du site à signaler (%d déjà signalée(s)).", len(novelties))
        return
    sent = send_site_novelties_email(site, fresh, domain) if domain else send_site_novelties_email(site, fresh)
    if sent:
        state["notified"] = sorted(notified | {_identity(n) for n in fresh})
        save_state(state_file, state)
