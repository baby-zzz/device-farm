"""Tests of df_localauth.py (the dashboards' break-glass local sign-in, README "Break-glass local sign-in"): python3 -m unittest discover -s tests
 No network, no OIDC provider: the sign-in works without one."""
import email.message
import io
import os
import re
import shutil
import stat
import sys
import tempfile
import unittest
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
import _paths  # noqa: E402,F401  (puts shared/ and android-pool/service/ on the path)
SERVICE, SHARED = _paths.SERVICE, _paths.SHARED
import df_localauth as la  # noqa: E402
import df_oidc  # noqa: E402

DIRECT = "https://192.0.2.238:8444"
PUBLIC = "https://pool.example.test"
PASSWORD = "correct horse battery"
RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # the ASCII key "12345678901234567890" of RFC 6238 appendix B


def msg(**headers):
    message = email.message.Message()
    for name, value in headers.items():
        message[name.replace("_", "-")] = value
    return message


class Clock:
    def __init__(self, now=1_700_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class Base(unittest.TestCase):
    def setUp(self):
        self._scrypt = la.SCRYPT
        self._pbkdf2 = la.PBKDF2_ITERATIONS
        la.SCRYPT, la.PBKDF2_ITERATIONS = (2 ** 10, 8, 1), 1000  # fast for the tests; the stored kdf string is what verification reads
        self.tmp = tempfile.mkdtemp()
        self.clock = Clock()
        self.lines = []
        self.local = la.LocalAuth(os.path.join(self.tmp, la.DB_NAME), True, clock=self.clock, log=self.lines.append)
        self.secret = self.local.add("alice", PASSWORD)

    def tearDown(self):
        la.SCRYPT, la.PBKDF2_ITERATIONS = self._scrypt, self._pbkdf2
        shutil.rmtree(self.tmp)

    def code(self, offset=0):
        return la.totp_code(self.secret, int(self.clock.now // 30) + offset)

    def next_step(self):
        self.clock.now += 30  # a fresh code: the replay protection refuses the step already used


class TotpTests(unittest.TestCase):
    def test_rfc_6238_sha1_vectors(self):
        for when, expected in ((59, "94287082"), (1111111109, "07081804"), (1111111111, "14050471"), (1234567890, "89005924"),
                               (2000000000, "69279037"), (20000000000, "65353130")):
            self.assertEqual(la.totp_code(RFC_SECRET, when // 30, digits=8), expected, when)
        self.assertEqual(la.totp_code(RFC_SECRET, 59 // 30), "287082")  # the default is 6 digits

    def test_one_step_either_side_is_accepted_two_are_not_and_a_used_step_is_a_replay(self):
        now = 1_000_000_000.0
        step = int(now // 30)
        for offset, ok in ((-2, False), (-1, True), (0, True), (1, True), (2, False)):
            matched, reason = la.check_totp(RFC_SECRET, la.totp_code(RFC_SECRET, step + offset), now, 0)
            self.assertEqual(matched, step + offset if ok else None, offset)
            self.assertEqual(reason, "" if ok else "bad-code")
        code = la.totp_code(RFC_SECRET, step)
        self.assertEqual(la.check_totp(RFC_SECRET, code, now, step), (None, "replay"))
        self.assertEqual(la.check_totp(RFC_SECRET, code, now, step - 1)[0], step)
        self.assertEqual(la.check_totp(RFC_SECRET, "12345", now, 0), (None, "bad-code"))

    def test_the_secret_is_20_random_bytes_in_base32_and_the_uri_names_the_parameters(self):
        secret = la.new_totp_secret()
        self.assertEqual(len(__import__("base64").b32decode(secret)), 20)
        self.assertNotEqual(secret, la.new_totp_secret())
        uri = la.otpauth_uri("alice", secret, "Device Farm pool")
        self.assertTrue(uri.startswith("otpauth://totp/Device%20Farm%20pool%3Aalice?secret=" + secret))
        for part in ("algorithm=SHA1", "digits=6", "period=30"):
            self.assertIn(part, uri)


class StoreTests(Base):
    def test_the_database_is_created_0600_and_stays_so(self):
        self.assertEqual(stat.S_IMODE(os.stat(self.local.db_path).st_mode), 0o600)
        os.chmod(self.local.db_path, 0o644)
        self.local.names()
        self.assertEqual(stat.S_IMODE(os.stat(self.local.db_path).st_mode), 0o600)

    def test_the_password_is_hashed_salted_and_verified(self):
        conn = self.local.connect()
        row = conn.execute("SELECT * FROM admins").fetchone()
        conn.close()
        self.assertNotIn(PASSWORD.encode(), bytes(row["pw_hash"]) + bytes(row["pw_salt"]))
        self.assertEqual(len(row["pw_salt"]), 16)
        self.assertEqual(la.hash_password(PASSWORD, row["pw_salt"], row["kdf"]), row["pw_hash"])
        self.assertNotEqual(la.hash_password("another password!", row["pw_salt"], row["kdf"]), row["pw_hash"])
        self.local.add("bob", PASSWORD)
        conn = self.local.connect()
        other = conn.execute("SELECT pw_hash FROM admins WHERE username = 'bob'").fetchone()[0]
        conn.close()
        self.assertNotEqual(other, row["pw_hash"])  # a fresh salt per account
        self.assertEqual(la.default_kdf(), "scrypt:1024:8:1" if hasattr(__import__("hashlib"), "scrypt") else "pbkdf2-sha256:1000")
        self.assertEqual(la.hash_password(PASSWORD, b"s" * 16, "pbkdf2-sha256:1000"), la.hash_password(PASSWORD, b"s" * 16, "pbkdf2-sha256:1000"))
        with self.assertRaises(ValueError):
            la.hash_password(PASSWORD, b"s" * 16, "md5:1")

    def test_default_work_factors_are_at_least_the_designed_minimum(self):
        self.assertGreaterEqual(self._scrypt[0], 2 ** 14)
        self.assertGreaterEqual(self._pbkdf2, 600000)

    def test_a_good_sign_in_and_the_replay_of_its_code(self):
        code = self.code()
        self.assertEqual(self.local.authenticate("alice", PASSWORD, code, "1.1.1.1"), (True, ""))
        self.assertEqual(self.local.authenticate("alice", PASSWORD, code, "1.1.1.1"), (False, "replay"))
        self.next_step()
        self.assertEqual(self.local.authenticate("alice", PASSWORD, self.code(), "1.1.1.1"), (True, ""))
        self.assertEqual(self.local.authenticate("alice", PASSWORD, self.code(-1), "1.1.1.1"), (False, "replay"))  # an older step than the last one used

    def test_each_wrong_factor_is_refused_with_its_own_log_category(self):
        self.assertEqual(self.local.authenticate("alice", "wrong password here", self.code(), "1.1.1.1"), (False, "bad-password"))
        self.assertEqual(self.local.authenticate("alice", PASSWORD, "000000", "1.1.1.1"), (False, "bad-code"))
        self.assertEqual(self.local.authenticate("nobody", PASSWORD, self.code(), "1.1.1.1"), (False, "unknown-user"))
        self.assertEqual(self.local.authenticate("bad name!", PASSWORD, self.code(), "1.1.1.1"), (False, "unknown-user"))
        self.assertEqual(self.local.authenticate("alice", PASSWORD, "", "1.1.1.1"), (False, "bad-code"))

    def test_an_unknown_user_costs_the_same_password_hash(self):
        real, calls = la.hash_password, []
        la.hash_password = lambda *a, **k: calls.append(a[2]) or real(*a, **k)
        try:
            self.local.authenticate("alice", PASSWORD, "000000", "2.2.2.2")
            self.local.authenticate("nobody", PASSWORD, "000000", "2.2.2.2")
            self.local.authenticate("no body!", PASSWORD, "000000", "2.2.2.2")
            self.local.unlock("alice")
            for _ in range(5):
                self.local.authenticate("alice", "wrong password here", "000000", "3.3.3.3")
            before = len(calls)
            self.assertEqual(self.local.authenticate("alice", PASSWORD, self.code(), "4.4.4.4"), (False, "locked"))
            self.assertEqual(len(calls), before + 1)  # a locked account is hashed too
        finally:
            la.hash_password = real
        self.assertEqual(len(calls[:3]), 3)

    def test_five_failures_lock_for_15_minutes_then_double_up_to_a_day(self):
        def fail(times, ip="5.5.5.5"):
            for number in range(times):
                self.clock.now += 1
                self.local.authenticate("alice", "wrong password here", "000000", ip + str(number))
        fail(4)
        self.assertEqual(self.local.authenticate("alice", PASSWORD, self.code(), "6.6.6.6"), (True, ""))  # a success resets the count
        self.next_step()
        fail(5)
        self.next_step()
        self.assertEqual(self.local.authenticate("alice", PASSWORD, self.code(), "6.6.6.6"), (False, "locked"))
        conn = self.local.connect()
        locked_until = conn.execute("SELECT locked_until FROM admins").fetchone()[0]
        conn.close()
        self.clock.now = locked_until - 5
        self.assertEqual(self.local.authenticate("alice", PASSWORD, self.code(), "6.6.6.7"), (False, "locked"))
        self.clock.now = locked_until + 5
        self.assertEqual(self.local.authenticate("alice", PASSWORD, self.code(), "6.6.6.8"), (True, ""))
        # lockouts were reset by that success; now lock repeatedly without a success in between
        waits = []
        for _ in range(9):
            self.clock.now += 1
            fail(5)
            conn = self.local.connect()
            waits.append(round(conn.execute("SELECT locked_until FROM admins").fetchone()[0] - self.clock.now))
            conn.close()
            self.clock.now += waits[-1] + 1
        self.assertEqual(waits[:3], [900 - 0, 1800, 3600])
        self.assertEqual(max(waits), 24 * 3600)

    def test_unlock_lifts_a_lock_and_resets_the_doubling(self):
        for number in range(5):
            self.local.authenticate("alice", "wrong password here", "000000", "7.7.7.%d" % number)
        self.assertEqual(self.local.authenticate("alice", PASSWORD, self.code(), "7.7.7.9")[1], "locked")
        self.local.unlock("alice")
        self.assertEqual(self.local.authenticate("alice", PASSWORD, self.code(), "7.7.7.9"), (True, ""))
        with self.assertRaises(KeyError):
            self.local.unlock("nobody")

    def test_the_per_address_limit_is_10_in_15_minutes(self):
        for _ in range(10):
            self.assertNotEqual(self.local.authenticate("nobody", "wrong password here", "000000", "8.8.8.8")[1], "ip-limited")
            self.clock.now += 1
        self.assertEqual(self.local.authenticate("alice", PASSWORD, self.code(), "8.8.8.8"), (False, "ip-limited"))
        self.assertEqual(self.local.authenticate("alice", PASSWORD, self.code(), "9.9.9.9")[1], "")  # another address is not affected
        self.clock.now += 15 * 60
        self.local.unlock("alice")
        self.next_step()
        self.assertEqual(self.local.authenticate("alice", PASSWORD, self.code(), "8.8.8.8"), (True, ""))

    def test_the_address_tracking_is_bounded(self):
        for number in range(la.IP_TRACKED + 50):
            self.local.ip_allowed("10.%d.%d.1" % (number // 256, number % 256))
        self.assertLessEqual(len(self.local._ips), la.IP_TRACKED)

    def test_account_commands_validate_and_change_things(self):
        with self.assertRaises(ValueError):
            self.local.add("carol", "short")
        with self.assertRaises(ValueError):
            self.local.add("bad name", PASSWORD)
        with self.assertRaises(ValueError):
            self.local.add("carol.carol.carol", "carol.carol.carol".upper())
        with self.assertRaises(KeyError):
            self.local.add("alice", PASSWORD)
        old = self.secret
        self.secret = self.local.reset_totp("alice")
        self.assertNotEqual(old, self.secret)
        self.assertEqual(self.local.authenticate("alice", PASSWORD, la.totp_code(old, int(self.clock.now // 30)), "1.2.3.4"), (False, "bad-code"))
        self.assertEqual(self.local.authenticate("alice", PASSWORD, self.code(), "1.2.3.4"), (True, ""))
        self.local.set_password("alice", "a brand new password!")
        self.next_step()
        self.assertEqual(self.local.authenticate("alice", PASSWORD, self.code(), "1.2.3.5")[1], "bad-password")
        self.assertEqual(self.local.authenticate("alice", "a brand new password!", self.code(), "1.2.3.6"), (True, ""))
        self.local.remove("alice")
        self.assertEqual(self.local.names(), [])
        with self.assertRaises(KeyError):
            self.local.remove("alice")

    def test_a_missing_database_means_no_account_and_is_not_created_by_a_sign_in(self):
        other = la.LocalAuth(os.path.join(self.tmp, "sub", la.DB_NAME), True, clock=self.clock, log=self.lines.append)
        self.assertEqual(other.authenticate("alice", PASSWORD, "000000", "1.1.1.1"), (False, "unknown-user"))
        self.assertFalse(os.path.exists(other.db_path))
        self.assertEqual(other.listing(), [])


class FormTests(Base):
    def setUp(self):
        super().setUp()
        self.oidc = df_oidc.Oidc(public_url=PUBLIC, local_admin=True, allowed_origins=[DIRECT], clock=self.clock)

    def get_token(self):
        status, _, body = la.route(self.local, self.oidc, "GET", "/local/login", msg(), None, "1.1.1.1")
        self.assertEqual(status, 200)
        return re.search(r'name="token" value="([^"]+)"', body.decode()).group(1), body.decode()

    def post(self, origin=PUBLIC, token=None, user="alice", password=PASSWORD, code=None, ip="1.1.1.1", headers=None):
        token = token if token is not None else self.get_token()[0]
        form = urllib.parse.urlencode({"token": token, "username": user, "password": password, "code": self.code() if code is None else code}).encode()
        hdrs = dict(headers or {})
        if origin:
            hdrs["Origin"] = origin
        return la.route(self.local, self.oidc, "POST", "/local/login", msg(**hdrs), form, ip)

    def test_the_form_is_served_with_a_token_and_no_framing(self):
        token, page = self.get_token()
        self.assertTrue(token)
        self.assertIn('type="password"', page)
        self.assertIn('action="/local/login"', page)
        status, headers, _ = la.route(self.local, self.oidc, "GET", "/local/login", msg(), None, "1.1.1.1")
        names = dict(headers)
        self.assertEqual(names["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", names["Content-Security-Policy"])
        self.assertEqual(names["Cache-Control"], "no-store")

    def test_other_paths_are_not_ours_and_other_methods_are_404(self):
        self.assertIsNone(la.route(self.local, self.oidc, "GET", "/v1/health", msg(), None, "1.1.1.1"))
        self.assertEqual(la.route(self.local, self.oidc, "PUT", "/local/login", msg(), None, "1.1.1.1")[0], 404)

    def test_success_issues_the_admin_cookie_the_pause_path_accepts_as_local_name(self):
        status, headers, body = self.post()
        self.assertEqual(status, 200)
        cookie = dict((k, v) for k, v in headers if k == "Set-Cookie")["Set-Cookie"]
        for attribute in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(attribute, cookie)
        self.assertIn('http-equiv="refresh"', body.decode())
        jar = {"Cookie": cookie.split(";")[0], "Origin": PUBLIC, "X-Requested-With": "dashboard"}
        entry, refused = self.oidc.pause_entry(msg(**jar))
        self.assertIsNone(refused)
        self.assertEqual(entry["id"], "local:alice")
        self.assertTrue(self.oidc.me(jar["Cookie"])["admin"])
        self.assertEqual(self.oidc.me(jar["Cookie"])["name"], "local:alice")
        self.assertEqual(self.oidc.pause_entry(msg(**dict(jar, Origin=DIRECT)))[0]["id"], "local:alice")  # the direct address is listed
        self.assertEqual(self.oidc.pause_entry(msg(**dict(jar, Origin="https://evil.example")))[1][1], "csrf")
        session = self.oidc.session(jar["Cookie"])
        self.assertEqual(session["exp"] - int(self.clock.now), df_oidc.SESSION_SECONDS)

    def test_csrf_missing_foreign_and_unlisted_origins_and_bad_or_reused_tokens(self):
        for origin in (None, "https://evil.example", "https://192.0.2.239:8443", PUBLIC + ".evil.example", PUBLIC + "/"):
            self.assertEqual(self.post(origin=origin)[0], 403, origin)
        self.assertEqual(self.post(token="forged")[0], 403)
        self.assertEqual(self.post(token="")[0], 403)
        token = self.get_token()[0]
        self.assertEqual(self.post(token=token)[0], 200)
        self.assertEqual(self.post(token=token)[0], 403)  # single use
        stale = self.get_token()[0]
        self.clock.now += la.TOKEN_SECONDS + 1
        self.assertEqual(self.post(token=stale)[0], 403)  # expired
        refused = [line for line in self.lines if "csrf" in line]
        self.assertGreaterEqual(len(refused), 7)

    def test_every_failure_looks_the_same(self):
        pages = []
        for user, password, code in (("alice", "wrong password here", None), ("alice", PASSWORD, "000000"), ("nobody", PASSWORD, None), ("bad name!", PASSWORD, None)):
            status, _, body = self.post(user=user, password=password, code=code, ip="2.2.%d.1" % len(pages))
            self.assertEqual(status, 401)
            pages.append(re.sub(r'value="[^"]+"', "", body.decode()))
        self.assertEqual(len(set(pages)), 1)
        self.assertIn(la.GENERIC, pages[0])
        self.assertNotIn("password is wrong", pages[0].lower())

    def test_a_locked_account_and_the_address_limit_answer_generically_too(self):
        for number in range(5):
            self.post(password="wrong password here", ip="3.3.3.%d" % number)
        status, _, body = self.post(ip="3.3.3.99")
        self.assertEqual(status, 401)
        self.assertIn(la.GENERIC, body.decode())
        for number in range(12):
            status = self.post(user="nobody", ip="4.4.4.4")[0]
        self.assertEqual(status, 429)

    def test_the_log_has_one_line_per_event_and_never_a_secret(self):
        self.post()
        self.next_step()
        self.post(password="wrong password here", ip="9.8.7.6")
        self.post(user="bad\nname", ip="9.8.7.7")
        text = "\n".join(self.lines)
        self.assertIn("local-login ok user=alice ip=1.1.1.1", text)
        self.assertIn("local-login failed user=alice ip=9.8.7.6 reason=bad-password", text)
        self.assertIn("user=bad_name ip=9.8.7.7 reason=unknown-user", text)
        for secret in (PASSWORD, "wrong password here", self.code(), "token"):
            self.assertNotIn(secret, text)
        self.assertEqual(len(self.lines), 3)

    def test_an_oversized_or_missing_body_is_refused_and_closes_the_connection(self):
        status, headers, _ = la.route(self.local, self.oidc, "POST", "/local/login", msg(Origin=PUBLIC), None, "1.1.1.1")
        self.assertEqual(status, 413)
        self.assertIn(("Connection", "close"), headers)
        self.assertIsNone(la.read_limited(msg(Content_Length="99999"), io.BytesIO(b"x")))
        self.assertIsNone(la.read_limited(msg(Content_Length="abc"), io.BytesIO(b"x")))
        self.assertEqual(la.read_limited(msg(Content_Length="3"), io.BytesIO(b"abcdef")), b"abc")
        long = self.post(password="x" * 300)  # a field above its limit counts as empty
        self.assertEqual(long[0], 401)

    def test_the_client_address_is_the_peer_unless_the_peer_is_a_trusted_proxy(self):
        headers = msg(X_Real_IP="203.0.113.9", X_Forwarded_For="198.51.100.1, 203.0.113.7")
        self.assertEqual(la.client_ip("192.0.2.5", headers), "192.0.2.5")
        self.assertEqual(la.client_ip("192.0.2.5", headers, ("192.0.2.5",)), "203.0.113.9")
        self.assertEqual(la.client_ip("192.0.2.5", msg(X_Forwarded_For="198.51.100.1, 203.0.113.7"), ("192.0.2.5",)), "203.0.113.7")
        self.assertEqual(la.client_ip("192.0.2.5", msg(X_Real_IP="not an ip"), ("192.0.2.5",)), "192.0.2.5")


class NoOidcAndOriginTests(Base):
    """The break-glass sign-in works with no OIDC system at all, and accepts only the origins that are listed."""

    def test_local_sign_in_with_oidc_off_and_only_allowed_origins(self):
        oidc = df_oidc.Oidc(local_admin=True, allowed_origins=[DIRECT])
        self.assertFalse(oidc.enabled)
        self.assertTrue(oidc.active)
        self.assertEqual(oidc.public_url, "")
        token = re.search(r'name="token" value="([^"]+)"', la.route(self.local, oidc, "GET", "/local/login", msg(), None, "1.1.1.1")[2].decode()).group(1)
        form = urllib.parse.urlencode({"token": token, "username": "alice", "password": PASSWORD, "code": self.code()}).encode()
        status, headers, _ = la.route(self.local, oidc, "POST", "/local/login", msg(Origin=DIRECT), form, "1.1.1.1")
        self.assertEqual(status, 200)
        cookie = dict(headers)["Set-Cookie"].split(";")[0]
        jar = msg(Cookie=cookie, Origin=DIRECT, X_Requested_With="dashboard")
        self.assertEqual(oidc.pause_entry(jar)[0]["id"], "local:alice")
        self.assertEqual(oidc.me(cookie), {"enabled": True, "oidc": False, "local": True, "signed_in": True, "admin": True, "name": "local:alice"})
        self.assertEqual(df_oidc.route(oidc, "/oidc/login", msg())[0], 404)  # no OIDC routes ...
        self.assertEqual(df_oidc.route(oidc, "/oidc/logout", msg())[0], 302)  # ... but a way to sign out
        bar = df_oidc.auth_bar_html(oidc.me(None))
        self.assertIn('href="/local/login"', bar)
        self.assertNotIn("/oidc/login", bar)

    def test_the_direct_origin_is_accepted_when_listed_and_refused_when_not(self):
        listed = df_oidc.Oidc(local_admin=True, allowed_origins=[DIRECT, "https://192.0.2.238:8444/"])  # a trailing slash is the same origin
        unlisted = df_oidc.Oidc(local_admin=True, public_url=PUBLIC)
        token = lambda oidc: re.search(r'name="token" value="([^"]+)"', la.route(self.local, oidc, "GET", "/local/login", msg(), None, "1.1.1.1")[2].decode()).group(1)
        for oidc, expected in ((listed, 200), (unlisted, 403)):
            form = urllib.parse.urlencode({"token": token(oidc), "username": "alice", "password": PASSWORD, "code": self.code()}).encode()
            self.assertEqual(la.route(self.local, oidc, "POST", "/local/login", msg(Origin=DIRECT), form, "1.1.1.1")[0], expected)
            self.next_step()
        self.assertEqual(listed.origins, (DIRECT,))
        self.assertEqual(unlisted.origins, (PUBLIC,))

    def test_a_missing_origin_is_refused_even_when_nothing_else_is_configured(self):
        oidc = df_oidc.Oidc(local_admin=True, allowed_origins=[DIRECT])
        self.assertEqual(la.route(self.local, oidc, "POST", "/local/login", msg(), b"x=1", "1.1.1.1")[0], 403)
        self.assertFalse(df_oidc.Oidc(allowed_origins=[DIRECT]).csrf_ok(msg(Origin="", X_Requested_With="dashboard")))

    def test_local_admin_without_any_origin_fails_at_start_up_with_a_clear_message(self):
        with self.assertRaises(ValueError) as error:
            df_oidc.Oidc(local_admin=True)
        self.assertIn("public_url", str(error.exception))
        self.assertIn("allowed_origins", str(error.exception))
        with self.assertRaises(SystemExit) as exit_:
            df_oidc.Oidc.from_config({"local_admin": True})
        self.assertIn("allowed_origins", str(exit_.exception))
        df_oidc.Oidc.from_config({"local_admin": True, "allowed_origins": [DIRECT]})
        df_oidc.Oidc.from_config({"local_admin": False})  # off: nothing needed

    def test_allowed_origins_must_be_https_origins(self):
        for bad in ("http://192.0.2.238:8444", "https://192.0.2.238:8444/path", "192.0.2.238:8444", "https://", "ftp://x"):
            with self.assertRaises(ValueError, msg=bad):
                df_oidc.Oidc(local_admin=True, allowed_origins=[bad])
        df_oidc.Oidc(local_admin=True, allowed_origins=["http://127.0.0.1:8444"])  # loopback plain http: tests only
        with self.assertRaises(ValueError):
            df_oidc.Oidc(local_admin=True, public_url="http://pool.example.test")

    def test_the_feature_off_has_no_form_no_link_and_404(self):
        oidc = df_oidc.Oidc(public_url=PUBLIC, allowed_origins=[DIRECT])
        local = la.LocalAuth(self.local.db_path, False, log=self.lines.append)
        for method in ("GET", "POST"):
            self.assertEqual(la.route(local, oidc, method, "/local/login", msg(Origin=PUBLIC), b"x=1", "1.1.1.1")[0], 404)
        self.assertEqual(la.route(None, oidc, "GET", "/local/login", msg(), None, "1.1.1.1")[0], 404)
        self.assertFalse(oidc.active)
        self.assertEqual(df_oidc.auth_bar_html(oidc.me(None)), "")
        self.assertIsNone(oidc.session("df_session=" + oidc.issue_session("x", "x", True, "local:x")))  # no session is honoured with sign-in off
        self.assertFalse(df_oidc.Oidc.from_config({}).local_enabled)
        self.assertNotIn("/local/login", df_oidc.auth_bar_html({"enabled": True, "oidc": True, "local": False, "signed_in": False}))

    def test_both_links_show_when_oidc_and_local_are_on(self):
        bar = df_oidc.auth_bar_html({"enabled": True, "oidc": True, "local": True, "signed_in": False})
        self.assertIn("/oidc/login", bar)
        self.assertIn("/local/login", bar)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._scrypt, self._pbkdf2 = la.SCRYPT, la.PBKDF2_ITERATIONS
        la.SCRYPT, la.PBKDF2_ITERATIONS = (2 ** 10, 8, 1), 1000
        self.db = os.path.join(self.tmp, "state", la.DB_NAME)
        self.answers = []

    def tearDown(self):
        la.SCRYPT, la.PBKDF2_ITERATIONS = self._scrypt, self._pbkdf2
        shutil.rmtree(self.tmp)

    def run_cli(self, *argv, passwords=(), **kwargs):
        answers = list(passwords)
        out, err = io.StringIO(), io.StringIO()
        code = la.cli(list(argv), self.db, issuer="Test pool", getpass_fn=lambda prompt: answers.pop(0), out=out, err=err, require_tty=False,
                      check_owner=kwargs.get("check_owner", False))
        return code, out.getvalue(), err.getvalue()

    def test_add_list_passwd_reset_unlock_remove(self):
        code, out, err = self.run_cli("add", "alice", passwords=["a long enough password", "a long enough password"])
        self.assertEqual(code, 0, err)
        secret = re.search(r"secret \(base32\): ([A-Z2-7]{32})", out).group(1)
        self.assertIn("otpauth://totp/Test%20pool%3Aalice?secret=" + secret, out)
        self.assertNotIn("a long enough password", out + err)
        self.assertEqual(stat.S_IMODE(os.stat(self.db).st_mode), 0o600)
        code, out, _ = self.run_cli("list")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("alice\tlast sign-in never\tnot locked"))
        self.assertNotIn(secret, out)
        self.assertEqual(self.run_cli("add", "alice", passwords=["a long enough password"] * 2)[0], 1)  # exists
        self.assertEqual(self.run_cli("passwd", "alice", passwords=["another long password", "another long password"])[0], 0)
        code, out, _ = self.run_cli("reset-totp", "alice")
        self.assertEqual(code, 0)
        self.assertNotIn(secret, out)
        self.assertEqual(self.run_cli("unlock", "alice")[0], 0)
        self.assertEqual(self.run_cli("remove", "alice")[0], 0)
        self.assertEqual(self.run_cli("list")[1], "")
        self.assertEqual(self.run_cli("remove", "alice")[0], 1)

    def test_refusals(self):
        self.assertEqual(self.run_cli("add", "alice", passwords=["a long enough password", "different password!!"])[0], 1)
        self.assertEqual(self.run_cli("add", "alice", passwords=["short", "short"])[0], 1)
        self.assertEqual(self.run_cli("add", "bad name", passwords=["a long enough password"] * 2)[0], 1)
        self.assertFalse(os.path.exists(self.db))
        for bad in ((), ("nonsense",), ("add",), ("list", "extra"), ("add", "a", "b")):
            self.assertEqual(self.run_cli(*bad)[0], 2, bad)

    def test_the_secret_is_shown_on_a_terminal_only(self):
        out, err = io.StringIO(), io.StringIO()
        code = la.cli(["add", "alice"], self.db, getpass_fn=lambda p: "a long enough password", out=out, err=err, check_owner=False)  # a StringIO is no tty
        self.assertEqual(code, 1)
        self.assertIn("terminal", err.getvalue())
        self.assertNotIn("otpauth", out.getvalue())
        self.assertFalse(os.path.exists(self.db))

    @unittest.skipUnless(hasattr(os, "geteuid"), "POSIX only")
    def test_it_will_not_create_or_touch_a_database_of_another_account(self):
        out, err = io.StringIO(), io.StringIO()
        real = os.geteuid
        try:
            os.geteuid = lambda: 0
            self.assertEqual(la.cli(["add", "alice"], self.db, getpass_fn=lambda p: "x", out=out, err=err, require_tty=False), 1)
            self.assertIn("service account", err.getvalue())
            os.makedirs(os.path.dirname(self.db))
            open(self.db, "w").close()
            os.geteuid = lambda: os.stat(self.db).st_uid + 1
            err = io.StringIO()
            self.assertEqual(la.cli(["list"], self.db, out=out, err=err, require_tty=False), 1)
            self.assertIn("belongs to another account", err.getvalue())
        finally:
            os.geteuid = real

    def test_from_config_reads_the_keys_and_warns_when_there_is_no_account(self):
        lines = []
        local = la.LocalAuth.from_config({"local_admin": True, "trusted_proxies": ["192.0.2.5"]}, os.path.join(self.tmp, "state"), log=lines.append)
        self.assertTrue(local.enabled)
        self.assertEqual(local.trusted_proxies, ("192.0.2.5",))
        self.assertTrue(any("no account" in line for line in lines))
        self.assertFalse(la.LocalAuth.from_config({}, self.tmp).enabled)


if __name__ == "__main__":
    unittest.main()
