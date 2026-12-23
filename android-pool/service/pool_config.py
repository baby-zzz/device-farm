"""The Android pool's configuration: every key with its built-in generic default (no project's names, hosts or paths: a project's values
are in its own config file, CONFIG.md lists every key), loaded through
df_config (precedence: defaults < config file < DF_ANDROID_<KEY> environment; the old BZ_AP_<KEY> names still work, see legacy_compat()).
README "Configuration" lists the keys. The service (android_pool_service.py), its runner (emulator_pool.py) and the worker client
(pool_workers.py) read the same file, so a key means the same everywhere."""
import importlib.util
import os
import re
import stat
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
for _d in (HERE, os.path.join(HERE, "..", "..", "shared")):  # the shared modules: ../../shared in a checkout, next to this file once installed
    _d = os.path.abspath(_d)
    if os.path.isdir(_d) and _d not in sys.path:
        sys.path.insert(0, _d)

import df_config
from df_config import ConfigError  # noqa: F401  (re-exported)

PREFIX = "DF_ANDROID_"
CONFIG_ENV = "DF_ANDROID_CONFIG"


def legacy_compat():
    """COMPATIBILITY with the first private deployment's service definitions (delete this function and its callers when no host sets a
    BZ_AP_* variable any more). Every legacy name of the Android pool is here:
    prefix  - BZ_AP_<KEY> is read when DF_ANDROID_<KEY> is unset (also for plugin settings);
    home    - BZ_AP_HOME is the state directory (the key `state_dir` never had a BZ_AP_STATE_DIR);
    forward - the service passes these prefixes to the runner it starts, except `secret` (the keys file) and `drop` (the runner's state
              comes from the new name)."""
    return {"prefix": "BZ_AP_", "home": "BZ_AP_HOME", "forward": ("BZ_AP_", PREFIX), "secret": ("BZ_AP_KEYS", PREFIX + "KEYS"), "drop": ("BZ_AP_STATE",)}


LEGACY_PREFIX = legacy_compat()["prefix"]

