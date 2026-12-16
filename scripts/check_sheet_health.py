"""Contrôle l'onglet « durée » du Google Sheet et alerte par e-mail en cas d'anomalie (règles : shared/sheet_health.py).

    python -m scripts.check_sheet_health [--no-email] [--context "d'où le contrôle est lancé"]

Lecture seule. Code de sortie : 0 = onglet sain, 1 = anomalies, 2 = contrôle impossible (lecture échouée...).
Lancé à la fin du workflow « Diversification Reports » (job sheet_health) et des scripts locaux
(run_local_sessions.sh, run_manual_platform.*). Pour les mêmes anomalies, l'e-mail ne repart qu'au plus une fois par
24 h : l'état est dans diversification/sheet_health_state.json, gardé en cache entre deux runs GitHub. Sans
configuration SMTP (cas des machines locales, dont le .env n'a pas SMTP_*), le rapport s'affiche seulement.
"""

from __future__ import annotations

import argparse
import logging
import os
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()  # avant les imports de shared/ : google_sheet et notifier lisent l'environnement à l'import

from gspread.utils import ValueRenderOption  # noqa: E402

from shared import google_sheet as gsh  # noqa: E402
from shared import sheet_health  # noqa: E402
from shared.notifier import _send_plain_email  # noqa: E402
from shared.state import load_state, save_state  # noqa: E402

log = logging.getLogger("sheet_health")

STATE_FILE = Path(__file__).resolve().parent.parent / "diversification" / "sheet_health_state.json"
EMPTY_STATE = {"signature": None, "last_sent": None}
BAR = "=" * 78


def read_duration_tab() -> tuple:
    """(valeurs affichées, valeurs brutes) de l'onglet « durée »."""
    worksheet = gsh.get_worksheet_by_name(gsh.DURATION_SHEET_NAME)
    text = gsh._call_with_retry(worksheet.get_all_values)
    values = gsh._call_with_retry(worksheet.get_all_values, value_render_option=ValueRenderOption.unformatted)
    return text, values


def describe_context(context: str | None) -> str:
    """Où tourne le contrôle : lien vers le run GitHub, sinon le nom de la machine."""
    run_id = os.environ.get("GITHUB_RUN_ID")
    if run_id:
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
        url = f"{server}/{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/{run_id}"
        return f"{context or 'GitHub Actions'} - {url}"
    return context or f"machine {socket.gethostname()}"


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description="Contrôle de l'onglet « durée » du Google Sheet.")
    parser.add_argument("--no-email", action="store_true", help="afficher le rapport sans envoyer d'e-mail")
    parser.add_argument("--context", help="d'où le contrôle est lancé (repris dans l'e-mail)")
    args = parser.parse_args(argv)
    context = describe_context(args.context)

    try:
        problems = sheet_health.check_duration_grid(*read_duration_tab())
        status = 1 if problems else 0
    except Exception as exc:  # lecture impossible : à signaler aussi, sinon un contrôle cassé passerait inaperçu
        log.exception("Contrôle de l'onglet « durée » impossible.")
        problems = [sheet_health.Problem("onglet « durée »", f"contrôle impossible : {type(exc).__name__}: {exc}")]
        status = 2

    state = load_state(STATE_FILE, EMPTY_STATE)
    send, sent_state = sheet_health.alert_decision(state, problems, datetime.now(timezone.utc))
    if not problems:
        print("Contrôle de l'onglet « durée » : aucune anomalie.")
        save_state(STATE_FILE, sent_state)
        return 0

    print(BAR)
    print(f"ANOMALIES DANS L'ONGLET « DURÉE » DU GOOGLE SHEET ({len(problems)})")
    print(BAR)
    for problem in problems:
        print(f"- {problem}")
    print(BAR)

    if not send:
        print("Mêmes anomalies que lors de la dernière alerte, il y a moins de 24 h : pas de nouvel e-mail.")
    elif args.no_email:
        print("--no-email : pas d'e-mail envoyé.")
    elif _send_plain_email(*sheet_health.format_alert(problems, context), "Sheet health"):
        print("Alerte envoyée par e-mail.")
        state = sent_state
    else:
        print("E-mail NON envoyé (configuration SMTP absente ou refusée) : lis le rapport ci-dessus.")
    save_state(STATE_FILE, state)
    return status


if __name__ == "__main__":
    sys.exit(main())
