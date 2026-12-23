"""Tests of df_oidc.py (the dashboards' OIDC sign-in) against a fake provider on the loopback: python3 -m unittest discover -s tests
"""
import base64
import email.message
import hashlib
import json
import os
import sys
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
import _paths  # noqa: E402,F401  (puts shared/ and android-pool/service/ on the path)
SERVICE, SHARED = _paths.SERVICE, _paths.SHARED
import df_oidc  # noqa: E402

PUBLIC = "https://pool.example.test"


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class FakeProvider:
    """Discovery, authorization is simulated by the test (issue_code), token and userinfo are served."""

    def __init__(self):
        self.codes = {}  # code -> (challenge, nonce)
        self.claims = {"sub": "u-1", "preferred_username": "alice", "name": "Alice A", "groups": ["pool-admins"]}
        self.token_status = 200
        self.id_token_nonce = None  # None = echo the nonce of the login
        self.requests = []
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, payload):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                provider.requests.append(("GET", self.path, self.headers.get("Authorization")))
                if self.path == "/.well-known/openid-configuration":
                    return self.reply(200, {"issuer": provider.issuer, "authorization_endpoint": provider.issuer + "/auth",
                                            "token_endpoint": provider.issuer + "/token", "userinfo_endpoint": provider.issuer + "/userinfo"})
                if self.path == "/userinfo":
                    if self.headers.get("Authorization") != "Bearer access-1":
                        return self.reply(401, {"error": "invalid_token"})
                    return self.reply(200, provider.claims)
                self.reply(404, {})

            def do_POST(self):
                form = urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
                provider.requests.append(("POST", self.path, form))
                if provider.token_status != 200:
                    return self.reply(provider.token_status, {"error": "invalid_grant"})
                challenge, nonce = provider.codes.pop(form["code"][0], (None, None))
                verifier = form.get("code_verifier", [""])[0]
                if challenge is None or b64(hashlib.sha256(verifier.encode()).digest()) != challenge or "client_secret" in form:
                    return self.reply(400, {"error": "invalid_grant"})
                payload = b64(json.dumps({"sub": provider.claims.get("sub", "u-1"), "nonce": provider.id_token_nonce or nonce}).encode())
                self.reply(200, {"access_token": "access-1", "id_token": f"x.{payload}.y"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.issuer = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def issue_code(self, login_url):
        """What the browser does at the authorization endpoint: a code for this request's challenge; the callback's query."""
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(login_url).query)
        code = "code-" + query["state"][0][:6]
        self.codes[code] = (query["code_challenge"][0], query["nonce"][0])
        return {"code": [code], "state": query["state"]}


class OidcTests(unittest.TestCase):
    def setUp(self):
        self.provider = FakeProvider()
        self.addCleanup(self.provider.stop)
        self.now = [1_000_000.0]
        self.oidc = df_oidc.Oidc(self.provider.issuer, "device-farm-dashboard", "groups", "pool-admins", PUBLIC, clock=lambda: self.now[0])

    def sign_in(self, ret="/"):
        url = self.oidc.login_url(ret)
        return self.oidc.complete(self.provider.issue_code(url))

    def headers(self, cookie=None, origin=PUBLIC, requested="dashboard"):
        h = email.message.Message()
        if cookie:
            h["Cookie"] = f"{df_oidc.COOKIE_NAME}={cookie}"
        if origin:
            h["Origin"] = origin
        if requested:
            h["X-Requested-With"] = requested
        return h

    def test_login_url_has_pkce_state_nonce_and_the_configured_redirect_uri(self):
        url = self.oidc.login_url("/somewhere")
        parts = urllib.parse.urlsplit(url)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
        self.assertEqual(parts.path, "/auth")
        self.assertEqual((q["response_type"], q["client_id"], q["code_challenge_method"]), ("code", "device-farm-dashboard", "S256"))
        self.assertEqual(q["redirect_uri"], PUBLIC + "/oidc/callback")
        self.assertGreaterEqual(len(q["state"]), 20)
        self.assertGreaterEqual(len(q["nonce"]), 10)
        self.assertEqual(len(q["code_challenge"]), 43)
        self.assertNotIn("client_secret", url)

    def test_the_redirect_uri_never_comes_from_a_request(self):
        # there is no way to hand a host to login_url; the route ignores the Host header
        h = email.message.Message()
        h["Host"] = "evil.example"
        status, headers, _ = df_oidc.route(self.oidc, "/oidc/login?return=/", h)
        location = dict(headers)["Location"]
        self.assertEqual(status, 302)
        self.assertIn(urllib.parse.quote(PUBLIC + "/oidc/callback", safe=""), location)
        self.assertNotIn("evil", location)

    def test_an_issuer_without_a_public_url_or_over_plain_http_is_refused(self):
        with self.assertRaises(ValueError):
            df_oidc.Oidc("https://auth.example.test/realms/master", public_url="")
        with self.assertRaises(ValueError):
            df_oidc.Oidc("http://auth.example.test/realms/master", public_url=PUBLIC)
        with self.assertRaises(ValueError):
            df_oidc.Oidc("https://auth.example.test/realms/master", public_url="http://pool.example.test")

    def test_off_without_an_issuer(self):
        off = df_oidc.Oidc()
        self.assertFalse(off.enabled)
        self.assertEqual(off.me("df_session=anything"), {"enabled": False, "oidc": False, "local": False, "signed_in": False, "admin": False, "name": ""})
        self.assertEqual(df_oidc.route(off, "/oidc/login", email.message.Message())[0], 404)
        self.assertEqual(df_oidc.auth_bar_html(off.me(None)), "")

    def test_a_good_callback_signs_an_admin_in_with_the_pkce_verifier_and_no_secret(self):
        value, ret = self.sign_in("/x?y=1")
        self.assertEqual(ret, "/x?y=1")
        token_call = next(r for r in self.provider.requests if r[0] == "POST")
        self.assertEqual(token_call[2]["grant_type"], ["authorization_code"])
        self.assertEqual(token_call[2]["redirect_uri"], [PUBLIC + "/oidc/callback"])
        self.assertNotIn("client_secret", token_call[2])
        self.assertEqual(self.provider.requests[-1][2], "Bearer access-1")  # userinfo with the access token
        session = self.oidc.verify(value)
        self.assertEqual((session["sub"], session["name"], session["admin"], session["u"]), ("u-1", "Alice A", True, "oidc:alice"))
        self.assertEqual(session["exp"], int(self.now[0]) + 8 * 3600)

    def test_userinfo_decides_admin(self):
        for claims, expected in (({"groups": ["other"]}, False), ({"groups": []}, False), ({}, False), ({"groups": "pool-admins"}, True),
                                 ({"groups": ["a", "pool-admins"]}, True), ({"groups": ["/pool-admins"]}, False)):
            self.provider.claims = dict({"sub": "u-2", "preferred_username": "bob"}, **claims)
            value, _ = self.sign_in()
            self.assertEqual(self.oidc.verify(value)["admin"], expected, claims)
        # no admin value configured: nobody is an admin
        self.provider.claims = {"sub": "u-3", "groups": ["pool-admins"]}
        nobody = df_oidc.Oidc(self.provider.issuer, public_url=PUBLIC)
        value, _ = nobody.complete(self.provider.issue_code(nobody.login_url("/")))
        self.assertFalse(nobody.verify(value)["admin"])

    def test_callback_refusals(self):
        url = self.oidc.login_url("/")
        query = self.provider.issue_code(url)
        with self.assertRaises(df_oidc.OidcError) as wrong:  # a wrong state
            self.oidc.complete({"code": query["code"], "state": ["not-the-state"]})
        self.assertEqual(wrong.exception.status, 400)
        with self.assertRaises(df_oidc.OidcError):  # no state at all
            self.oidc.complete({"code": query["code"]})
        self.now[0] += df_oidc.PENDING_SECONDS + 1  # an expired state
        with self.assertRaises(df_oidc.OidcError):
            self.oidc.complete(query)
        self.now[0] -= df_oidc.PENDING_SECONDS + 1
        query = self.provider.issue_code(self.oidc.login_url("/"))
        self.oidc.complete(query)
        with self.assertRaises(df_oidc.OidcError):  # a state is single use
            self.oidc.complete(query)
        denied = self.oidc.login_url("/")
        with self.assertRaises(df_oidc.OidcError):  # the provider's own error
            self.oidc.complete({"error": ["access_denied"], "state": urllib.parse.parse_qs(urllib.parse.urlsplit(denied).query)["state"]})

    def test_a_failed_token_exchange_or_userinfo_or_nonce_is_refused(self):
        self.provider.token_status = 400
        query = self.provider.issue_code(self.oidc.login_url("/"))
        with self.assertRaises(df_oidc.OidcError) as failed:
            self.oidc.complete(query)
        self.assertEqual(failed.exception.status, 502)
        self.assertNotIn("invalid_grant", failed.exception.message)
        self.provider.token_status = 200
        query = self.provider.issue_code(self.oidc.login_url("/"))
        query["code"] = ["forged"]  # a code the provider never issued (and a wrong verifier would fail alike)
        with self.assertRaises(df_oidc.OidcError):
            self.oidc.complete(query)
        self.provider.id_token_nonce = "another"
        with self.assertRaises(df_oidc.OidcError) as nonce:
            self.oidc.complete(self.provider.issue_code(self.oidc.login_url("/")))
        self.assertEqual(nonce.exception.status, 400)
        self.provider.id_token_nonce = None
        self.provider.claims = {"preferred_username": "no-sub"}  # userinfo without sub
        with self.assertRaises(df_oidc.OidcError):
            self.oidc.complete(self.provider.issue_code(self.oidc.login_url("/")))

    def test_pending_logins_are_bounded_and_expire(self):
        for _ in range(df_oidc.PENDING_MAX + 20):
            self.oidc.login_url("/")
        self.assertLessEqual(len(self.oidc._pending), df_oidc.PENDING_MAX)
        self.now[0] += df_oidc.PENDING_SECONDS + 1
        self.oidc.login_url("/")
        self.assertEqual(len(self.oidc._pending), 1)

    def test_return_paths_stay_on_the_site(self):
        for bad in ("//evil.example", "https://evil.example/", "/\\evil.example", "x", "", None, "/a\nb"):
            self.assertEqual(df_oidc.safe_return(bad), "/", bad)
        self.assertEqual(df_oidc.safe_return("/a/b?c=d"), "/a/b?c=d")

    def test_cookie_signing_tampering_and_expiry(self):
        value, _ = self.sign_in()
        header = f"{df_oidc.COOKIE_NAME}={value}"
        self.assertTrue(self.oidc.session(header)["admin"])
        body, _, sig = value.partition(".")
        forged = json.loads(base64.urlsafe_b64decode(body + "=="))
        forged["admin"] = True
        forged["sub"] = "someone-else"
        forged_body = b64(json.dumps(forged).encode())
        for bad in (forged_body + "." + sig, body + ".AAAA", body, "", "x.y", "é.é"):
            self.assertIsNone(self.oidc.verify(bad), bad)
        other = df_oidc.Oidc(self.provider.issuer, public_url=PUBLIC)  # another instance = another key (a restart)
        self.assertIsNone(other.verify(value))
        self.assertIsNone(self.oidc.session("garbage; ;;"))
        self.now[0] += 8 * 3600 + 1
        self.assertIsNone(self.oidc.session(header))

    def test_cookie_attributes(self):
        cookie = self.oidc.set_cookie("v")
        for attribute in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/", "Max-Age=28800"):
            self.assertIn(attribute, cookie)
        self.assertIn("Max-Age=0", self.oidc.clear_cookie())

    def test_pause_entry_needs_admin_origin_and_the_custom_header(self):
        admin, _ = self.sign_in()
        entry, refused = self.oidc.pause_entry(self.headers(admin))
        self.assertIsNone(refused)
        self.assertEqual((entry["id"], entry["role"], entry["oidc"]), ("oidc:alice", "oidc", True))
        for kwargs in ({"origin": None}, {"origin": "https://evil.example"}, {"origin": PUBLIC + ":444"}, {"requested": None}, {"requested": "XMLHttpRequest"}):
            self.assertEqual(self.oidc.pause_entry(self.headers(admin, **kwargs))[1][:2], (403, "csrf"), kwargs)
        self.assertEqual(self.oidc.pause_entry(self.headers(None))[1][0], 401)
        self.provider.claims = {"sub": "u-9", "preferred_username": "carol", "groups": []}
        reader, _ = self.sign_in()
        self.assertEqual(self.oidc.pause_entry(self.headers(reader))[1][:2], (403, "forbidden"))
        self.assertEqual(self.oidc.me(f"{df_oidc.COOKIE_NAME}={reader}"), {"enabled": True, "oidc": True, "local": False, "signed_in": True, "admin": False, "name": "carol"})

    def test_the_actor_is_reduced_to_what_the_pause_files_accept(self):
        self.assertEqual(df_oidc.actor_of({"preferred_username": "a b/c\n", "sub": "s"}), "oidc:a_b_c_")
        self.assertEqual(df_oidc.actor_of({"sub": "s-1"}), "oidc:s-1")
        self.assertLessEqual(len(df_oidc.actor_of({"sub": "x" * 500})), 64)

    def test_routes_callback_logout_me_and_no_tokens_in_answers(self):
        url = df_oidc.route(self.oidc, "/oidc/login?return=/", email.message.Message())[1]
        query = self.provider.issue_code(dict(url)["Location"])
        status, headers, body = df_oidc.route(self.oidc, "/oidc/callback?" + urllib.parse.urlencode({"code": query["code"][0], "state": query["state"][0]}),
                                              email.message.Message())
        self.assertEqual(status, 200)  # a page, not a redirect: a Strict cookie is not sent on a redirect that continues a cross-site navigation
        self.assertIn(b'http-equiv="refresh"', body)
        cookie = next(v for k, v in headers if k == "Set-Cookie")
        self.assertNotIn(b"access-1", body)
        self.assertNotIn("access-1", cookie)
        me = json.loads(df_oidc.route(self.oidc, "/oidc/me", self.headers(cookie.split(";")[0].split("=", 1)[1]))[2])
        self.assertEqual(me, {"enabled": True, "oidc": True, "local": False, "signed_in": True, "admin": True, "name": "Alice A"})
        self.assertEqual(json.loads(df_oidc.route(self.oidc, "/oidc/me", email.message.Message())[2])["signed_in"], False)
        status, headers, _ = df_oidc.route(self.oidc, "/oidc/logout", email.message.Message())
        self.assertEqual(status, 302)
        self.assertIn("Max-Age=0", dict(headers)["Set-Cookie"])
        self.assertEqual(df_oidc.route(self.oidc, "/oidc/callback?state=bad", email.message.Message())[0], 400)
        self.assertEqual(df_oidc.route(self.oidc, "/oidc/other", email.message.Message())[0], 404)
        self.assertIsNone(df_oidc.route(self.oidc, "/v1/health", email.message.Message()))

    def test_discovery_is_cached_and_checked(self):
        self.oidc.login_url("/")
        self.oidc.login_url("/")
        self.assertEqual(sum(1 for r in self.provider.requests if r[1] == "/.well-known/openid-configuration"), 1)
        wrong = df_oidc.Oidc(self.provider.issuer + "/", public_url=PUBLIC)  # a trailing slash is the same issuer
        wrong.login_url("/")
        self.provider.issuer, real = "http://127.0.0.1:1", self.provider.issuer  # the document now names another issuer
        try:
            with self.assertRaises(df_oidc.OidcError):
                df_oidc.Oidc(real, public_url=PUBLIC).login_url("/")
        finally:
            self.provider.issuer = real
        down = df_oidc.Oidc("http://127.0.0.1:1", public_url=PUBLIC)
        with self.assertRaises(df_oidc.OidcError) as unreachable:
            down.login_url("/")
        self.assertEqual(unreachable.exception.status, 502)

    def test_the_sign_in_line_and_script(self):
        self.assertIn('href="/oidc/login', df_oidc.auth_bar_html({"enabled": True, "oidc": True, "local": False, "signed_in": False}))
        bar = df_oidc.auth_bar_html({"enabled": True, "oidc": True, "local": False, "signed_in": True, "admin": True, "name": "<b>x</b>"})
        self.assertIn("Signed in as &lt;b&gt;x&lt;/b&gt;", bar)
        self.assertIn("/oidc/logout", bar)
        self.assertNotIn("(read only)", bar)
        self.assertIn("(read only)", df_oidc.auth_bar_html({"enabled": True, "oidc": True, "local": False, "signed_in": True, "admin": False, "name": "c"}))
        self.assertNotIn("sessionStorage", df_oidc.DASHBOARD_JS)
        self.assertNotIn("Authorization", df_oidc.DASHBOARD_JS)


if __name__ == "__main__":
    unittest.main()
