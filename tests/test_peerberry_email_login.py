"""Tests de la connexion PeerBerry depuis la CI : lecture du code e-mail (IMAP simulé), enchaînement
login -> code e-mail -> 2FA, renouvellement par refresh_token et délai de repos après un échec.
Aucun appel réseau : `requests` et `imaplib` sont simulés."""

import email.message
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest import mock

import requests

from monitors import peerberry_monitor as pb
from shared import email_code

NOW = datetime.now(timezone.utc)


def make_mail(body: str, sent_at: datetime, subtype: str = "plain") -> bytes:
    msg = email.message.EmailMessage()
    msg["From"] = "PeerBerry <no-reply@peerberry.example>"
    msg["Subject"] = "Your verification code"
    msg["Date"] = format_datetime(sent_at)
    msg.set_content(body, subtype=subtype)
    return msg.as_bytes()


class FakeImap:
    """Boîte IMAP minimale : {uid: bytes}."""

    def __init__(self, mails: dict):
        self.mails = mails
        self.selected = None

    def login(self, user, password):
        return "OK", []

    def select(self, folder, readonly=False):
        self.selected = folder
        return "OK", [b"1"]

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [b" ".join(str(u).encode() for u in sorted(self.mails))]
        uid = int(args[0])
        return "OK", [(b"%d (BODY[] {1})" % uid, self.mails[uid]), b")"]

    def logout(self):
        return "BYE", []


class ExtractCodeTest(unittest.TestCase):
    def test_code_after_the_word_code(self):
        self.assertEqual(email_code.extract_code("Ref 2026-12-22 18:00. Your code is 482913. Thanks"), "482913")

    def test_standalone_six_digits(self):
        self.assertEqual(email_code.extract_code("Hello,\n\n123456\n\nBye"), "123456")

    def test_ignores_css_colours_and_longer_numbers(self):
        self.assertIsNone(email_code.extract_code("color: #123456; id 12345678; 1234567"))

    def test_html_only_mail(self):
        raw = make_mail("<html><style>p{color:#111111}</style><p>Your code: <b>907615</b></p></html>", NOW, "html")
        msg = email.message_from_bytes(raw)
        self.assertEqual(email_code.extract_code(email_code._message_text(msg)), "907615")


class ConfigTest(unittest.TestCase):
    def test_imap_defaults_come_from_smtp(self):
        env = {"SMTP_HOST": "smtp.example.org", "SMTP_USER": "me", "SMTP_PASSWORD": "pw", "IMAP_HOST": "", "IMAP_PASSWORD": ""}
        with mock.patch.dict("os.environ", env, clear=True):
            self.assertEqual(email_code.config(), {"host": "imap.example.org", "port": 993, "user": "me", "password": "pw"})

    def test_not_configured_without_credentials(self):
        with mock.patch.dict("os.environ", {"SMTP_HOST": "smtp.example.org"}, clear=True):
            self.assertIsNone(email_code.config())
            with self.assertRaises(email_code.EmailCodeError):
                email_code.fetch_latest_code("peerberry", NOW, timeout=0)


class FetchLatestCodeTest(unittest.TestCase):
    ENV = {"SMTP_HOST": "smtp.example.org", "SMTP_USER": "me", "SMTP_PASSWORD": "pw"}

    def fetch(self, mails: dict, **kwargs):
        with mock.patch.dict("os.environ", self.ENV, clear=True), \
                mock.patch.object(email_code.imaplib, "IMAP4_SSL", return_value=FakeImap(mails)), \
                mock.patch.object(email_code.time, "sleep"):
            return email_code.fetch_latest_code("peerberry", NOW - timedelta(seconds=60), **kwargs)

    def test_takes_the_newest_mail_and_skips_older_ones(self):
        mails = {
            1: make_mail("code 111111", NOW - timedelta(hours=3)),
            2: make_mail("code 222222", NOW - timedelta(seconds=20)),
            3: make_mail("code 333333", NOW - timedelta(seconds=5)),
        }
        self.assertEqual(self.fetch(mails), "333333")

    def test_old_codes_are_not_reused(self):
        mails = {1: make_mail("code 111111", NOW - timedelta(hours=3))}
        with self.assertRaises(email_code.EmailCodeError):
            self.fetch(mails, timeout=0)


class FakeResponse:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.text = str(self._body)
        self.headers = {}

    @property
    def ok(self):
        return self.status_code < 400

    def json(self):
        return self._body

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(f"{self.status_code}", response=self)


