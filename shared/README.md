# shared

Code that both pools use. The pools import these modules from this folder, or from the same directory when installed.

| Module | What it does |
|---|---|
| `memory_guard.py` | Keeps a host from starting more work than it has memory and CPU for. It withholds a device when free memory stays low and puts it back after a quiet period. It also pauses new work while a release job runs. |
| `df_config.py` | Reads a pool's settings: built-in defaults, then a JSON config file, then `DF_*` environment variables. An unknown key in the file is an error. |
| `df_favicon.py` | The dashboard's optional icon: validates the file named by the `favicon` setting, serves it as `/favicon.ico` and links it from the pages. This repository ships none. |
| `df_localauth.py` | A local sign-in for the dashboard (a password with a one-time code), for use when no OIDC provider is available. |
| `df_oidc.py` | Sign-in for the dashboard with an OIDC provider (authorization code with PKCE, as a public client). |

All five use the Python standard library only.
