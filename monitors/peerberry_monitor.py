"""PeerBerry "Available for investment" balance monitor.

Logs into peerberry.com via pure HTTP (login()/exchange_2fa_code() live here
- moved from diversification/peerberry_diversification.py on 2026-07-16 so
that module can import them from this one instead of the reverse, same
dependency direction as swaper/lendermarket: this monitor has no need for
shared.google_sheet, so it must not import anything from a
*_diversification.py module, which does) and fetches the "Available for
investment" balance shown on the Overview page.

Auth flow verified 2026-07-18 via a real browser network capture - NO
reCAPTCHA, NO CSRF cookie dance needed (much simpler than Lendermarket):
  1. POST https://api.peerberry.com/v1/investor/login  json=
     {"email", "password", "params": null} -> `{"tfa_is_active": true,
     "tfa_token": "<token>"}` if 2FA is enabled (or a direct
     `{"access_token": ...}` if it isn't - not observed on this account,
     tfa_is_active is always true here, so that path is untested).
  2. POST https://api.peerberry.com/v1/investor/login/2fa  json=
     {"code": <TOTP>, "tfa_token": <token from step 1>} -> `{"access_token":
     "<JWT>"}`.
  3. Every subsequent authenticated call just needs `Authorization: Bearer
     <access_token>` - this is the same JWT the real browser also stores in
     an `app_token` cookie via client-side JS, but sending it as a bearer
     header directly (as this module already did before, when reading it out
     of Playwright's cookie jar) works identically and skips the cookie
     entirely.

From an IP PeerBerry does not know (every GitHub runner) the first login step does not
return an access_token but an identifier, and PeerBerry e-mails a 6-digit code (added
2026-12-22, endpoints read from the web app's front-end bundle):
  1b. the code is read from the mailbox over IMAP (shared/email_code.py), then
      POST https://api.peerberry.com/v1/investor/login/email-code  json=
      {"code": "<6 digits>", "identifier": "<from step 1>"} -> `{"access_token",
      "refresh_token", ...}` (a TOTP step 2 may still follow, handled the same way).
  1c. Run by hand in a terminal with no IMAP access (local use), the code is typed in
      instead; the session saved afterwards (and renewed by the refresh_token) makes
      the following unattended runs need no code.
  4. The refresh_token is persisted with the session (peerberry_monitor_session_state.json,
     cached between runs) and exchanged for a new access_token when the old one expires:
     POST https://api.peerberry.com/v1/investor/refresh-token  json=
     {"access_token", "refresh_token"}. A real login (hence an e-mailed code) is only
     needed when that refresh is refused. After a failed login, no other one is attempted for
     LOGIN_FAILURE_COOLDOWN - each attempt makes PeerBerry e-mail a
     new code. Both new endpoints' request shapes come from the front-end code and have not been
     exercised against the live API yet: the first CI run is the real test.

Balance verified against the real account on 2026-07-15: the Overview page
displays "Available for investment €4.25", sourced from
`GET https://api.peerberry.com/v1/investor/overview` ->
`{"availableMoney": "4.25", "invested": "10023.10", ...}` - `availableMoney`
matched the displayed figure exactly.

Sends an email whenever the balance is >= 10 EUR, but only once per
distinct balance value (anti-spam): if the balance stays exactly the same
as the last notified value across consecutive runs, no new email is sent.
A new email IS sent as soon as the balance changes to a different value
(while still >= 10 EUR) - unlike swaper_monitor.py/lendermarket_monitor.py's
notification_gate.should_notify(), the gate here is NOT reset just because
the balance dips below 10 EUR; it only cares whether the value itself
changed. Persisted in peerberry_state.json (`last_notified_balance`).

Also speeds up/slows down its own cron-job.org schedule based on that same
10 EUR threshold, exactly like swaper_monitor.py/lendermarket_monitor.py:
30 minutes while balance < 10 EUR, 2 minutes while balance >= 10 EUR.

Required env vars:
    PEERBERRY_EMAIL, PEERBERRY_PASSWORD    -> PeerBerry account credentials
    SMTP_HOST, SMTP_USER, SMTP_PASSWORD,   -> outgoing mail server
    EMAIL_TO                               -> notification recipient
Optional:
    SMTP_PORT (default 587), EMAIL_FROM (default SMTP_USER)
    PEERBERRY_TOTP_SECRET                  -> base32 secret used to set up
                                               Google Authenticator, needed
                                               if 2FA is enabled on the account
    IMAP_HOST, IMAP_USER, IMAP_PASSWORD    -> mailbox that receives PeerBerry's e-mailed
                                               code (default: derived from SMTP_HOST /
                                               SMTP_USER / SMTP_PASSWORD, see shared/email_code.py)
    PEERBERRY_SEED_SESSION                 -> base64 session produced by
                                               scripts/peerberry_seed_session.py
                                               after a manual browser login
                                               (incl. the e-mailed confirmation
                                               code PeerBerry requires from an
                                               unknown IP, which a runner can't
                                               answer). Tried before a real login.
    CRON_JOB_API_KEY, PEERBERRY_CRON_JOB_ID -> cron-job.org schedule speed-up/
                                                slow-down (see cron_schedule.py);
                                                skipped silently if unset
"""

