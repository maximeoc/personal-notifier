"""LOCAL-ONLY helper (same idea as lande_get_session.py): logs into PeerBerry
in your REAL Chrome/Edge, fills the email/password itself, then asks YOU in the
terminal for the verification code(s) PeerBerry demands - the code e-mailed
on an unknown IP, and/or the authenticator (TOTP) code - types them into the
page, and once logged in immediately runs the full
peerberry_diversification.py fetch + Google Sheet update with that session.

Why this exists: from a CI runner PeerBerry answers the login with an
e-mailed confirmation code the pipeline can't provide (the login returns no
access_token). Run this by hand instead.

Usage (from the repo root, on the machine with Chrome/Edge):
    python -m diversification.peerberry_get_session
1. Chrome opens (dedicated profile) on the PeerBerry login page; email and
   password are filled automatically (PEERBERRY_EMAIL/PEERBERRY_PASSWORD).
2. When a code is needed the terminal asks for it: type the code from the
   e-mail, or just press Enter to use the authenticator code generated from
   PEERBERRY_TOTP_SECRET (if set). Enter `m` to type it yourself in the
   browser window instead, `q` to abort.
3. Once the access token is captured, the diversification run starts for the
   requested month(s) (see shared/report_date.py). If this network blocks
   Python's calls to api.peerberry.com (corporate proxy, which lets the
   browser through), those calls are made from inside the logged-in browser
   instead (fetch() in a page of peerberry.com), so Chrome stays open until
   the run ends. If that doesn't work either, the token is saved/copied so
   it can be put in the GitHub secret PEERBERRY_SEED_SESSION.

The token stays in memory (handed over to login() through the
PEERBERRY_SEED_SESSION env var of this process only) and is never printed.
"""

import base64
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

import pyotp
import requests
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

load_dotenv()

from diversification.peerberry_diversification import run as run_diversification
from monitors.peerberry_monitor import OVERVIEW_API_URL, _HEADERS
from shared.browser_stealth import close_real_chrome, human_pause
from shared.report_date import REPORT_DATE_ENV_VAR, get_report_date_list

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("peerberry_get_session")

LOGIN_URL = "https://peerberry.com/en/login"
DEBUG_PORT = 9334
BROWSER_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]
PROFILE_DIR = os.path.join(os.path.expanduser("~"), ".peerberry_get_session_chrome_profile")
# `--fresh`: brand-new browser profile = an unknown device, like a CI runner,
# to observe the full login flow (every step's API call) from scratch.
if "--fresh" in sys.argv:
    PROFILE_DIR += "_fresh"
JWT_RE = re.compile(r"^eyJ[\w-]+\.[\w-]+\.[\w-]+$")
TOKEN_WAIT_SECONDS = 12
SEED_FILE = "peerberry_seed_state.json"

PEERBERRY_EMAIL = os.environ.get("PEERBERRY_EMAIL")
PEERBERRY_PASSWORD = os.environ.get("PEERBERRY_PASSWORD")
PEERBERRY_TOTP_SECRET = os.environ.get("PEERBERRY_TOTP_SECRET")

_captured: dict = {}


def _find_browser() -> str:
    for path in BROWSER_CANDIDATES:
        if os.path.exists(path):
            return path
    for name in ("google-chrome", "google-chrome-stable", "microsoft-edge"):
        path = shutil.which(name)
        if path:
            return path
    raise RuntimeError(f"Could not find Chrome/Edge in any of: {BROWSER_CANDIDATES} or on PATH.")


def _debug_port_open() -> bool:
    try:
        return requests.get(f"http://localhost:{DEBUG_PORT}/json/version", timeout=1).ok
    except requests.RequestException:
        return False


def _on_request(request) -> None:
    """Logs which PeerBerry API calls the login flow makes: URL path and the
    NAMES of the JSON fields sent (never their values)."""
    if "api.peerberry.com" not in request.url or request.method != "POST":
        return
    path = request.url.split("api.peerberry.com", 1)[1].split("?")[0]
    try:
        body = request.post_data_json
    except Exception:
        body = None
    fields = sorted(body) if isinstance(body, dict) else "n/a"
    log.info("PeerBerry API request POST %s, sent fields: %s", path, fields)