DEFAULTS = {
    # --- the service -----------------------------------------------------------------------------------------------------------
    "state_dir": "/var/lib/device-farm/android-pool",  # the service's home (legacy name: see legacy_compat()); pool.conf is looked up here
    "state": "",  # the runner's state (AVDs, durations, memory guard); "" = <state_dir>/pool for the service, ~/.device-farm-android-pool for a bare runner
    "listen": "0.0.0.0:8444",
    "tls": True,
    "cert": "",  # "" = <state_dir>/tls/cert.pem
    "tls_key": "",  # "" = <state_dir>/tls/key.pem
    "keys": "",  # "" = <state_dir>/keys.json
    "repo": "",  # the git URL commits are fetched from (required for runs of commits; uploads need none)
    "branch": "main",
    "ssh_key": "",  # the read-only deploy key; "" = the service account's default ssh identity
    "run_timeout": 1800,
    "keep_runs": 10,
    "fetch_timeout": 120,
    "max_queue": 8,
    "memo_keep": 20,
    "pool_size": 3,
    "usb_devices": [],
    "power_links": {},  # {worker label: adb serial of a phone on this coordinator}: the worker gets no new tests while that phone rests (README "Power link")
    "idle_stop": 900,
    "runner": f"{sys.executable} {os.path.join(HERE, 'emulator_pool.py')}",
    "dispatch_hosts": "",
    "worker_key_file": "",  # "" = <state_dir>/worker-key
    "worker_cacert": "",  # "" = <state_dir>/worker-cert.pem
    "host_label": "",  # "" = this host's short name
    "metrics_file": "",
    "metrics_prefix": "df_android_pool",  # the textfile metrics' name prefix
    "dashboard_title": "Android Device Pool",
    "favicon": "",  # a path to the dashboard's icon (.ico .png .svg .jpg .jpeg .gif, at most 1 MB, not group- or world-writable); "" = none (CONFIG.md "favicon")
    # --- dashboard sign-in (README "Signing in"; df_oidc.py): "" = off, no buttons and no sign-in link ---------------------------
    "oidc_issuer": "",  # the provider's issuer URL, e.g. https://id.example.com/realms/farm
    "oidc_client_id": "device-farm-dashboard",  # a public client (PKCE, no secret)
    "oidc_admin_claim": "groups",  # the userinfo claim that says who is an administrator ...
    "oidc_admin_value": "",  # ... and the value it must contain ("" = nobody)
    "public_url": "",  # this service's external base URL (the redirect URI is built from it, never from the Host header)
    "local_admin": False,  # the break-glass local sign-in (username, password, TOTP; README "Break-glass local sign-in", df_localauth.py)
    "allowed_origins": [],  # extra exact origins accepted for the sign-in form and for the cookie-authenticated pause calls (the direct https address)
    "trusted_proxies": [],  # peers whose X-Real-IP / X-Forwarded-For is believed for the sign-in rate limit (the reverse proxy)
    "phone_every": 30.0,
    "worker_poll": 1.0,
    # --- what is tested and how it is built (the project) ---------------------------------------------------------------------
    "project_dir": "android",  # the Gradle project's directory in the repository
    "e2e_paths": [],  # what the tests read: the content key's inputs and all an upload may hold (repository-relative); [] = project_dir
    "key_scheme": "device-farm-android-v1",  # first line of the content key: a new string re-tests everything
    "test_sources": "",  # where the e2e tests are discovered (repository-relative); "" = <project_dir>/app/src/androidTest/
    "build_tasks": ["assembleDebug", "assembleDebugAndroidTest"],
    "apk": "app/build/outputs/apk/debug/app-debug.apk",  # relative to project_dir
    "test_apk": "app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk",
    "app_id": "",  # the application id the test APK must instrument (required to run e2e tests)
    "unit_class": "AndroidUnitTests",
    "unit_tasks": ["testDebugUnitTest"],
    "unit_results": "build/test-results/testDebugUnitTest",
    "unit_coverage_xml": "",  # relative to project_dir; "" = no coverage report is collected
    "unit_properties": [],  # extra Gradle arguments of the unit build; {unit_forks}, {unit_heap} and {state} are filled in
    # --- the emulators / ReDroid ---------------------------------------------------------------------------------------------
    "resource_prefix": "dfpool",  # AVD names (<prefix>-<i>) and the ready snapshot (<prefix>-ready)
    "driver": "emulator",
    "redroid_port_base": 5565,
    "redroid_prefix": "dfpool-redroid",
    "redroid_image": "redroid/redroid:13.0.0-latest",
    "port_base": 5600,
    "image": "system-images;android-35;google_apis;arm64-v8a",
    "device": "pixel_7",
    "ram_mb": "2048",
    "cores": "2",
    "gpu": "swiftshader_indirect",
    "camera": "virtualscene",
    "nice": 5,
    "attempts": 2,
    "min_timeout": 120.0,
    "max_timeout": 600.0,
    "probe_every": 20.0,
    "boot_timeout": 240.0,
    "gradle_workers": "6",
    "gradle_xmx": "3g",
    "unit_forks": "2",
    "unit_heap": "1g",
    "max_infra": 3,
    "overload_rest": 30.0,
    "guard_file": "",
    "gate_every": 2.0,
    "session_idle": 120.0,
    "session_apk_wait": 1500.0,
    "phone_battery_low": 50.0,
    "phone_battery_resume": 80.0,
    "phone_hot_c": 42.0,
    "phone_cool_c": 37.0,
    "phone_check_every": 30.0,
    "phone_charge_below": 90.0,
    "phone_hold_min": 70.0,
    "phone_fault_grace": 60.0,
    "phone_reattach_tries": 2,
    "phone_reattach_every": 300.0,
    # --- plugins (CONFIG.md "Plugins"): project-specific behaviour that is not a value, loaded from a root-owned directory -----------
    "plugins": [],  # module names (files <name>.py in plugin_dir); [] = none
    "plugin_dir": "",  # "" = <code dir>/plugins
    "plugin_config": {},  # {plugin name: {its own settings}}: a plugin validates its section itself
    # --- hooks (README "Configuration") ----------------------------------------------------------------------------------------
    "hooks_dir": "",  # "" = <state_dir>/hooks.d
    "hook_timeout": 300.0,
}


def _defaults(environ=None):
    """DEFAULTS, with the state directory of the legacy home variable when it is set (legacy_compat())."""
    environ = os.environ if environ is None else environ
    defaults = dict(DEFAULTS)
    home = legacy_compat()["home"]
    if environ.get(home):
        defaults["state_dir"] = environ[home]
    return defaults


def load(environ=None):
    """The Android pool's configuration (a dict of every key; "" paths are filled in from state_dir). Raises ConfigError."""
    defaults = _defaults(environ)
    cfg = df_config.load(defaults, PREFIX, LEGACY_PREFIX, CONFIG_ENV, environ)
    home = os.path.expanduser(cfg["state_dir"])
    cfg["state_dir"] = home
    for key, name in (("cert", os.path.join("tls", "cert.pem")), ("tls_key", os.path.join("tls", "key.pem")), ("keys", "keys.json"),
                      ("worker_key_file", "worker-key"), ("worker_cacert", "worker-cert.pem"), ("hooks_dir", "hooks.d")):
        if not cfg[key]:
            cfg[key] = os.path.join(home, name)
    if not cfg["plugin_dir"]:
        cfg["plugin_dir"] = os.path.join(HERE, "plugins")
    if not cfg["test_sources"]:
        cfg["test_sources"] = cfg["project_dir"].rstrip("/") + "/app/src/androidTest/"
    if not cfg["e2e_paths"]:
        cfg["e2e_paths"] = [cfg["project_dir"]]
    return cfg


def load_or_exit():
    try:
        return load()
    except ConfigError as error:
        raise SystemExit(f"android-pool: configuration: {error}")