import base64
import json
import os
import sys
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pyotp
import requests
from dotenv import load_dotenv

load_dotenv()

from shared.notifier import send_peerberry_available_email
from shared.cron_schedule import ensure_schedule, apply_startup_jitter
from shared.email_code import fetch_latest_code, is_configured as imap_is_configured
from shared.state import load_state, save_state
from shared.session_cache import load_session_state, save_session_state

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("peerberry_monitor")

API_BASE = "https://api.peerberry.com"
LOGIN_URL = f"{API_BASE}/v1/investor/login"
TFA_URL = f"{API_BASE}/v1/investor/login/2fa"
# Read from the front-end bundle (2026-12-22): POST {"code", "identifier"} ->
# {"access_token", "refresh_token", ...}; the identifier comes from the login response.
EMAIL_CODE_URL = f"{API_BASE}/v1/investor/login/email-code"
# Same source: POST {"access_token", "refresh_token"}, what the web app does to stay logged in.
REFRESH_URL = f"{API_BASE}/v1/investor/refresh-token"
OVERVIEW_API_URL = f"{API_BASE}/v1/investor/overview"
# Substring of the From header of the e-mail carrying the confirmation code.
EMAIL_CODE_SENDER = "peerberry"
# After a failed login (code never arrived, wrong credentials...), no new login is
# attempted for this long: every attempt makes PeerBerry e-mail a new code and a loop of
# failures would flood the mailbox and could get the account flagged.
LOGIN_FAILURE_COOLDOWN = timedelta(hours=6)
CRON_SCHEDULE_STATE_FILE = Path(__file__).parent / "peerberry_cron_schedule_state.json"
STATE_FILE = Path(__file__).parent / "peerberry_state.json"
SESSION_STATE_FILE = Path(__file__).parent / "peerberry_monitor_session_state.json"

PEERBERRY_EMAIL = os.environ.get("PEERBERRY_EMAIL")
PEERBERRY_PASSWORD = os.environ.get("PEERBERRY_PASSWORD")
PEERBERRY_TOTP_SECRET = os.environ.get("PEERBERRY_TOTP_SECRET")
DEFAULT_STATE = {"last_notified_balance": None, "last_login_failure_at": None}

PEERBERRY_CRON_JOB_ID = os.environ.get("PEERBERRY_CRON_JOB_ID")

MIN_AVAILABLE_TO_NOTIFY = 10.0

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Content-Type": "application/json",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://peerberry.com/",
    "Origin": "https://peerberry.com",
    "Sec-Fetch-Site": "same-site",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
}


def _login_from_seed(session: requests.Session) -> str | None:
    """Use the token from PEERBERRY_SEED_SESSION (see scripts/peerberry_seed_session.py)
    if set and still accepted by the API. Returns None (never raises) otherwise,
    so login() falls back to a real login."""
    raw = (os.environ.get("PEERBERRY_SEED_SESSION") or "").strip()
    if not raw:
        return None
    try:
        if raw.startswith("eyJ"):
            seed = {"access_token": raw}
        else:
            seed = json.loads(base64.b64decode(raw))
        token = seed["access_token"]
    except Exception:
        log.warning("PEERBERRY_SEED_SESSION is set but unreadable - ignoring it.")
        return None

    for cookie in seed.get("cookies") or []:
        session.cookies.set(cookie["name"], cookie["value"], domain=cookie.get("domain") or "", path=cookie.get("path") or "/")
    session.headers["Authorization"] = f"Bearer {token}"
    try:
        r = session.get(OVERVIEW_API_URL, headers=_HEADERS, timeout=20)
    except requests.RequestException as exc:
        log.warning("Seed session check failed (%s) - falling back to a real login.", exc)
        session.headers.pop("Authorization", None)
        return None
    if r.status_code == 200:
        log.info("Logged in using the seeded session (PEERBERRY_SEED_SESSION).")
        return token
    log.warning("Seeded PeerBerry session rejected (status=%s, likely expired) - falling back to a real login.", r.status_code)
    session.headers.pop("Authorization", None)
    return None


