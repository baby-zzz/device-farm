"""OIDC sign-in for the device-farm pool dashboards (stdlib only; Python 3.9 on macOS and any Linux python3).

One file in shared/, used by the Android and the iOS pool (like df_config.py). A signed-in administrator sees the
dashboard's Pause / Resume buttons; everybody else sees none. Authorization Code flow with PKCE (S256) as a public client: there is
no client secret anywhere, because the coordinator's pool account also runs branch code and a secret on that host would be readable by it.

    oidc = df_oidc.Oidc.from_config(config)          # config keys: oidc_issuer, oidc_client_id, oidc_admin_claim, oidc_admin_value, public_url,
                                                       # local_admin, allowed_origins
    oidc.enabled                                       # False with an empty oidc_issuer: no OIDC link, no /oidc/login|callback routes
    oidc.active                                        # OIDC or the break-glass local sign-in (df_localauth.py) is on: sessions, buttons, /oidc/logout
    df_oidc.route(oidc, self.path, self.headers)       # GET /oidc/login | callback | logout | me -> (status, [(header, value)], body) or None
    oidc.me(cookie_header)                             # {"enabled", "signed_in", "admin", "name"} for the page
    oidc.pause_entry(self.headers)                     # (entry, None) | (None, (status, error, detail)): the key entry of a cookie-authenticated request

Flow: /oidc/login stores a pending login in memory (state, PKCE verifier, nonce, the return path; 10 minutes, at most 256) and redirects
to the provider. /oidc/callback checks the state (single use), exchanges the code at the token endpoint with the verifier (no secret),
checks the ID token's nonce, asks the userinfo endpoint (over TLS with the system CA store) for the user and the admin claim, and issues
the service's own session cookie: {sub, name, admin, exp} signed with HMAC-SHA256 under a key generated at start and kept in memory only
(a restart signs everybody out). Lifetime 8 hours; `Secure; HttpOnly; SameSite=Strict; Path=/`.

Cookie-authenticated requests that change anything must pass pause_entry: a valid admin session, the Origin header equal to the origin
of public_url (or to one of `allowed_origins`, the exact extra origins such as the coordinator's direct address) and the custom header
`X-Requested-With: dashboard` (on top of SameSite=Strict). The redirect URI is built from public_url only, never from the request's Host
header. Tokens never reach the page or a log line. The break-glass local sign-in (df_localauth.py) issues the same cookie through
issue_session and works with no OIDC provider configured at all.
"""
import base64
import collections
import hashlib
import hmac
import html
import http.cookies
import json
import re
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import df_favicon

COOKIE_NAME = "df_session"
SESSION_SECONDS = 8 * 3600
PENDING_SECONDS = 600
PENDING_MAX = 256
DISCOVERY_TTL = 3600
HTTP_TIMEOUT = 10
MAX_RESPONSE = 256 * 1024
CSRF_HEADER, CSRF_VALUE = "X-Requested-With", "dashboard"
LOOPBACK = ("127.0.0.1", "localhost", "::1", "[::1]")


