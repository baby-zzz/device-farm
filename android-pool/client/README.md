# Android pool client (client/df-android-client.sh)

A bash client for the device-farm Android pool's coordinator. It is meant for git hooks, a push wrapper and CI: it computes a
content key of the paths your tests read, asks the coordinator whether that content already passed (the pool memoizes per class),
uploads a commit's tree or starts a run, streams the log, fetches merged JUnit and logcat, and exits with a verdict.

It runs inside the git repository whose commits are tested. It needs git, curl, tar and one of jq, node or python3, and works with
macOS's bash 3.2. Everything is off (hooks never block) until the API key file exists.

## Commands and exit codes

`key`, `health`, `lookup`, `upload`, `post-commit`, `gate`, `gate-quick`, `run`, `smoke`: see the header of the script.
`run` and `smoke` exit 0 passed, 1 failed, 3 no verdict (the caller falls back to running the tests itself), 4 the request could not
be built here (the caller fails). `gate` and `gate-quick` exit 0 when the tests passed or could not be checked, 1 when they fail
twice, 3 (`gate-quick`) when the wait for a push hook ran out.

## Configuration

Environment variables, optionally preset by a file named in `DF_CLIENT_CONFIG` (lines `DF_NAME=value`; no shell code is run; a
variable already in the environment wins):

```
DF_URL=https://pool.example.com
DF_KEY_FILE=ci/device-farm.key
DF_PATHS="android contracts"
DF_FALLBACK_URL=https://192.0.2.10:8444
DF_FALLBACK_CACERT=ci/pool-certs/192.0.2.10.pem
DF_APP_PATTERN=com\.example\.app
```

| Variable | Meaning | Default |
|---|---|---|
| `DF_URL` | coordinator base URL | required |
| `DF_CACERT` | pinned certificate for `DF_URL` | none |
| `DF_KEY_FILE` | file with the API key | `ci/device-farm.key` |
| `DF_FALLBACK_URL`, `DF_FALLBACK_CACERT` | second address tried when `DF_URL` does not answer `/v1/health` | none |
| `DF_SMOKE_URL`, `DF_SMOKE_CACERT` | address `smoke` uses instead of `DF_URL` (a proxy that caps bodies) | `DF_URL` |
| `DF_SMOKE_KINDS` | allowed environment words for `smoke` | `dev prod` |
| `DF_PATHS` | repository paths that make the content key and the uploaded tree | `android` |
| `DF_KEY_TAG` | first line of the key's input; must equal the service's | `android-e2e-content-v2` |
| `DF_SKIP` | `Class` or `Class/test`, comma separated | none |
| `DF_LABEL` | prefix of messages | `device-farm` |
| `DF_STATE_FILE` | file in the git dir for the last `post-commit` run | `df-android-last-run` |
| `DF_APP_PATTERN` | regex of the app's package; shows why its process died | off |
| `DF_WAIT`, `DF_HOOK_WAIT`, `DF_SMOKE_WAIT` | wait limits in seconds | 1800 (run 2400), 45, 1500 |
| `DF_SMOKE_UPLOAD_SECONDS`, `DF_POLL`, `DF_PROBE_SECONDS` | upload limit, poll interval, health probe limit | 600, 10, 8 |
| `DF_JSON_TOOLS` | JSON readers in order | `jq node python3` |

## Security

The key is read from a file and sent as a bearer header; with `smoke`, the login file travels inside the request body, never on a
command line. Pin the coordinator's certificate when it uses a self-signed one.
