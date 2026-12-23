# Contributing

Thank you for helping. Small, focused changes are easiest to review.

## Tests

Run them from the repository root before you open a pull request:

```sh
python3 -m unittest discover -s tests
for t in tests/test_*.sh; do bash "$t"; done
scripts/check-internal-names.sh
```

CI runs the same commands, plus `shellcheck` on the shell scripts.

## The name gate

`scripts/check-internal-names.sh` fails when a file contains a private address (10.x, 172.16 to 172.31, 192.168.x), a device id,
a private key block or a name from `scripts/internal-names.patterns`. Use the documentation ranges (192.0.2.0/24,
198.51.100.0/24, 203.0.113.0/24) and invented names in examples and tests. If a hit is a false alarm, add a short
`path:pattern` entry with a reason to `scripts/internal-names.allow`.

## License

By sending a change you agree that it is licensed under the ISC license of this repository.

## Commits

Use Conventional Commits (`feat(scope): ...`, `fix(...)`, `docs(...)`, `chore(...)`). Your own name and email are fine on your
commits. Only the maintainers commit as `baby-zzz`.