class OidcError(Exception):
    """A sign-in that cannot go on: `status` is the HTTP status, `message` a short text that is safe to show."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _origin_of(url):
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _transport_ok(url):
    """https, or plain http to the loopback (a test's fake provider only)."""
    parts = urllib.parse.urlsplit(url)
    return parts.scheme == "https" or (parts.scheme == "http" and (parts.hostname or "") in LOOPBACK)


def safe_return(path):
    """A return path that stays on this site: one slash first, no second slash or backslash, no control characters; else "/"."""
    if isinstance(path, str) and re.fullmatch(r"/(?![/\\])[^\x00-\x1f\x7f\\]{0,512}", path):
        return path
    return "/"


def actor_of(claims):
    """The name a pause is recorded under: "oidc:<preferred_username or sub>", reduced to what the pause files accept."""
    name = claims.get("preferred_username") or claims.get("sub") or "unknown"
    return "oidc:" + re.sub(r"[^A-Za-z0-9._@-]", "_", str(name))[:50]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Oidc:
    def __init__(self, issuer="", client_id="device-farm-dashboard", admin_claim="groups", admin_value="", public_url="",
                 clock=time.time, key=None, local_admin=False, allowed_origins=()):
        self.issuer = (issuer or "").strip().rstrip("/")
        self.client_id = client_id
        self.admin_claim = admin_claim
        self.admin_value = admin_value
        self.public_url = (public_url or "").strip().rstrip("/")
        self.local_enabled = bool(local_admin)
        self.clock = clock
        self._key = key or secrets.token_bytes(32)  # memory only: a restart signs everybody out
        self._pending = collections.OrderedDict()
        self._lock = threading.Lock()
        self._discovery = None
        self._discovery_at = 0.0
        self._opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        if self.issuer:
            if not self.public_url:
                raise ValueError("oidc_issuer is set but public_url is not: the redirect URI is built from public_url, never from the Host header")
            for name, url in (("oidc_issuer", self.issuer), ("public_url", self.public_url)):
                if not _transport_ok(url):
                    raise ValueError(f"{name} must be an https URL: {url}")
            self.redirect_uri = self.public_url + "/oidc/callback"
        else:
            self.redirect_uri = ""
        # the origins a state-changing request may come from: public_url's and the exact extra ones (the break-glass sign-in's direct addresses)
        origins = []
        if self.public_url:
            if not _transport_ok(self.public_url):
                raise ValueError(f"public_url must be an https URL: {self.public_url}")
            origins.append(_origin_of(self.public_url))
        for extra in allowed_origins or ():
            extra = str(extra).strip().rstrip("/")
            parts = urllib.parse.urlsplit(extra)
            if not extra or parts.path or parts.query or parts.fragment or not parts.hostname or not _transport_ok(extra):
                raise ValueError(f"allowed_origins entries must be https origins like https://pool.example.com:8444: {extra}")
            if extra not in origins:
                origins.append(extra)
        self.origins = tuple(origins)
        self.origin = origins[0] if self.public_url else ""
        if self.local_enabled and not self.origins:
            raise ValueError("local_admin is on but neither public_url nor allowed_origins is set: the sign-in form accepts only listed origins")

    @classmethod
    def from_config(cls, config):
        try:
            return cls(config.get("oidc_issuer", ""), config.get("oidc_client_id", "device-farm-dashboard"), config.get("oidc_admin_claim", "groups"),
                       config.get("oidc_admin_value", ""), config.get("public_url", ""), local_admin=bool(config.get("local_admin", False)),
                       allowed_origins=config.get("allowed_origins") or ())
        except ValueError as error:
            raise SystemExit(f"configuration: {error}")

    @property
    def enabled(self):
        """The OIDC provider is configured."""
        return bool(self.issuer)

    @property
    def active(self):
        """Some way to sign in is on (OIDC and/or the local break-glass sign-in): sessions are honoured and the page shows the sign-in line."""
        return bool(self.issuer) or self.local_enabled

    # --- the provider --------------------------------------------------------------------------------------------------------
    def _fetch(self, request):
        """The JSON object of a provider answer; every failure is an OidcError that names no URL and no body."""
        try:
            with self._opener.open(request, timeout=HTTP_TIMEOUT) as response:
                data = response.read(MAX_RESPONSE + 1)
        except urllib.error.HTTPError as error:
            raise OidcError(502, f"the identity provider answered {error.code}")
        except (OSError, ValueError):
            raise OidcError(502, "the identity provider did not answer")
        try:
            parsed = json.loads(data[:MAX_RESPONSE])
        except ValueError:
            raise OidcError(502, "the identity provider's answer is not JSON")
        if not isinstance(parsed, dict):
            raise OidcError(502, "the identity provider's answer is not an object")
        return parsed

    def discovery(self):
        now = self.clock()
        with self._lock:
            if self._discovery and now - self._discovery_at < DISCOVERY_TTL:
                return self._discovery
        doc = self._fetch(urllib.request.Request(self.issuer + "/.well-known/openid-configuration", headers={"Accept": "application/json"}))
        if str(doc.get("issuer", "")).rstrip("/") != self.issuer:
            raise OidcError(502, "the identity provider names another issuer")
        for name in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint"):
            url = doc.get(name)
            if not isinstance(url, str) or not _transport_ok(url) or _origin_of(url) != _origin_of(self.issuer):
                raise OidcError(502, f"the identity provider's {name} is not on the issuer's origin")
        with self._lock:
            self._discovery, self._discovery_at = doc, now
        return doc

    # --- sign in -------------------------------------------------------------------------------------------------------------
    def login_url(self, return_path="/"):
        """The authorization URL to redirect to; remembers the PKCE verifier, the nonce and the return path under a fresh state."""
        doc = self.discovery()
        state, verifier, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(48), secrets.token_urlsafe(16)
        now = self.clock()
        with self._lock:
            for old in [s for s, p in self._pending.items() if p["exp"] <= now]:
                del self._pending[old]
            while len(self._pending) >= PENDING_MAX:
                self._pending.popitem(last=False)
            self._pending[state] = {"verifier": verifier, "nonce": nonce, "ret": safe_return(return_path), "exp": now + PENDING_SECONDS}
        challenge = _b64(hashlib.sha256(verifier.encode("ascii")).digest())
        query = urllib.parse.urlencode({
            "response_type": "code", "client_id": self.client_id, "redirect_uri": self.redirect_uri, "scope": "openid profile",
            "state": state, "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256"})
        return doc["authorization_endpoint"] + ("&" if "?" in doc["authorization_endpoint"] else "?") + query

    def is_admin(self, claims):
        if not self.admin_value:
            return False  # nothing named as admin: nobody is
        value = claims.get(self.admin_claim)
        if isinstance(value, list):
            return self.admin_value in [str(item) for item in value]
        return isinstance(value, str) and value == self.admin_value

    def complete(self, query):
        """Finish a sign-in from the callback's query ({name: [values]}): (cookie value, return path). Raises OidcError."""
        def one(name):
            values = query.get(name) or []
            return values[0] if values and isinstance(values[0], str) else ""
        state = one("state")
        with self._lock:  # single use, checked before anything else is done
            pending = self._pending.pop(state, None) if state else None
        if not pending or pending["exp"] <= self.clock():
            raise OidcError(400, "this sign-in is unknown or has expired: start again")
        if one("error"):
            raise OidcError(400, "the identity provider refused the sign-in")
        code = one("code")
        if not code or len(code) > 4096:
            raise OidcError(400, "the sign-in answer has no code")
        doc = self.discovery()
        form = urllib.parse.urlencode({"grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
                                       "client_id": self.client_id, "code_verifier": pending["verifier"]}).encode()
        try:
            token = self._fetch(urllib.request.Request(doc["token_endpoint"], data=form, method="POST", headers={
                "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}))
        except OidcError:
            raise OidcError(502, "the identity provider did not accept the sign-in")
        access = token.get("access_token")
        if not isinstance(access, str) or not access:
            raise OidcError(502, "the identity provider sent no access token")
        id_claims = self._id_token_claims(token.get("id_token"))
        if id_claims is not None and id_claims.get("nonce") != pending["nonce"]:
            raise OidcError(400, "the sign-in answer is not for this sign-in")
        claims = self._fetch(urllib.request.Request(doc["userinfo_endpoint"], headers={"Authorization": "Bearer " + access, "Accept": "application/json"}))
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub or (id_claims is not None and id_claims.get("sub") != sub):
            raise OidcError(502, "the identity provider's user answer does not match the sign-in")
        name = str(claims.get("name") or claims.get("preferred_username") or sub)[:80]
        return self.issue_session(sub, name, self.is_admin(claims), actor_of(claims)), pending["ret"]

    def issue_session(self, sub, name, admin, actor):
        """The signed cookie value of a new session (8 hours); `actor` is what a pause is recorded under ("oidc:alice", "local:alice")."""
        return self._sign({"sub": sub, "name": name, "admin": bool(admin), "u": actor, "exp": int(self.clock()) + SESSION_SECONDS})

    @staticmethod
    def _id_token_claims(id_token):
        """The ID token's claims (not its signature: it came straight from the token endpoint over TLS, OIDC Core 3.1.3.7), or None when there is none."""
        if not isinstance(id_token, str) or not id_token:
            return None
        try:
            return json.loads(_unb64(id_token.split(".")[1]))
        except (IndexError, ValueError):
            raise OidcError(502, "the identity provider's ID token is not readable")

    # --- the session cookie --------------------------------------------------------------------------------------------------
    def _sign(self, session):
        body = _b64(json.dumps(session, separators=(",", ":"), sort_keys=True).encode())
        return body + "." + _b64(hmac.new(self._key, body.encode("ascii"), hashlib.sha256).digest())

    def verify(self, cookie_value):
        """The session dict of a cookie value, or None when it is unsigned, tampered with or expired."""
        try:
            body, _, signature = cookie_value.partition(".")
            expected = _b64(hmac.new(self._key, body.encode("ascii"), hashlib.sha256).digest())
            if not signature or not hmac.compare_digest(signature, expected):
                return None
            session = json.loads(_unb64(body))
        except (ValueError, UnicodeError, AttributeError):
            return None
        if not isinstance(session, dict) or not isinstance(session.get("exp"), int) or session["exp"] <= self.clock():
            return None
        return session

    def session(self, cookie_header):
        """The valid session of a Cookie header, or None."""
        if not self.active or not cookie_header:
            return None
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(cookie_header)
        except http.cookies.CookieError:
            return None
        morsel = jar.get(COOKIE_NAME)
        return self.verify(morsel.value) if morsel else None

    def set_cookie(self, value):
        return f"{COOKIE_NAME}={value}; Max-Age={SESSION_SECONDS}; Path=/; Secure; HttpOnly; SameSite=Strict"

    def clear_cookie(self):
        return f"{COOKIE_NAME}=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Strict"

    def me(self, cookie_header):
        """What the page needs: {"enabled", "signed_in", "admin", "name"} (no token, no id)."""
        session = self.session(cookie_header)
        return {"enabled": self.active, "oidc": self.enabled, "local": self.local_enabled, "signed_in": bool(session),
                "admin": bool(session and session.get("admin")), "name": session.get("name", "") if session else ""}

    # --- authorization of a change -------------------------------------------------------------------------------------------
    def csrf_ok(self, headers):
        return bool(self.origins) and headers.get("Origin") in self.origins and headers.get(CSRF_HEADER) == CSRF_VALUE

    def pause_entry(self, headers):
        """The key-entry stand-in of a request authenticated by the session cookie: (entry, None), or (None, (status, error, detail))."""
        session = self.session(headers.get("Cookie"))
        if not session:
            return None, (401, "unauthorized", "")
        if not self.csrf_ok(headers):
            return None, (403, "csrf", "the Origin header must be one of this dashboard's origins and X-Requested-With must be 'dashboard'")
        if not session.get("admin"):
            return None, (403, "forbidden", "only an administrator may pause or resume")
        return {"id": session.get("u") or actor_of({"sub": session.get("sub")}), "role": "oidc", "oidc": True}, None


# --- the /oidc/* routes, shared by both services -----------------------------------------------------------------------------
def _page(status, title, body, extra=()):
    text = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">{df_favicon.link()}{extra[0] if extra else ""}</head>'
            f'<body style="font-family:system-ui,sans-serif;margin:2rem">{body}</body></html>').encode("utf-8")
    return status, [("Content-Type", "text/html; charset=utf-8"), ("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer")], text


def route(oidc, raw_path, headers):
    """(status, [(header, value)], body bytes) for a GET of /oidc/login, /oidc/callback, /oidc/logout or /oidc/me; None for any other path."""
    parts = urllib.parse.urlsplit(raw_path)
    if not parts.path.startswith("/oidc/") and parts.path != "/oidc":
        return None
    query = urllib.parse.parse_qs(parts.query)
    if parts.path == "/oidc/me":
        data = json.dumps(oidc.me(headers.get("Cookie"))).encode()
        return 200, [("Content-Type", "application/json"), ("Cache-Control", "no-store")], data
    if parts.path not in ("/oidc/login", "/oidc/callback", "/oidc/logout") or not (oidc.active if parts.path == "/oidc/logout" else oidc.enabled):
        return 404, [("Content-Type", "application/json")], b'{"error":"not-found"}'
    try:
        if parts.path == "/oidc/login":
            url = oidc.login_url((query.get("return") or ["/"])[0])
            return 302, [("Location", url), ("Cache-Control", "no-store"), ("Content-Length", "0")], b""
        if parts.path == "/oidc/logout":
            return 302, [("Location", "/"), ("Set-Cookie", oidc.clear_cookie()), ("Cache-Control", "no-store"), ("Content-Length", "0")], b""
        value, ret = oidc.complete(query)
    except OidcError as error:
        status, hdrs, body = _page(error.status, "Sign-in failed", f'<h1>Sign-in failed</h1><p>{html.escape(error.message)}.</p><p><a href="/oidc/login">Try again</a></p>')
        return status, hdrs, body
    # A page that moves on by itself, not a 302: a SameSite=Strict cookie is withheld from a redirect that continues a cross-site navigation
    target = html.escape(ret, quote=True)
    status, hdrs, body = _page(200, "Signed in", f'<p>Signed in. <a href="{target}">Continue</a></p>', (f'<meta http-equiv="refresh" content="0;url={target}">',))
    return status, hdrs + [("Set-Cookie", oidc.set_cookie(value))], body


# --- the dashboard's shared parts ---------------------------------------------------------------------------------------------
def auth_bar_html(auth):
    """The header's sign-in line for state["auth"] ({"enabled", "signed_in", "admin", "name"}): "" when sign-in is off."""
    if not auth or not auth.get("enabled"):
        return ""
    if auth.get("signed_in"):
        return (f'Signed in as {html.escape(str(auth.get("name", "")))}{"" if auth.get("admin") else " (read only)"} &middot; '
                f'<a href="/oidc/logout">Sign out</a>')
    links = []
    if auth.get("oidc", True):
        links.append('<a href="/oidc/login?return=/">Sign in</a>')
    if auth.get("local"):
        links.append('<a href="/local/login">Sign in with a local account</a>')
    return " &middot; ".join(links)


# The page's script: the sign-in line, and the one function every Pause / Resume call goes through (cookie, no key, the CSRF header)
DASHBOARD_JS = """
function dfAuthBar(a) {
  if (!a || !a.enabled) return '';
  if (a.signed_in) return 'Signed in as ' + escapeHtml(a.name || '') + (a.admin ? '' : ' (read only)') + ' &middot; <a href="/oidc/logout">Sign out</a>';
  const links = [];
  if (a.oidc !== false) links.push('<a href="/oidc/login?return=' + encodeURIComponent(location.pathname) + '">Sign in</a>');
  if (a.local) links.push('<a href="/local/login">Sign in with a local account</a>');
  return links.join(' &middot; ');
}
function dfCanPause(a) { return !!(a && a.admin); }
async function dfPauseCall(method, url, payload) {
  try {
    const res = await fetch(url, { method: method, credentials: 'same-origin', headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'dashboard' },
      body: payload == null ? undefined : JSON.stringify(payload) });
    if (res.status === 401) {
      alert('Your sign-in has ended. Sign in again.');
    } else if (res.status === 403) {
      alert('Only a signed-in administrator may pause or resume.');
    } else if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      alert('Not changed: ' + (err.detail || err.error || res.status));
    }
  } catch (err) {
    alert('The pool did not answer: ' + err);
  }
  fetchState();
}
"""