def config_file(environ=None):
    """The config file in use (None without one): handed to the runner so that it reads the file the service read."""
    return df_config.config_path(_defaults(environ), PREFIX, LEGACY_PREFIX, CONFIG_ENV, environ)


# --- hooks ---------------------------------------------------------------------------------------------------------------------
def hook_path(cfg, name, log=print, uid=None):
    """The executable hooks.d/<name>, or None (absent, or unsafe: not owned by root or the service account, or writable by group or
    others; the reason is logged). The hooks directory must be safe in the same way."""
    uid = os.geteuid() if uid is None else uid
    directory = cfg["hooks_dir"]
    path = os.path.join(directory, name)
    try:
        dstat, fstat = os.stat(directory), os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(fstat.st_mode) or not os.access(path, os.X_OK):
        log(f"hook {name}: {path} is not an executable file: skipped")
        return None
    for what, st in ((path, fstat), (directory, dstat)):
        if st.st_uid not in (0, uid):
            log(f"hook {name}: {what} is owned by neither root nor the service account: skipped")
            return None
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            log(f"hook {name}: {what} is writable by group or others: skipped")
            return None
    return path


def run_hook(cfg, name, extra_env=None, log=print, uid=None):
    """Runs hooks.d/<name> with a fixed argv (the file alone, no shell), the service's environment plus `extra_env`, and cfg's
    hook_timeout. Returns False when there is no (safe) hook, True when it ran and exited 0; raises RuntimeError on a non-zero exit
    or a timeout (the caller treats that as an infrastructure failure)."""
    path = hook_path(cfg, name, log, uid)
    if path is None:
        return False
    env = dict(os.environ)
    env.update(extra_env or {})
    log(f"hook {name}: running {path}")
    try:
        done = subprocess.run([path], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=cfg["hook_timeout"], cwd=cfg["hooks_dir"])
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"hook {name} did not finish within {cfg['hook_timeout']:.0f} s")
    except OSError as error:
        raise RuntimeError(f"hook {name} could not run: {error}")
    tail = (done.stdout or b"").decode("utf-8", "replace").strip()[-300:]
    if done.returncode != 0:
        raise RuntimeError(f"hook {name} exited {done.returncode}: {tail}")
    return True


# --- plugins (CONFIG.md "Plugins") -----------------------------------------------------------------------------------------------
PLUGIN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,40}")


def _safe(path, st, uid):
    """None when `path` (its stat `st`) is owned by root or the service account and writable by neither group nor others, else why not."""
    if st.st_uid not in (0, uid):
        return f"{path} is owned by neither root nor the service account"
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return f"{path} is writable by group or others"
    return None


def load_plugins(cfg, uid=None):
    """The modules named in cfg["plugins"], imported from cfg["plugin_dir"]/<name>.py. Plugin code runs inside the service, so the
    directory and each file must be root-owned or the service account's and writable by nobody else; a configured plugin that is
    missing or unsafe is an error (the service does not start without what it was configured to have). Raises ConfigError."""
    uid = os.geteuid() if uid is None else uid
    modules = []
    directory = cfg["plugin_dir"]
    for name in cfg["plugins"]:
        if not PLUGIN_NAME.fullmatch(name):
            raise ConfigError(f"plugins: {name!r} is not a module name")
        path = os.path.join(directory, name + ".py")
        try:
            problems = [_safe(p, os.stat(p), uid) for p in (directory, path)]
        except OSError:
            raise ConfigError(f"plugins: {path} does not exist")
        problems = [p for p in problems if p]
        if problems:
            raise ConfigError(f"plugins: {problems[0]}")
        spec = importlib.util.spec_from_file_location(f"df_plugin_{name}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.PLUGIN_NAME = name
        modules.append(module)
    return modules


def plugin_settings(cfg, name, defaults, environ=None):
    """A plugin's settings: `defaults` (the plugin's own dict, whose types decide how values are read), then cfg["plugin_config"][name],
    then the environment (DF_ANDROID_<NAME>_<KEY>, and the legacy name of legacy_compat()). A key the plugin does not know is an error."""
    environ = os.environ if environ is None else environ
    given = (cfg.get("plugin_config") or {}).get(name, {})
    if not isinstance(given, dict):
        raise ConfigError(f"plugin_config.{name}: a JSON object is needed")
    unknown = sorted(set(given) - set(defaults))
    if unknown:
        raise ConfigError(f"plugin_config.{name}: unknown keys: {', '.join(unknown)}")
    out = dict(defaults)
    for key, value in given.items():
        out[key] = df_config._coerce(f"{name}.{key}", value, defaults[key], "plugin_config")
    for key, default in defaults.items():
        value, var = df_config._env_value(environ, PREFIX, LEGACY_PREFIX, f"{name}_{key}")
        if value is not None and not (value == "" and not isinstance(default, (str, list))):
            out[key] = df_config._coerce(f"{name}.{key}", value, default, var)
    return out