def _json_or_empty(response: requests.Response) -> dict:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _otp_identifier(data: dict) -> str | None:
    """The identifier PeerBerry returns when it wants an e-mailed code (key name not
    known for sure, so any top-level string key containing "identifier" is taken)."""
    for key, value in data.items():
        if "identifier" in key.lower() and isinstance(value, str) and value:
            return value
    return None


def _post_login_step(session: requests.Session, url: str, payload: dict, what: str) -> dict:
    r = session.post(url, json=payload, headers=_HEADERS, timeout=20)
    if not r.ok:
        raise RuntimeError(f"PeerBerry rejected the {what} (status={r.status_code}): {r.text[:200]}")
    return _json_or_empty(r)


def _submit_email_code(session: requests.Session, identifier: str, not_before: datetime) -> dict:
    """Send back the code PeerBerry just e-mailed: asked on the terminal when run by hand
    without IMAP access (local use), otherwise read from the mailbox (IMAP, see shared/email_code.py)."""
    if not imap_is_configured() and sys.stdin.isatty():
        code = input("PeerBerry vient d'envoyer un code de confirmation par e-mail. Saisis-le ici : ").strip()
    else:
        log.info("PeerBerry asks for an e-mailed confirmation code - reading it from the mailbox (IMAP)...")
        code = fetch_latest_code(EMAIL_CODE_SENDER, not_before)
    return _post_login_step(session, EMAIL_CODE_URL, {"code": code, "identifier": identifier}, "e-mailed code")


def _submit_totp(session: requests.Session, tfa_token: str) -> dict:
    if not PEERBERRY_TOTP_SECRET:
        raise RuntimeError(
            "PeerBerry is asking for a 2FA code but PEERBERRY_TOTP_SECRET is not set. "
            "Set it to the base32 secret used to configure Google Authenticator."
        )
    log.info("2FA prompt detected, generating and submitting TOTP code...")
    code = pyotp.TOTP(PEERBERRY_TOTP_SECRET).now()
    return _post_login_step(session, TFA_URL, {"code": code, "tfa_token": tfa_token}, "TOTP code")


def _request_login(session: requests.Session) -> dict:
    """First step: email + password. Returns the response body (access_token, or the
    identifier/2FA token of the next step)."""
    r = session.post(
        LOGIN_URL,
        json={"email": PEERBERRY_EMAIL, "password": PEERBERRY_PASSWORD, "params": None},
        headers=_HEADERS,
        timeout=20,
    )
    data = _json_or_empty(r)
    if not r.ok and not _otp_identifier(data):
        # Diagnostic-only logging (no secrets) to help tell apart a genuine
        # credential/API-shape problem from a bot-protection block (e.g. a
        # Cloudflare/WAF HTML challenge page instead of the expected JSON) -
        # same technique used to diagnose the Bricks/Lande Cloudflare blocks
        # elsewhere in this repo. Body is truncated, never logs the request.
        log.error(
            "Login POST to %s failed: status=%s server=%s cf-ray=%s content-type=%s body_preview=%r",
            LOGIN_URL,
            r.status_code,
            r.headers.get("Server"),
            r.headers.get("CF-RAY"),
            r.headers.get("Content-Type"),
            r.text[:500],
        )
        r.raise_for_status()
    return data


