# Security

This page is for people who run the pools. Read it before you put a pool on a network.

## What a pool is

A pool runs your project's build and test code on your machines, as a service account, on behalf of whoever holds a key. A
**coordinator** is the one entry point. It talks to **worker** services on the other machines. Treat every pool machine like a
CI agent: it runs code you did not review line by line.

The security rests on the keys and the network, not on the code being secret.

## Keys and roles

- Every caller has a key with a **role**. The service stores only the SHA-256 hash of each key, in its `keys.json`. A leaked
  `keys.json` does not leak the keys. Generate keys with enough randomness (at least 32 random bytes) and show one only once.
- Roles limit what a key may start. Typical roles: `commit` (a commit of your main branch), `branch` and `upload` (code that
  is not on main), `coordinator` (the coordinator's key on a worker), and any role a plugin adds (for example a role that may only start smoke runs).
- A worker accepts work only from the key of role `coordinator` that started the session.
- The hash of the coordinator's key on a worker is a **required install option**. There is no default. If you leave it out, the
  installer stops.

## The `upload` and `branch` roles run the uploader's code

This is by design, and you must decide it knowingly. A key of role `upload` or `branch` sends a source tree. The pool builds
and tests that tree **as the pool account**, so the uploader's build scripts and tests run with that account's rights. The
holder of such a key can run any code the pool account can run: read its files, use its deploy key, use anything the account can
reach on the network, and on a worker with a phone, run code on the phone.

So:

- Give these roles only to people and CI jobs you would also give a shell as the pool account.
- Run the pool account with no more rights than it needs: no administrator rights, no personal keychain items, no secrets of
  other systems.
- Keep release secrets off pool machines. A machine that runs branch code must not hold them.
- A `commit` key runs only commits that exist in the configured repository. That is a weaker grant, but a commit of an
  unreviewed branch is still code you chose to run.

## TLS

Services listen with their own self-signed certificate. A caller that talks to a service directly **pins** that certificate
(the coordinator keeps its workers' certificates in one file). Do not turn certificate checking off. Put the certificate's
address in its subject alternative names, and replace the certificate before it expires.

## Open endpoints

These need no key and show labels, commit ids, queue state and memory use:

- `GET /`
- `GET /ui`
- `GET /v1/ui-state`
- `GET /v1/health`

Do not expose them to the internet. Put the pool behind a reverse proxy (an example config is planned in each pool's folder)
that **allows private address ranges only** and denies everything else, and bind the service itself to a private interface or
loopback. A proxy with a publicly trusted certificate in front is fine. A public listener is not.

## SSH and deploy keys

Pools fetch your repository with a read-only deploy key that only the pool account can read. SSH is used with
`StrictHostKeyChecking=accept-new`: the first connection to a host is trusted and remembered, later changes are refused. If you
cannot accept that first-use trust, pass your own `known_hosts` file with the `known_hosts` option and the pool will not accept
new hosts on its own.

## Dashboard sign-in

Pause and similar actions on the dashboard take either a key of an allowed role or an OIDC sign-in. Use a public OIDC client
(no client secret): the account that runs the dashboard also runs branch code, so no secret may be on that host. Only the
users you mark as administrators may act.

## Reporting a vulnerability

Please use GitHub's private vulnerability reporting: open the **Security** tab of this repository and choose **Report a
vulnerability**. Do not open a public issue for a vulnerability. We will answer as soon as we can and credit you if you wish.
