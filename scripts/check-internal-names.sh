#!/usr/bin/env bash
# Fails (exit 1, prints file:line) when a tracked file contains a private-network or internal name.
# Patterns: scripts/internal-names.patterns (+ files in DF_NAME_PATTERNS, colon-separated).
# Allowlist: scripts/internal-names.allow (+ DF_NAME_ALLOW). Root: first argument, default the repository root.
set -u
here="$(cd "$(dirname "$0")" && pwd)"
root="${1:-$(cd "$here/.." && pwd)}"
patterns_files=("${DF_NAME_PATTERNS_BASE:-$here/internal-names.patterns}")
allow_files=("${DF_NAME_ALLOW_BASE:-$here/internal-names.allow}")
IFS=: read -r -a extra_p <<<"${DF_NAME_PATTERNS:-}"
IFS=: read -r -a extra_a <<<"${DF_NAME_ALLOW:-}"
[ "${#extra_p[@]}" -gt 0 ] && patterns_files+=("${extra_p[@]}")
[ "${#extra_a[@]}" -gt 0 ] && allow_files+=("${extra_a[@]}")

patterns=()
for f in "${patterns_files[@]}"; do
  [ -n "$f" ] || continue
  [ -r "$f" ] || { echo "check-internal-names: cannot read $f" >&2; exit 2; }
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in '' | '#'*) continue ;; esac
    patterns+=("$line")
  done <"$f"
done
allow_paths=()
allow_pats=()
for f in "${allow_files[@]}"; do
  [ -n "$f" ] && [ -r "$f" ] || continue
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in '' | '#'*) continue ;; esac
    allow_paths+=("${line%%:*}")
    allow_pats+=("${line#*:}")
  done <"$f"
done

cd "$root" || exit 2
if git rev-parse --is-inside-work-tree >/dev/null 2>&1 && [ "$(git rev-parse --show-toplevel)" = "$(pwd -P)" ]; then
  files=$(git ls-files -co --exclude-standard)
else
  files=$(find . -type f -not -path './.git/*' | sed 's|^\./||')
fi

fail=0
while IFS= read -r file; do
  [ -f "$file" ] || continue
  # The files that define the patterns and test them necessarily contain the names.
  case "$file" in scripts/internal-names.patterns | scripts/internal-names.allow | tests/test_check_internal_names.sh) continue ;; esac
  for pat in "${patterns[@]}"; do
    hits=$(grep -n -I -i -E -e "$pat" -- "$file" 2>/dev/null) || continue
    while IFS= read -r hit; do
      [ -n "$hit" ] || continue
      text="${hit#*:}"
      allowed=0
      for i in "${!allow_paths[@]}"; do
        if [ "${allow_paths[$i]}" = "$file" ] && printf '%s\n' "$text" | grep -q -i -E -e "${allow_pats[$i]}"; then allowed=1; break; fi
      done
      [ "$allowed" = 1 ] && continue
      echo "$file:${hit%%:*}: internal name (pattern: $pat)"
      fail=1
    done <<<"$hits"
  done
done <<<"$files"
[ "$fail" = 0 ] && echo "check-internal-names: ok"
exit "$fail"