def _on_response(response) -> None:
    """Captures the access_token from any PeerBerry API login response, and
    logs status + response field names (never values) to show which login step
    PeerBerry is at."""
    if "api.peerberry.com" not in response.url or response.request.method != "POST":
        return
    path = response.url.split("api.peerberry.com", 1)[1].split("?")[0]
    try:
        body = response.json()
    except Exception:
        log.info("PeerBerry API POST %s -> %s (non-JSON body)", path, response.status)
        return
    fields = sorted(body) if isinstance(body, dict) else type(body).__name__
    log.info("PeerBerry API POST %s -> %s, fields: %s", path, response.status, fields)
    if isinstance(body, dict) and body.get("access_token"):
        _captured["token"] = body["access_token"]


def _wait_for_token(context, seconds: float) -> str | None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if "token" in _captured:
            return _captured["token"]
        for cookie in context.cookies():
            value = cookie["value"]
            if cookie["name"] == "app_token" and JWT_RE.match(value) and (_jwt_remaining_minutes(value) or 0) > 2:
                return value
        time.sleep(0.5)
    return None


def _dismiss_cookie_banner(page) -> None:
    """The Cookiebot banner overlays the login form and swallows clicks."""
    deny = page.locator("#CybotCookiebotDialogBodyButtonDecline, button:has-text('Deny')").first
    try:
        deny.wait_for(state="visible", timeout=5000)
        deny.click()
        human_pause(0.5, 1.0)
    except Exception:
        pass


def _login_form_visible(page) -> bool:
    return page.locator('input[type="password"]:visible').count() > 0


def _click_submit(page) -> None:
    submit = page.locator('button[type="submit"]:visible')
    if submit.count():
        submit.first.click(force=True)
    else:
        page.keyboard.press("Enter")


def _submit_credentials(page) -> bool:
    _dismiss_cookie_banner(page)
    email = page.locator('input[type="email"], input[name="email"]').first
    password = page.locator('input[type="password"]').first
    try:
        email.wait_for(state="visible", timeout=15000)
    except Exception:
        return False
    email.fill(PEERBERRY_EMAIL)
    human_pause()
    password.fill(PEERBERRY_PASSWORD)
    human_pause(0.3, 0.9)
    _click_submit(page)
    return True


def _snapshot(page) -> None:
    path = os.path.join(tempfile.gettempdir(), "peerberry_get_session.png")
    try:
        page.screenshot(path=path)
        log.info("Page URL: %s - screenshot saved to %s", page.url, path)
    except Exception:
        pass


CODE_BOXES = 'input:visible:not([type="hidden"]):not([type="checkbox"]):not([type="password"]):not([name="email"])'


def _code_modal_visible(page) -> bool:
    """PeerBerry shows the code request ("Authentication required", six boxes)
    as a modal ON TOP of the still-visible email/password form."""
    try:
        return page.locator("text=Authentication required").first.is_visible()
    except Exception:
        return False


def _rate_limited(page) -> bool:
    try:
        return page.locator("text=maximum number of login code requests").first.is_visible()
    except Exception:
        return False


def _code_prompt_text(page) -> str:
    try:
        return page.locator("text=six-digit verification code").first.inner_text(timeout=2000).strip()
    except Exception:
        return ""


def _enter_code(page, code: str) -> None:
    """Types `code` into the modal's code boxes (focus on the first one; each
    digit moves to the next box) and submits if a button exists. Uses focus()
    rather than a mouse click, which an overlay on the page can intercept."""
    boxes = page.locator(CODE_BOXES)
    try:
        if boxes.count() == 0:
            log.warning("No code box found - type the code yourself in the browser window.")
            return
        boxes.first.focus()
        page.keyboard.type(code, delay=120)
        human_pause(0.5, 1.0)
        if _code_modal_visible(page):
            submit = page.locator('[role="dialog"] button:visible, button[type="submit"]:visible').last
            if submit.count():
                submit.click(force=True)
    except Exception as exc:
        log.warning("Could not enter the code automatically (%s) - type it yourself in the browser window.", str(exc).splitlines()[0])


