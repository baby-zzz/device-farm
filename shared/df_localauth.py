"""Break-glass local sign-in for the device-farm pool dashboards (stdlib only; Python 3.9 on macOS and any Linux python3).

One file in shared/, used by the Android and the iOS pool (like df_config.py and df_oidc.py). It is for the day the OIDC provider is
down or unreachable (or was never configured on that host): an administrator signs in with a **local account, a password and a TOTP code**,
and gets the very same session cookie the OIDC sign-in issues (df_oidc.Oidc.issue_session), so the pause authorization path is unchanged.
It is OFF unless the config key `local_admin` is true, and it is no weaker than a provider sign-in that requires a second factor.

    local = df_localauth.LocalAuth.from_config(config, state_dir)   # keys: local_admin, trusted_proxies; db <state dir>/local-admins.db
    df_localauth.route(local, oidc, "GET"|"POST", self.path, self.headers, body, peer_ip)   # /local/login -> (status, headers, body) | None
    df_localauth.cli(argv, db_path, ...)                              # `local-admin add|list|reset-totp|passwd|unlock|remove`

Accounts are created and changed ONLY on the coordinator's command line (never over the web), as the service account so the file stays its own
(0600): `sudo -u <account> python3 <service script> local-admin add <name>`. The database holds, per account, the scrypt hash and salt
(PBKDF2-HMAC-SHA256 when the Python has no scrypt, e.g. macOS's system LibreSSL), the TOTP secret (RFC 6238: HMAC-SHA1, 30 s, 6 digits, plus and
minus one step; a step that was used is not accepted again), the failure count and the lock.

Protections: a username is locked after 5 failures for 15 minutes (doubling with every further lockout, at most 24 hours; an administrator
lifts it with `unlock`); at most 10 attempts per client address in 15 minutes (in memory; the address is the socket's peer, or the proxy's
X-Real-IP / X-Forwarded-For when the peer is in `trusted_proxies`); one generic "sign-in failed" for every cause, and the same scrypt work for an
unknown user; the form POST needs an Origin equal to public_url's origin or to one of `allowed_origins`, plus a single-use token from the form.
The log has one line per sign-in and per failure (user, address, reason category), never a password or a code.
"""
import base64
import collections
import getpass
import hashlib
import hmac
import html
import ipaddress
import os
import re
import secrets
import sqlite3
import struct
import sys
import threading
import time
import urllib.parse

import df_favicon

DB_NAME = "local-admins.db"
USERNAME = re.compile(r"[A-Za-z0-9._@-]{1,32}")
MIN_PASSWORD = 14
MAX_FIELD = {"username": 64, "password": 256, "code": 16, "token": 128}
MAX_BODY = 4096
MAX_FAILURES = 5
LOCK_BASE, LOCK_MAX = 15 * 60, 24 * 3600
IP_LIMIT, IP_WINDOW, IP_TRACKED = 10, 15 * 60, 4096
TOKEN_SECONDS, TOKEN_MAX = 600, 256
TOTP_STEP, TOTP_DIGITS = 30, 6
SCRYPT = (2 ** 15, 8, 1)
PBKDF2_ITERATIONS = 600000
GENERIC = "Sign-in failed."

SCHEMA = """CREATE TABLE IF NOT EXISTS admins (
  username TEXT PRIMARY KEY,
  pw_hash BLOB NOT NULL,
  pw_salt BLOB NOT NULL,
  kdf TEXT NOT NULL,
  totp_secret TEXT NOT NULL,
  created REAL NOT NULL,
  last_login REAL,
  failed_count INTEGER NOT NULL DEFAULT 0,
  locked_until REAL NOT NULL DEFAULT 0,
  last_totp_step INTEGER NOT NULL DEFAULT 0,
  lockouts INTEGER NOT NULL DEFAULT 0
)"""


# --- passwords and TOTP --------------------------------------------------------------------------------------------------------
def default_kdf():
    if hasattr(hashlib, "scrypt"):
        return "scrypt:%d:%d:%d" % SCRYPT
    return "pbkdf2-sha256:%d" % PBKDF2_ITERATIONS