def login(session: requests.Session) -> str:
    """Log into PeerBerry via pure HTTP (email/password, then whichever extra
    step it asks for: the code e-mailed from an unknown IP, read back over IMAP,
    and/or the TOTP 2FA code) and return the `access_token` JWT, used as an
    `Authorization: Bearer <token>` header on every subsequent authenticated call.
    The `refresh_token` that comes with it is kept on `session.peerberry_refresh_token`.

    A still-valid PEERBERRY_SEED_SESSION is used first (it already went through
    the e-mailed confirmation code, entered by hand).

    See the module docstring for the full auth flow, verified 2026-07-18 via
    a real browser network capture (e-mail code step: front-end bundle, 2026-12-22).
    """
    seeded_token = _login_from_seed(session)
    if seeded_token:
        return seeded_token

    if not PEERBERRY_EMAIL or not PEERBERRY_PASSWORD:
        raise RuntimeError("PEERBERRY_EMAIL/PEERBERRY_PASSWORD environment variables are required.")

    # A stale token restored with a persisted session must not ride along with the login.
    session.headers.pop("Authorization", None)
    # The code e-mail is sent by the login POST below; 60 s of slack for clock differences.
    not_before = datetime.now(timezone.utc) - timedelta(seconds=60)
    data = _request_login(session)

    sent_email_code = sent_totp = False
    while not data.get("access_token"):
        identifier = _otp_identifier(data)
        if identifier and not sent_email_code:
            sent_email_code = True
            data = _submit_email_code(session, identifier, not_before)
        elif data.get("tfa_is_active") and data.get("tfa_token") and not sent_totp:
            sent_totp = True
            data = _submit_totp(session, data["tfa_token"])
        else:
            break

    access_token = data.get("access_token")
    if not access_token:
        # Log the response shape (keys + short non-secret values only) to
        # identify an unexpected extra step.
        shape = {
            k: (v if isinstance(v, (bool, int, type(None))) or (isinstance(v, str) and len(v) <= 40 and "token" not in k.lower() and "identifier" not in k.lower()) else f"<{type(v).__name__}>")
            for k, v in data.items()
        }
        log.error("Login response without access_token: shape=%s", shape)
        raise RuntimeError(
            f"PeerBerry login succeeded but no access_token was returned (response keys: {sorted(data)}). "
            "An unexpected extra step is required: run `python -m diversification.peerberry_get_session` locally "
            "and update the PEERBERRY_SEED_SESSION secret."
        )
    session.headers["Authorization"] = f"Bearer {access_token}"
    session.peerberry_refresh_token = data.get("refresh_token")
    log.info("Logged in successfully.")
    return access_token


def refresh_session(session: requests.Session, refresh_token: str) -> bool:
    """Renew the access token with the refresh token (what the PeerBerry web app does to
    stay logged in), without any e-mailed code. Returns False (never raises) if refused."""
    old_access = (session.headers.get("Authorization") or "").removeprefix("Bearer ")
    try:
        r = requests.post(REFRESH_URL, json={"access_token": old_access, "refresh_token": refresh_token}, headers=_HEADERS, timeout=20)
    except requests.RequestException as exc:
        log.warning("Token refresh request failed (%s).", exc)
        return False
    data = _json_or_empty(r)
    new_access = data.get("access_token")
    if not r.ok or not new_access:
        log.info("Token refresh refused (status=%s, response keys: %s).", r.status_code, sorted(data))
        return False
    session.headers["Authorization"] = f"Bearer {new_access}"
    session.peerberry_refresh_token = data.get("refresh_token") or refresh_token
    log.info("Access token renewed with the refresh token.")
    return True


def _login_for_cache(session: requests.Session) -> tuple:
    """`login_fn` adapter for get_or_refresh_session(): the bearer token lives on `session.headers`, so no `extra` is needed."""
    login(session)
    return None, {}


def fetch_available_money(session: requests.Session) -> float:
    """Fetch the "Available for investment" balance (`availableMoney`, EUR -
    see module docstring)."""
    r = session.get(OVERVIEW_API_URL, headers=_HEADERS, timeout=20)
    r.raise_for_status()
    payload = r.json() or {}
    try:
        available_money = float(payload.get("availableMoney"))
    except (TypeError, ValueError):
        available_money = 0.0
    return available_money


class LoginCooldown(RuntimeError):
    """A login failed recently: no new attempt for LOGIN_FAILURE_COOLDOWN (see its comment)."""


def _login_cooldown_active(state: dict) -> bool:
    raw = state.get("last_login_failure_at")
    if not raw:
        return False
    try:
        failed_at = datetime.fromisoformat(raw)
    except ValueError:
        return False
    return datetime.now(timezone.utc) - failed_at < LOGIN_FAILURE_COOLDOWN


def _is_auth_error(exc: Exception) -> bool:
    """True for an HTTP 401/403 (token expired/invalidated), False for any other failure
    (timeout, 5xx...) - those must not trigger a login, which e-mails a new code."""
    return isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code in (401, 403)


