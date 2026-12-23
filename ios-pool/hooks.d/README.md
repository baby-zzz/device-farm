# Hook slots

The iOS pool scripts (`../scripts/README.md` "Hooks") run executables from a hooks directory: `build`, `pre-run`, `post-run` (and, for the service,
`content-key`). The service passes the directory as `DF_HOOKS_DIR` (config `hooks_dir`, default `<code dir>/hooks.d`, root-owned, mode 0755, files 0755,
never group- or world-writable).

This directory holds the slot documentation and `pre-run.example` only: the generic code has no hook of its own. A project's hooks live in its own
tree (a `hooks.d/` folder of the project's private configuration repository) and are installed into the service's hooks directory.