def hash_password(password, salt, kdf):
    """The derived key of a password under a kdf string ("scrypt:n:r:p" or "pbkdf2-sha256:iterations"): 32 bytes."""
    raw = password.encode("utf-8")
    parts = kdf.split(":")
    if parts[0] == "scrypt" and len(parts) == 4 and hasattr(hashlib, "scrypt"):
        n, r, p = (int(x) for x in parts[1:])
        return hashlib.scrypt(raw, salt=salt, n=n, r=r, p=p, maxmem=256 * 1024 * 1024, dklen=32)
    if parts[0] == "pbkdf2-sha256" and len(parts) == 2:
        return hashlib.pbkdf2_hmac("sha256", raw, salt, int(parts[1]), dklen=32)
    raise ValueError("this Python cannot compute the password hash kdf " + kdf)


def new_totp_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii")  # 20 random bytes, 32 base32 characters


def totp_code(secret_b32, step, digits=TOTP_DIGITS):
    """RFC 6238 / RFC 4226 code (HMAC-SHA1) of a counter value."""
    key = base64.b32decode(secret_b32.upper() + "=" * (-len(secret_b32) % 8))
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10 ** digits).zfill(digits)


def check_totp(secret_b32, code, now, last_step):
    """(matched step or None, reason): the code is compared with the previous, current and next 30 s step, every one (no early exit); a step that
    is not newer than `last_step` is a replay."""
    current = int(now // TOTP_STEP)
    matched = None
    for step in (current - 1, current, current + 1):
        if hmac.compare_digest(totp_code(secret_b32, step), code):
            matched = step
    if matched is None:
        return None, "bad-code"
    if matched <= last_step:
        return None, "replay"
    return matched, ""


def otpauth_uri(username, secret_b32, issuer):
    label = urllib.parse.quote(f"{issuer}:{username}", safe="")
    return (f"otpauth://totp/{label}?secret={secret_b32}&issuer={urllib.parse.quote(issuer, safe='')}"
            f"&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_STEP}")


def client_ip(peer, headers, trusted=()):
    """The client address for the rate limit: the socket's peer, or the proxy's X-Real-IP / last X-Forwarded-For entry when the peer is a trusted proxy."""
    if peer in trusted:
        for value in (headers.get("X-Real-IP"), (headers.get("X-Forwarded-For") or "").split(",")[-1].strip()):
            try:
                return str(ipaddress.ip_address((value or "").strip()))
            except ValueError:
                continue
    return peer or "unknown"


def _clean(text, limit=40):
    return re.sub(r"[^A-Za-z0-9._@-]", "_", str(text))[:limit]


# --- the store and the checks --------------------------------------------------------------------------------------------------
class LocalAuth:
    def __init__(self, db_path, enabled=False, clock=time.time, trusted_proxies=(), log=None):
        self.db_path = db_path
        self.enabled = bool(enabled)
        self.clock = clock
        self.trusted_proxies = tuple(trusted_proxies or ())
        self.log = log or (lambda line: sys.stderr.write(line + "\n"))
        self._lock = threading.Lock()
        self._ips = collections.OrderedDict()  # address -> [attempt times]
        self._tokens = collections.OrderedDict()  # form nonce -> expiry
        self._dummy_salt = secrets.token_bytes(16)
        self._dummy_secret = new_totp_secret()

    @classmethod
    def from_config(cls, config, state_dir, log=None):
        local = cls(os.path.join(state_dir, DB_NAME), config.get("local_admin", False), trusted_proxies=config.get("trusted_proxies") or (), log=log)
        if local.enabled and not local.names():
            local.log(f"local sign-in is on but {local.db_path} has no account: create one with `local-admin add <name>`")
        return local

    # storage
    def connect(self, create=False):
        """A connection (autocommit off by hand: BEGIN IMMEDIATE where it writes); the file is created 0600 and kept 0600. None if it does not exist."""
        if not os.path.exists(self.db_path):
            if not create:
                return None
            os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
            os.close(os.open(self.db_path, os.O_CREAT | os.O_RDWR, 0o600))
        os.chmod(self.db_path, 0o600)
        conn = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute(SCHEMA)
        return conn

    def names(self):
        conn = self.connect()
        if conn is None:
            return []
        try:
            return [row["username"] for row in conn.execute("SELECT username FROM admins ORDER BY username")]
        finally:
            conn.close()

    # form nonces (the CSRF token tied to a server-side nonce)
    def new_token(self):
        now = self.clock()
        with self._lock:
            for old in [t for t, exp in self._tokens.items() if exp <= now]:
                del self._tokens[old]
            while len(self._tokens) >= TOKEN_MAX:
                self._tokens.popitem(last=False)
            token = secrets.token_urlsafe(24)
            self._tokens[token] = now + TOKEN_SECONDS
        return token

    def use_token(self, token):
        with self._lock:  # single use
            exp = self._tokens.pop(token, None) if token else None
        return exp is not None and exp > self.clock()

    # per-address limit
    def ip_allowed(self, ip):
        now = self.clock()
        with self._lock:
            attempts = [t for t in self._ips.pop(ip, []) if now - t < IP_WINDOW]
            allowed = len(attempts) < IP_LIMIT
            if allowed:
                attempts.append(now)
            self._ips[ip] = attempts
            while len(self._ips) > IP_TRACKED:
                self._ips.popitem(last=False)
            return allowed

    def authenticate(self, username, password, code, ip):
        """(True, "") or (False, reason category). The same work for every outcome: one password hash, one TOTP comparison, whoever the user is."""
        if not self.ip_allowed(ip):
            return False, "ip-limited"
        now = self.clock()
        conn = self.connect() if USERNAME.fullmatch(username or "") else None
        try:
            row = None
            if conn is not None:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM admins WHERE username = ?", (username,)).fetchone()
            kdf = row["kdf"] if row else default_kdf()
            derived = hash_password(password, row["pw_salt"] if row else self._dummy_salt, kdf)
            password_ok = hmac.compare_digest(derived, row["pw_hash"] if row else bytes(32)) and row is not None
            step, code_reason = check_totp(row["totp_secret"] if row else self._dummy_secret, code, now, row["last_totp_step"] if row else 0)
            if row is None:
                return False, "unknown-user"
            if row["locked_until"] > now:
                return False, "locked"
            if password_ok and step is not None:
                conn.execute("UPDATE admins SET failed_count = 0, lockouts = 0, locked_until = 0, last_login = ?, last_totp_step = ? WHERE username = ?",
                             (now, step, username))
                return True, ""
            failed = row["failed_count"] + 1
            locked_until, lockouts, reason = row["locked_until"], row["lockouts"], "bad-password" if not password_ok else code_reason
            if failed >= MAX_FAILURES:
                locked_until, lockouts, failed = now + min(LOCK_BASE * 2 ** lockouts, LOCK_MAX), lockouts + 1, 0
                reason = "lockout:" + reason
            conn.execute("UPDATE admins SET failed_count = ?, locked_until = ?, lockouts = ? WHERE username = ?", (failed, locked_until, lockouts, username))
            return False, reason
        finally:
            if conn is not None:
                if conn.in_transaction:
                    conn.execute("COMMIT")
                conn.close()

    # --- the account commands (the command line only) ---------------------------------------------------------------------
    def add(self, username, password, secret=None):
        """Create an account: returns its TOTP secret (base32). Raises ValueError (bad name or password) or KeyError (exists)."""
        if not USERNAME.fullmatch(username):
            raise ValueError("a user name is 1 to 32 letters, digits and . _ @ -")
        self.check_password(username, password)
        salt, kdf, secret = secrets.token_bytes(16), default_kdf(), secret or new_totp_secret()
        conn = self.connect(create=True)
        try:
            try:
                conn.execute("INSERT INTO admins (username, pw_hash, pw_salt, kdf, totp_secret, created) VALUES (?, ?, ?, ?, ?, ?)",
                             (username, hash_password(password, salt, kdf), salt, kdf, secret, self.clock()))
            except sqlite3.IntegrityError:
                raise KeyError(username)
        finally:
            conn.close()
        return secret

    @staticmethod
    def check_password(username, password):
        if len(password) < MIN_PASSWORD:
            raise ValueError(f"the password must have at least {MIN_PASSWORD} characters")
        if len(password) > MAX_FIELD["password"]:
            raise ValueError(f"the password is at most {MAX_FIELD['password']} characters")
        if password.lower() == username.lower():
            raise ValueError("the password must not be the user name")

    def _update(self, username, sql, params):
        conn = self.connect()
        if conn is None:
            raise KeyError(username)
        try:
            cursor = conn.execute(sql, params)
            if cursor.rowcount != 1:
                raise KeyError(username)
        finally:
            conn.close()

    def set_password(self, username, password):
        self.check_password(username, password)
        salt, kdf = secrets.token_bytes(16), default_kdf()
        self._update(username, "UPDATE admins SET pw_hash = ?, pw_salt = ?, kdf = ?, failed_count = 0 WHERE username = ?",
                     (hash_password(password, salt, kdf), salt, kdf, username))

    def reset_totp(self, username):
        secret = new_totp_secret()
        self._update(username, "UPDATE admins SET totp_secret = ?, last_totp_step = 0 WHERE username = ?", (secret, username))
        return secret

    def unlock(self, username):
        self._update(username, "UPDATE admins SET failed_count = 0, locked_until = 0, lockouts = 0 WHERE username = ?", (username,))

    def remove(self, username):
        self._update(username, "DELETE FROM admins WHERE username = ?", (username,))

    def listing(self):
        conn = self.connect()
        if conn is None:
            return []
        try:
            return [dict(row) for row in conn.execute("SELECT username, created, last_login, failed_count, locked_until FROM admins ORDER BY username")]
        finally:
            conn.close()


# --- the web form --------------------------------------------------------------------------------------------------------------
def _page(status, body, extra_headers=(), refresh=""):
    text = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Sign in</title>'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">{df_favicon.link()}{refresh}</head>'
            f'<body style="font-family:system-ui,sans-serif;margin:2rem;max-width:26rem">{body}</body></html>').encode("utf-8")
    headers = [("Content-Type", "text/html; charset=utf-8"), ("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer"),
               ("X-Frame-Options", "DENY"),
               ("Content-Security-Policy", "default-src 'none'; " + df_favicon.csp_img() + "style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")]
    return status, headers + list(extra_headers), text


