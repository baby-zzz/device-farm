"""Configuration for the device-farm pool services (stdlib only; Python 3.9 on macOS and any Linux python3).

load(defaults, prefix, legacy_prefix, config_path_env, environ=None, state_dir=None, legacy_names=None) -> dict

The built-in `defaults` dict names every key the service knows and gives its default; the default's type decides how a value from
the file or the environment is read (int, float, bool, list, str). Precedence, lowest to highest:

    defaults  <  JSON config file  <  environment

A key `foo_bar` is read from the environment as `<prefix>FOO_BAR` (e.g. DF_ANDROID_FOO_BAR); when that is unset, the legacy name
`<legacy_prefix>FOO_BAR` is honoured (the names the services had before this module); `legacy_names` {key: variable} names the
keys whose old variable does not follow that pattern. The prefixes may be given with or without a trailing "_".

The config file is the path in the environment variable `config_path_env`, else `<state_dir>/pool.conf` when it exists, else none
(the `state_dir` argument, else the defaults' key `state_dir`, itself settable from the environment). It is one JSON object; a key the defaults do
not know is an error that lists every such key, so a typo never passes silently. A path given in the environment that does not exist
is an error too.

Lists come from a JSON array or from a string split on commas and white space. Dicts come from a JSON object. Booleans read 1/0, true/false, yes/no, on/off.
An empty environment value of a number or boolean is ignored; an empty string stays a string.
"""
import json
import os
import re


class ConfigError(SystemExit):
    """The configuration is wrong; the message says what. A SystemExit, so an uncaught one stops the service with that message."""


_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


def _prefix(text):
    return text if (not text or text.endswith("_")) else text + "_"


def _env_name(prefix, key):
    return _prefix(prefix) + key.upper()


def _coerce(key, value, default, source):
    """`value` (from JSON or an environment string) read as the type of `default`."""
    try:
        if isinstance(default, bool):
            if isinstance(value, bool):
                return value
            text = str(value).strip().lower()
            if text in _TRUE:
                return True
            if text in _FALSE:
                return False
            raise ValueError("a boolean is 1/0 or true/false")
        if isinstance(default, int):
            if isinstance(value, bool):
                raise ValueError("a whole number is needed")
            if isinstance(value, float) and value != int(value):
                raise ValueError("a whole number is needed")
            return int(value) if not isinstance(value, str) else int(value.strip())
        if isinstance(default, float):
            if isinstance(value, bool):
                raise ValueError("a number is needed")
            return float(value) if not isinstance(value, str) else float(value.strip())
        if isinstance(default, list):
            if isinstance(value, list):
                items = value
            else:
                text = str(value).strip()
                if text.startswith("["):
                    items = json.loads(text)
                    if not isinstance(items, list):
                        raise ValueError("a JSON array is needed")
                else:
                    items = [part for part in re.split(r"[\s,]+", text) if part]
            return [str(item) for item in items]
        if isinstance(default, dict):
            if isinstance(value, dict):
                return value
            parsed = json.loads(str(value))
            if not isinstance(parsed, dict):
                raise ValueError("a JSON object is needed")
            return parsed
        if isinstance(value, (dict, list)):
            raise ValueError("a string is needed")
        if isinstance(value, bool):
            raise ValueError("a string is needed")
        return str(value)
    except (ValueError, TypeError) as error:
        raise ConfigError(f"{key} ({source}): {error}: {value!r}")


def _env_value(environ, prefix, legacy_prefix, key, legacy_names=None):
    """(value, variable name) of the key's environment variable (the new name first, then the legacy one), or (None, None)."""
    legacy = (legacy_names or {}).get(key) or (_env_name(legacy_prefix, key) if legacy_prefix else "")
    for name in (_env_name(prefix, key),) + ((legacy,) if legacy else ()):
        if name in environ:
            return environ[name], name
    return None, None


def _from_env(key, default, environ, prefix, legacy_prefix, legacy_names=None):
    value, name = _env_value(environ, prefix, legacy_prefix, key, legacy_names)
    if value is None:
        return None
    if value == "" and not isinstance(default, (str, list)):
        return None
    return _coerce(key, value, default, name)


def state_dir(defaults, prefix, legacy_prefix, environ=None):
    """The service's state directory: the `state_dir` key from the environment, else its default ("" when the defaults have none)."""
    environ = os.environ if environ is None else environ
    found = _from_env("state_dir", defaults.get("state_dir", ""), environ, prefix, legacy_prefix)
    return os.path.expanduser(found if found is not None else defaults.get("state_dir", ""))


def config_path(defaults, prefix, legacy_prefix, config_path_env, environ=None, state_dir_override=None):
    """The config file in use: the path in `config_path_env` (must exist), else <state_dir>/pool.conf when it exists, else None."""
    environ = os.environ if environ is None else environ
    given = environ.get(config_path_env, "").strip()
    if given:
        path = os.path.expanduser(given)
        if not os.path.isfile(path):
            raise ConfigError(f"{config_path_env}: {path} does not exist")
        return path
    base = state_dir_override or state_dir(defaults, prefix, legacy_prefix, environ)
    if base:
        path = os.path.join(base, "pool.conf")
        if os.path.isfile(path):
            return path
    return None


def load(defaults, prefix, legacy_prefix, config_path_env, environ=None, state_dir=None, legacy_names=None):
    """The configuration: every key of `defaults`, with file and environment applied (see the module's text)."""
    environ = os.environ if environ is None else environ
    config = dict(defaults)
    path = config_path(defaults, prefix, legacy_prefix, config_path_env, environ, state_dir)
    if path:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as error:
            raise ConfigError(f"{path}: {error}")
        if not isinstance(data, dict):
            raise ConfigError(f"{path}: the file must be one JSON object")
        unknown = sorted(set(data) - set(defaults))
        if unknown:
            raise ConfigError(f"{path}: unknown keys: {', '.join(unknown)}")
        for key, value in data.items():
            config[key] = _coerce(key, value, defaults[key], path)
    for key, default in defaults.items():
        found = _from_env(key, default, environ, prefix, legacy_prefix, legacy_names)
        if found is not None:
            config[key] = found
    return config
