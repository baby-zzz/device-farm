"""The dashboard's icon, shared by the Android and the iOS pool (like df_config.py and df_oidc.py).

This repository ships no icon: a project names its own image file in the `favicon` setting. At start-up the service calls
`configure(path)`, which validates the file and keeps its bytes in memory (a changed file needs a restart). Without a path nothing
changes: no route, no <link> in any page.

    df_favicon.configure(cfg["favicon"])     # raises df_config.ConfigError naming the key
    df_favicon.link()                        # '<link rel="icon" href="/favicon.ico">' or "" (put in every HTML page's head)
    df_favicon.csp_img()                     # "img-src 'self'; " or "" (for a page with a Content-Security-Policy)
    df_favicon.route(path)                   # (200, headers, bytes) for GET /favicon.ico when set, else None
"""
import os
import stat

from df_config import ConfigError

MAX_BYTES = 1024 * 1024
TYPES = {".ico": "image/x-icon", ".png": "image/png", ".svg": "image/svg+xml", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif"}
LINK = '<link rel="icon" href="/favicon.ico">'

_icon = None  # (content type, bytes) once configured


def read(path):
    """(content type, bytes) of the icon file `path`, or raises ConfigError: a regular readable file of at most 1 MB that is not group- or
    world-writable, with an extension of TYPES."""
    ctype = TYPES.get(os.path.splitext(path)[1].lower())
    if ctype is None:
        raise ConfigError(f"favicon: {path} must end in one of {', '.join(sorted(TYPES))}")
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as error:
        raise ConfigError(f"favicon: {path} cannot be read ({error.strerror or error})")
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError(f"favicon: {path} is not a regular file")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise ConfigError(f"favicon: {path} is writable by group or others")
        if st.st_size > MAX_BYTES:
            raise ConfigError(f"favicon: {path} is larger than {MAX_BYTES} bytes")
        data = f.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ConfigError(f"favicon: {path} is larger than {MAX_BYTES} bytes")
    return ctype, data


def configure(path):
    """Validates and loads the icon (a "" path switches it off). Raises ConfigError."""
    global _icon
    _icon = read(path) if path else None


def enabled():
    return _icon is not None


def link():
    return LINK if _icon else ""


def csp_img():
    return "img-src 'self'; " if _icon else ""


def route(path):
    """(status, [(header, value)], body) for GET /favicon.ico when an icon is set, else None (the caller's normal routing goes on)."""
    if _icon is None or path != "/favicon.ico":
        return None
    ctype, data = _icon
    return 200, [("Content-Type", ctype), ("Content-Length", str(len(data))), ("Cache-Control", "public, max-age=86400"),
                 ("X-Content-Type-Options", "nosniff")], data