def form_page(local, message="", status=200, extra_headers=()):
    token = html.escape(local.new_token(), quote=True)
    note = f'<p style="color:#b00020">{html.escape(message)}</p>' if message else ""
    body = (f'<h1>Sign in with a local account</h1>{note}'
            '<form method="post" action="/local/login" autocomplete="off">'
            f'<input type="hidden" name="token" value="{token}">'
            '<p><label>User name<br><input name="username" required maxlength="64" autocapitalize="none" autocomplete="username"></label></p>'
            '<p><label>Password<br><input name="password" type="password" required maxlength="256" autocomplete="current-password"></label></p>'
            '<p><label>6-digit code<br><input name="code" required inputmode="numeric" pattern="[0-9 ]{6,7}" maxlength="7" autocomplete="one-time-code"></label></p>'
            '<p><button type="submit">Sign in</button> <a href="/">Cancel</a></p></form>')
    return _page(status, body, extra_headers)


def read_limited(headers, rfile):
    """The request body, or None when its Content-Length is missing, bad or above MAX_BODY."""
    try:
        length = int(headers.get("Content-Length", "0") or 0)
    except ValueError:
        return None
    if length <= 0 or length > MAX_BODY:
        return None
    return rfile.read(length)


def route(local, oidc, method, raw_path, headers, body, peer_ip):
    """(status, [(header, value)], body bytes) for GET and POST /local/login; None for any other path. `body` is the POST body (bytes) or None
    when it was missing or too large."""
    path = urllib.parse.urlsplit(raw_path).path
    if path != "/local/login":
        return None
    if not local or not local.enabled or method not in ("GET", "POST"):
        return 404, [("Content-Type", "application/json")], b'{"error":"not-found"}'
    ip = client_ip(peer_ip, headers, local.trusted_proxies)
    if method == "GET":
        return form_page(local)
    # POST: the origin first, then the form's own token, then the factors
    if headers.get("Origin") not in oidc.origins:
        local.log(f"local-login refused user=- ip={ip} reason=csrf-origin")
        return _page(403, "<h1>Refused</h1><p>This request did not come from the dashboard.</p>")
    if body is None:
        return _page(413, "<h1>Refused</h1><p>The request is too large.</p>", [("Connection", "close")])
    try:
        form = urllib.parse.parse_qs(body.decode("utf-8"), keep_blank_values=True)
    except (UnicodeError, ValueError):
        form = {}
    values = {}
    for name, limit in MAX_FIELD.items():
        one = (form.get(name) or [""])[0]
        values[name] = one if isinstance(one, str) and len(one) <= limit else ""
    username = values["username"]
    if not local.use_token(values["token"]):
        local.log(f"local-login refused user={_clean(username)} ip={ip} reason=csrf-token")
        return form_page(local, "The form expired. Try again.", 403)
    code = re.sub(r"\s", "", values["code"])
    ok, reason = local.authenticate(username, values["password"], code, ip)
    if not ok:
        local.log(f"local-login failed user={_clean(username)} ip={ip} reason={reason}")
        return form_page(local, GENERIC, 429 if reason == "ip-limited" else 401)
    actor = "local:" + username
    local.log(f"local-login ok user={_clean(username)} ip={ip}")
    cookie = oidc.set_cookie(oidc.issue_session(actor, actor, True, actor))
    # a page that moves on by itself, not a 302: a SameSite=Strict cookie is withheld from a redirect that continues a cross-site navigation
    return _page(200, '<p>Signed in. <a href="/">Continue</a></p>', [("Set-Cookie", cookie)], '<meta http-equiv="refresh" content="0;url=/">')