def _fetch_if_session_valid(session: requests.Session) -> float | None:
    """The balance, or None if the token in use was refused (401/403). Other errors propagate."""
    try:
        return fetch_available_money(session)
    except requests.HTTPError as exc:
        if _is_auth_error(exc):
            return None
        raise


def open_session(session: requests.Session, state: dict) -> float:
    """Return the available balance through the cheapest valid session: the persisted token,
    else a renewal with the persisted refresh token (no e-mailed code), else a real login
    (e-mailed code read over IMAP) - the latter at most once per LOGIN_FAILURE_COOLDOWN
    after a failure. `state` is peerberry_state.json's dict (the failure marker lives there)."""
    extra = load_session_state(session, SESSION_STATE_FILE)
    if extra is not None:
        refresh_token = extra.get("refresh_token")
        session.peerberry_refresh_token = refresh_token
        balance = _fetch_if_session_valid(session)
        if balance is not None:
            return balance
        log.info("Persisted PeerBerry session no longer valid.")
        if refresh_token and refresh_session(session, refresh_token):
            balance = _fetch_if_session_valid(session)
            if balance is not None:
                return balance
            log.info("The renewed token was refused too.")

    if _login_cooldown_active(state):
        raise LoginCooldown(
            f"A PeerBerry login failed less than {LOGIN_FAILURE_COOLDOWN} ago (at {state.get('last_login_failure_at')}) - "
            "not trying again yet, to avoid a new e-mailed code on every run."
        )
    try:
        login(session)
        balance = fetch_available_money(session)
    except Exception:
        state["last_login_failure_at"] = datetime.now(timezone.utc).isoformat()
        save_state(STATE_FILE, state)
        raise
    if state.get("last_login_failure_at"):
        state["last_login_failure_at"] = None
        save_state(STATE_FILE, state)
    return balance


def run() -> None:
    if not PEERBERRY_EMAIL or not PEERBERRY_PASSWORD:
        log.error("PEERBERRY_EMAIL and PEERBERRY_PASSWORD environment variables are required.")
        sys.exit(1)

    # The jitter only exists to blur the fixed cadence of a cron-job.org trigger (which reaches
    # GitHub as a workflow_dispatch); a run started by hand / by a local scheduler skips it.
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        apply_startup_jitter(CRON_SCHEDULE_STATE_FILE)

    log.info("Starting PeerBerry monitor run (pure HTTP, no browser).")

    state = load_state(STATE_FILE, DEFAULT_STATE)
    session = requests.Session()
    try:
        available_money = open_session(session, state)
    except LoginCooldown as exc:
        log.warning("%s", exc)
        print(f"::warning::PeerBerry monitor: {exc}")
        return
    except Exception:
        log.exception("Failed to log in or fetch the available-for-investment balance.")
        sys.exit(1)
    save_session_state(session, SESSION_STATE_FILE, extra={"refresh_token": getattr(session, "peerberry_refresh_token", None)})

    log.info("Available for investment: %.2f EUR", available_money)

    # Anti-spam: only send when the balance is >= 10 EUR AND its value
    # actually differs from the last one we notified for (rounded to avoid
    # float noise) - staying at the exact same balance across runs does NOT
    # re-trigger an email, but any change to a different value does, even if
    # the balance dipped below 10 EUR at some point in between.
    rounded_balance = round(available_money, 2)
    last_notified_balance = state.get("last_notified_balance")

    if available_money >= MIN_AVAILABLE_TO_NOTIFY and rounded_balance != last_notified_balance:
        log.info(
            "Balance >= %.2f EUR and different from last notified value (%s) - sending notification email.",
            MIN_AVAILABLE_TO_NOTIFY,
            last_notified_balance,
        )
        send_peerberry_available_email(available_money)
        state["last_notified_balance"] = rounded_balance
        save_state(STATE_FILE, state)
    elif available_money >= MIN_AVAILABLE_TO_NOTIFY:
        log.info("Balance >= %.2f EUR but unchanged since the last notification (%.2f EUR) - skipping.", MIN_AVAILABLE_TO_NOTIFY, last_notified_balance)
    else:
        log.info("Balance < %.2f EUR - not sending an email.", MIN_AVAILABLE_TO_NOTIFY)

    mode = "30m" if available_money < MIN_AVAILABLE_TO_NOTIFY else "2m"
    ensure_schedule(mode, cron_job_id=PEERBERRY_CRON_JOB_ID, state_file=CRON_SCHEDULE_STATE_FILE)


if __name__ == "__main__":
    run()