class FakeSession(requests.Session):
    """Session dont post/get répondent depuis un script {url: [réponses]}."""

    def __init__(self, script: dict):
        super().__init__()
        self.script = {url: list(responses) for url, responses in script.items()}
        self.calls = []

    def _answer(self, url, json=None):
        self.calls.append((url, json))
        return self.script[url].pop(0)

    def post(self, url, json=None, **kwargs):
        return self._answer(url, json)

    def get(self, url, **kwargs):
        return self._answer(url)


ENV = {"PEERBERRY_SEED_SESSION": ""}


class LoginFlowTest(unittest.TestCase):
    def setUp(self):
        patches = [
            mock.patch.object(pb, "PEERBERRY_EMAIL", "user@example.org"),
            mock.patch.object(pb, "PEERBERRY_PASSWORD", "secret"),
            mock.patch.object(pb, "PEERBERRY_TOTP_SECRET", "JBSWY3DPEHPK3PXP"),
            mock.patch.object(pb, "imap_is_configured", return_value=True),
            mock.patch.dict("os.environ", ENV),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_email_code_then_totp(self):
        session = FakeSession({
            pb.LOGIN_URL: [FakeResponse(body={"otp_identifier": "ident-1"})],
            pb.EMAIL_CODE_URL: [FakeResponse(body={"tfa_is_active": True, "tfa_token": "tfa-1"})],
            pb.TFA_URL: [FakeResponse(body={"access_token": "AT", "refresh_token": "RT"})],
        })
        session.headers["Authorization"] = "Bearer stale"
        with mock.patch.object(pb, "fetch_latest_code", return_value="123456") as read_code:
            token = pb.login(session)
        self.assertEqual(token, "AT")
        self.assertEqual(session.headers["Authorization"], "Bearer AT")
        self.assertEqual(session.peerberry_refresh_token, "RT")
        read_code.assert_called_once()
        self.assertEqual(session.calls[1], (pb.EMAIL_CODE_URL, {"code": "123456", "identifier": "ident-1"}))
        self.assertEqual(session.calls[2][0], pb.TFA_URL)

    def test_known_ip_goes_straight_to_totp(self):
        session = FakeSession({
            pb.LOGIN_URL: [FakeResponse(body={"tfa_is_active": True, "tfa_token": "tfa-1"})],
            pb.TFA_URL: [FakeResponse(body={"access_token": "AT"})],
        })
        with mock.patch.object(pb, "fetch_latest_code") as read_code:
            self.assertEqual(pb.login(session), "AT")
        read_code.assert_not_called()

    def test_identifier_in_an_error_status_still_triggers_the_code_step(self):
        session = FakeSession({
            pb.LOGIN_URL: [FakeResponse(status=401, body={"identifier": "ident-2"})],
            pb.EMAIL_CODE_URL: [FakeResponse(body={"access_token": "AT"})],
        })
        with mock.patch.object(pb, "fetch_latest_code", return_value="654321"):
            self.assertEqual(pb.login(session), "AT")

    def test_code_is_submitted_only_once(self):
        session = FakeSession({
            pb.LOGIN_URL: [FakeResponse(body={"otp_identifier": "ident-1"})],
            pb.EMAIL_CODE_URL: [FakeResponse(body={"otp_identifier": "ident-1"})],
        })
        with mock.patch.object(pb, "fetch_latest_code", return_value="123456") as read_code:
            with self.assertRaises(RuntimeError):
                pb.login(session)
        read_code.assert_called_once()

    def test_code_is_typed_in_when_run_by_hand_without_imap(self):
        session = FakeSession({
            pb.LOGIN_URL: [FakeResponse(body={"otp_identifier": "ident-1"})],
            pb.EMAIL_CODE_URL: [FakeResponse(body={"access_token": "AT", "refresh_token": "RT"})],
        })
        with mock.patch.object(pb, "imap_is_configured", return_value=False), \
                mock.patch.object(pb.sys.stdin, "isatty", return_value=True), \
                mock.patch("builtins.input", return_value=" 987654 ") as ask, \
                mock.patch.object(pb, "fetch_latest_code") as read_code:
            self.assertEqual(pb.login(session), "AT")
        ask.assert_called_once()
        read_code.assert_not_called()
        self.assertEqual(session.calls[1], (pb.EMAIL_CODE_URL, {"code": "987654", "identifier": "ident-1"}))

    def test_no_prompt_without_a_terminal_and_without_imap(self):
        session = FakeSession({pb.LOGIN_URL: [FakeResponse(body={"otp_identifier": "ident-1"})]})
        with mock.patch.object(pb, "imap_is_configured", return_value=False), \
                mock.patch.object(pb.sys.stdin, "isatty", return_value=False), \
                mock.patch.dict("os.environ", {}, clear=True), \
                mock.patch("builtins.input") as ask:
            with self.assertRaises(email_code.EmailCodeError):
                pb.login(session)
        ask.assert_not_called()

    def test_rejected_code_raises(self):
        session = FakeSession({
            pb.LOGIN_URL: [FakeResponse(body={"otp_identifier": "ident-1"})],
            pb.EMAIL_CODE_URL: [FakeResponse(status=422, body={"errors": "bad code"})],
        })
        with mock.patch.object(pb, "fetch_latest_code", return_value="123456"):
            with self.assertRaisesRegex(RuntimeError, "e-mailed code"):
                pb.login(session)


class RefreshTest(unittest.TestCase):
    def test_refresh_renews_the_token_and_keeps_the_rotated_refresh_token(self):
        session = requests.Session()
        session.headers["Authorization"] = "Bearer old"
        with mock.patch.object(pb.requests, "post", return_value=FakeResponse(body={"access_token": "new", "refresh_token": "RT2"})) as post:
            self.assertTrue(pb.refresh_session(session, "RT1"))
        self.assertEqual(post.call_args.kwargs["json"], {"access_token": "old", "refresh_token": "RT1"})
        self.assertEqual(session.headers["Authorization"], "Bearer new")
        self.assertEqual(session.peerberry_refresh_token, "RT2")

    def test_refresh_refused(self):
        session = requests.Session()
        with mock.patch.object(pb.requests, "post", return_value=FakeResponse(status=401, body={})):
            self.assertFalse(pb.refresh_session(session, "RT1"))


class OpenSessionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.session_file = Path(tmp.name) / "session.json"
        self.state_file = Path(tmp.name) / "state.json"
        for p in (
            mock.patch.object(pb, "SESSION_STATE_FILE", self.session_file),
            mock.patch.object(pb, "STATE_FILE", self.state_file),
        ):
            p.start()
            self.addCleanup(p.stop)

    def persisted_session(self, refresh_token="RT"):
        s = requests.Session()
        s.headers["Authorization"] = "Bearer persisted"
        pb.save_session_state(s, self.session_file, extra={"refresh_token": refresh_token})

    def expired(self):
        return requests.HTTPError("401", response=FakeResponse(status=401))

    def test_valid_persisted_session_needs_no_login(self):
        self.persisted_session()
        with mock.patch.object(pb, "fetch_available_money", return_value=12.5), mock.patch.object(pb, "login") as login:
            self.assertEqual(pb.open_session(requests.Session(), {}), 12.5)
        login.assert_not_called()

    def test_expired_token_is_refreshed_without_login(self):
        self.persisted_session()
        with mock.patch.object(pb, "fetch_available_money", side_effect=[self.expired(), 7.0]), \
                mock.patch.object(pb, "refresh_session", return_value=True) as refresh, \
                mock.patch.object(pb, "login") as login:
            self.assertEqual(pb.open_session(requests.Session(), {}), 7.0)
        refresh.assert_called_once()
        login.assert_not_called()

    def test_network_error_does_not_trigger_a_login(self):
        self.persisted_session()
        with mock.patch.object(pb, "fetch_available_money", side_effect=requests.ConnectionError("down")), \
                mock.patch.object(pb, "login") as login:
            with self.assertRaises(requests.ConnectionError):
                pb.open_session(requests.Session(), {})
        login.assert_not_called()

    def test_refresh_refused_falls_back_to_login(self):
        self.persisted_session()
        with mock.patch.object(pb, "fetch_available_money", side_effect=[self.expired(), 3.0]), \
                mock.patch.object(pb, "refresh_session", return_value=False), \
                mock.patch.object(pb, "login") as login:
            self.assertEqual(pb.open_session(requests.Session(), {}), 3.0)
        login.assert_called_once()

    def test_failed_login_sets_the_cooldown(self):
        state = {}
        with mock.patch.object(pb, "login", side_effect=RuntimeError("no mail")):
            with self.assertRaises(RuntimeError):
                pb.open_session(requests.Session(), state)
        self.assertTrue(state["last_login_failure_at"])
        with mock.patch.object(pb, "login") as login:
            with self.assertRaises(pb.LoginCooldown):
                pb.open_session(requests.Session(), state)
        login.assert_not_called()

    def test_cooldown_expires(self):
        state = {"last_login_failure_at": (datetime.now(timezone.utc) - pb.LOGIN_FAILURE_COOLDOWN - timedelta(minutes=1)).isoformat()}
        with mock.patch.object(pb, "login"), mock.patch.object(pb, "fetch_available_money", return_value=1.0):
            self.assertEqual(pb.open_session(requests.Session(), state), 1.0)
        self.assertIsNone(state["last_login_failure_at"])


if __name__ == "__main__":
    unittest.main()
