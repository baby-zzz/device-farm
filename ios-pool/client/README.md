# iOS pool client (client/df-ios-client.sh)

A bash client for the device-farm iOS pool's coordinator. It is meant for git hooks and a push wrapper: it computes a content key
of the paths your UI tests read, asks the coordinator whether that content already passed (the pool memoizes the results), uploads a
commit's tree when it did not, waits for the run and exits with a verdict. Jenkins or another CI then gets the stored answer.

It runs inside the git repository whose commits are tested. It needs git, curl, tar and one of jq, node or python3, and works with
macOS's bash 3.2. Everything is off (hooks never block) until the API key file exists. The upload is made with git-lfs smudging off,
so LFS pictures are never expanded into it.

## Commands and exit codes

`key`, `lookup`, `upload`, `post-commit`, `gate`, `gate-quick`: see the header of the script. `gate` and `gate-quick` exit 0 when the
tests passed or could not be checked (no key, service unavailable), 1 when they fail twice, 3 (`gate-quick`) when the wait for a push
hook ran out; a missing `DF_URL` or unreadable config file is 4.

## Configuration

Environment variables, optionally preset by a file named in `DF_CLIENT_CONFIG` (lines `DF_NAME=value`; no shell code is run; a
variable already in the environment wins):

```
DF_URL=https://pool.example.com
DF_KEY_FILE=ci/device-farm.key
DF_PATHS="App contracts shared/config.json"
DF_EXPAND=App
DF_EXCLUDE="App/Screenshots"
```

| Variable | Meaning | Default |
|---|---|---|
| `DF_URL` | coordinator base URL | required |
| `DF_CACERT` | pinned certificate for `DF_URL` | none |
| `DF_KEY_FILE` | file with the API key (role `upload`) | `ci/device-farm.key` |
| `DF_PATHS` | repository paths that make the content key and the uploaded tree | `ios` |
| `DF_EXPAND` | path whose top-level entries are hashed one by one, so `DF_EXCLUDE` can drop some | first of `DF_PATHS` |
| `DF_EXCLUDE` | entries of `DF_EXPAND` left out of key and upload | none |
| `DF_KEY_TAG` | first line of the key's input; must equal the service's | `ui-content-v3` |
| `DF_COVERAGE`, `DF_SKIP` | `YES`/`NO` coverage; `Class` or `Class/test` list; both part of the memo's key | `YES`, none |
| `DF_LABEL`, `DF_STATE_FILE` | message prefix; file in the git dir for the last `post-commit` run | `device-farm`, `df-ios-last-run` |
| `DF_WAIT`, `DF_HOOK_WAIT`, `DF_POLL` | gate wait, `gate-quick` wait, poll interval (seconds) | 1800, 45, 10 |
| `DF_JSON_TOOLS` | JSON readers in order | `jq node python3` |

## Security

The key is read from a file and sent as a bearer header. Pin the coordinator's certificate when it uses a self-signed one.