def _ask_code() -> str | None:
    """Returns the code to type, '' to let the user type it in the browser,
    or None to abort."""
    hint = "Entrée seul = code authentificateur auto" if PEERBERRY_TOTP_SECRET else "pas de PEERBERRY_TOTP_SECRET défini"
    answer = input(
        f"\nCode de vérification demandé par PeerBerry ({hint}; m = je le saisis moi-même dans le navigateur; q = abandon).\n"
        "Code reçu par mail / de l'appli : "
    ).strip()
    if answer.lower() == "q":
        return None
    if answer.lower() == "m":
        return ""
    if not answer:
        if not PEERBERRY_TOTP_SECRET:
            log.warning("PEERBERRY_TOTP_SECRET is not set - can't generate a code.")
            return ""
        return pyotp.TOTP(PEERBERRY_TOTP_SECRET).now()
    return answer


class _BrowserAdapter(requests.adapters.BaseAdapter):
    """requests transport that performs each call with fetch() inside the
    logged-in real browser, whose traffic the corporate proxy lets through
    (unlike Python's own HTTP client)."""

    FORWARDED_HEADERS = ("authorization", "content-type", "accept")

    def __init__(self, page) -> None:
        super().__init__()
        self.page = page

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        body = request.body
        if isinstance(body, bytes):
            body = body.decode("utf-8")
        result = self.page.evaluate(
            """async ({url, method, headers, body}) => {
                const r = await fetch(url, {method, headers, body, credentials: 'omit'});
                return {status: r.status, text: await r.text(), contentType: r.headers.get('content-type') || ''};
            }""",
            {
                "url": request.url,
                "method": request.method,
                "headers": {k: v for k, v in request.headers.items() if k.lower() in self.FORWARDED_HEADERS},
                "body": body,
            },
        )
        response = requests.Response()
        response.status_code = result["status"]
        response._content = result["text"].encode("utf-8")
        response.headers["Content-Type"] = result["contentType"]
        response.encoding = "utf-8"
        response.url = request.url
        response.request = request
        return response

    def close(self) -> None:
        pass


def _route_peerberry_api_through_browser(page) -> None:
    """Makes every requests.Session in this process send api.peerberry.com calls
    through `page` (see _BrowserAdapter)."""
    adapter = _BrowserAdapter(page)
    original_get_adapter = requests.Session.get_adapter

    def get_adapter(self, url):
        return adapter if "api.peerberry.com" in url else original_get_adapter(self, url)

    requests.Session.get_adapter = get_adapter


def _python_can_use_token(token: str) -> bool:
    """False when this network (e.g. the corporate proxy, which lets the browser
    through but answers Python's requests with a 'Security threat detected'
    page) doesn't let Python reach the PeerBerry API with the token."""
    try:
        r = requests.get(OVERVIEW_API_URL, headers={**_HEADERS, "Authorization": f"Bearer {token}"}, timeout=20)
    except requests.RequestException as exc:
        log.warning("Python can't reach api.peerberry.com from this network (%s).", exc)
        return False
    if r.status_code == 200:
        return True
    log.warning("Python's call to api.peerberry.com got HTTP %s from this network (a corporate proxy block page?).", r.status_code)
    return False