# --- the command line ----------------------------------------------------------------------------------------------------------
USAGE = "usage: local-admin add|list|reset-totp|passwd|unlock|remove [name]"


def _show_secret(username, secret, issuer, out):
    out.write("\nAdd this to an authenticator app (shown once; it is not stored anywhere but the database):\n")
    out.write(f"  {otpauth_uri(username, secret, issuer)}\n  secret (base32): {secret}\n")


def cli(argv, db_path, issuer="Device Farm pool", getpass_fn=getpass.getpass, out=None, err=None, require_tty=True, check_owner=True, clock=time.time):
    """`local-admin <command> [name]`; returns the exit code. The password is asked twice with no echo; the TOTP secret goes to the terminal only."""
    out, err = out or sys.stdout, err or sys.stderr
    local = LocalAuth(db_path, True, clock=clock)
    if len(argv) < 1 or argv[0] not in ("add", "list", "reset-totp", "passwd", "unlock", "remove") or len(argv) != (1 if argv[0] == "list" else 2):
        err.write(USAGE + "\n")
        return 2
    command, name = argv[0], (argv[1] if len(argv) > 1 else "")
    if check_owner and hasattr(os, "geteuid"):
        if os.path.exists(db_path):
            if os.stat(db_path).st_uid != os.geteuid():
                err.write(f"{db_path} belongs to another account: run this as the service account (sudo -u <account> ...) so the file stays its own\n")
                return 1
        elif os.geteuid() == 0:
            err.write("refusing to create the database as root: run this as the service account (sudo -u <account> ...)\n")
            return 1
    secret_shown = command in ("add", "reset-totp")
    if secret_shown and require_tty and not out.isatty():
        err.write("the TOTP secret is shown on a terminal only: run this in an interactive shell\n")
        return 1
    try:
        if command == "list":
            for row in local.listing():
                lock = "locked until " + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(row["locked_until"])) if row["locked_until"] > clock() else "not locked"
                last = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(row["last_login"])) if row["last_login"] else "never"
                out.write(f"{row['username']}\tlast sign-in {last}\t{lock}\n")
            return 0
        if command in ("add", "passwd"):
            password = getpass_fn("Password (at least %d characters): " % MIN_PASSWORD)
            if password != getpass_fn("Password again: "):
                err.write("the two passwords differ\n")
                return 1
            if command == "add":
                secret = local.add(name, password)
                out.write(f"added {name}\n")
                _show_secret(name, secret, issuer, out)
            else:
                local.set_password(name, password)
                out.write(f"password of {name} changed\n")
        elif command == "reset-totp":
            secret = local.reset_totp(name)
            out.write(f"new TOTP secret for {name}; the old authenticator entry no longer works\n")
            _show_secret(name, secret, issuer, out)
        elif command == "unlock":
            local.unlock(name)
            out.write(f"{name} unlocked\n")
        else:
            local.remove(name)
            out.write(f"removed {name}\n")
    except KeyError:
        err.write(f"{name}: {'already exists' if command == 'add' else 'no such account'}\n")
        return 1
    except ValueError as error:
        err.write(f"refused: {error}\n")
        return 1
    return 0