def _jwt_remaining_minutes(token: str) -> int | None:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        return int((exp - time.time()) // 60) if exp else None
    except Exception:
        return None


def _copy_to_clipboard(text: str) -> bool:
    for command in ("clip.exe", "clip"):
        try:
            subprocess.run([command], input=text.encode("utf-16le") if command == "clip.exe" else text.encode(), check=True)
            return True
        except Exception:
            continue
    return False


def _hand_off_to_github(token: str) -> None:
    """Logged in fine in the browser but the report can't run from here: store
    the token for the PEERBERRY_SEED_SESSION secret so the GitHub workflow runs
    with it instead of trying to log in (which would need a new e-mailed code)."""
    with open(SEED_FILE, "w", encoding="utf-8") as f:
        f.write(token)
    copied = _copy_to_clipboard(token)
    remaining = _jwt_remaining_minutes(token)
    log.info("Token valid for about %s min.", remaining if remaining is not None else "?")
    print(
        "\nLe login a réussi, mais ce réseau empêche Python d'appeler l'API PeerBerry : le rapport ne peut pas tourner ici.\n"
        f"Le token est enregistré dans {SEED_FILE} (ignoré par git)" + (" et copié dans le presse-papiers.\n" if copied else ".\n")
        + "À faire MAINTENANT (le token expire vite) :\n"
        "  1. GitHub > Settings > Secrets and variables > Actions > mets à jour PEERBERRY_SEED_SESSION avec ce token.\n"
        "  2. Actions > « Diversification Reports » > Run workflow, avec seulement PeerBerry coché.\n"
    )


def main() -> None:
    if not PEERBERRY_EMAIL or not PEERBERRY_PASSWORD:
        log.error("PEERBERRY_EMAIL and PEERBERRY_PASSWORD environment variables are required.")
        sys.exit(1)

    browser_path = _find_browser()
    log.info("Launching real browser (%s) with a persistent profile, remote debugging on :%s ...", browser_path, DEBUG_PORT)
    subprocess.Popen([
        browser_path,
        f"--remote-debugging-port={DEBUG_PORT}",
        f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        LOGIN_URL,
    ])
    for _ in range(20):
        if _debug_port_open():
            break
        time.sleep(0.5)
    else:
        log.error(
            "The browser did not expose the debug port %s. If one using the profile %s is already open "
            "without it, close that window and retry.", DEBUG_PORT, PROFILE_DIR,
        )
        sys.exit(1)

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://localhost:{DEBUG_PORT}")
        context = browser.contexts[0]
        page = context.pages[0] if context.pages else context.new_page()
        context.on("request", _on_request)
        context.on("response", _on_response)

        token = _wait_for_token(context, 3)
        if not token:
            log.info("Filling email/password automatically...")
            if not _submit_credentials(page):
                log.warning("Login form not found - log in by hand in the browser window.")
            token = _wait_for_token(context, TOKEN_WAIT_SECONDS)

        while not token:
            if not _code_modal_visible(page) and _login_form_visible(page):
                _snapshot(page)
                answer = input(
                    "\nToujours sur le formulaire email/mot de passe (rien n'est parti ou une erreur s'affiche).\n"
                    "Termine la connexion à la main dans la fenêtre, puis Entrée (r = réessayer l'envoi auto, q = abandon) : "
                ).strip().lower()
                if answer == "q":
                    close_real_chrome(browser)
                    log.error("Aborted.")
                    sys.exit(1)
                if answer == "r":
                    _submit_credentials(page)
                token = _wait_for_token(context, TOKEN_WAIT_SECONDS)
                continue
            prompt_text = _code_prompt_text(page)
            if prompt_text:
                log.info("PeerBerry asks: %s", " ".join(prompt_text.split()))
            if _rate_limited(page):
                close_real_chrome(browser)
                log.error(
                    "PeerBerry refuses to send more login codes (maximum number of code requests reached). "
                    "Wait for the delay shown in the browser (about 1 hour), and avoid relaunching the script or "
                    "the GitHub PeerBerry workflows meanwhile: each login attempt requests a new code."
                )
                sys.exit(1)
            code = _ask_code()
            if code is None:
                close_real_chrome(browser)
                log.error("Aborted.")
                sys.exit(1)
            if code:
                _enter_code(page, code)
            token = _wait_for_token(context, TOKEN_WAIT_SECONDS if code else 60)

        os.environ["PEERBERRY_SEED_SESSION"] = token
        if not _python_can_use_token(token):
            log.info("Python is blocked on this network - routing the PeerBerry API calls through the logged-in browser.")
            api_page = context.new_page()
            # A static page of the site's own origin: stable (never navigates) and allowed by the API's CORS rules.
            api_page.goto("https://peerberry.com/robots.txt", wait_until="domcontentloaded")
            _route_peerberry_api_through_browser(api_page)
            if not _python_can_use_token(token):
                close_real_chrome(browser)
                _hand_off_to_github(token)
                return

        try:
            report_dates = get_report_date_list()
            log.info("Session captured - reusing it for %d month(s) (no re-login needed)...", len(report_dates))
            for i, report_date in enumerate(report_dates, start=1):
                if report_date:
                    os.environ[REPORT_DATE_ENV_VAR] = report_date
                else:
                    os.environ.pop(REPORT_DATE_ENV_VAR, None)
                log.info("[%d/%d] Running the PeerBerry diversification fetch for %s...", i, len(report_dates), report_date or "today")
                run_diversification()
        finally:
            close_real_chrome(browser)
            try:
                browser.close()
            except Exception:
                pass

    log.info("Done. The token was kept in memory only; it was not displayed or persisted.")


if __name__ == "__main__":
    main()
