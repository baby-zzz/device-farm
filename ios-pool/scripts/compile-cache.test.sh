#!/usr/bin/env bash
# Tests scripts/compile-cache.sh: enabled with a dedicated directory, kept under the cap, deleted whole over it, off when
# disabled or when the disk is nearly full.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
failures=0
ok() { echo "  ok   $1"; }
bad() { echo "  FAIL $1" >&2; failures=$((failures + 1)); }
# shellcheck source=compile-cache.sh
source "$here/compile-cache.sh"

export IOS_COMPILE_CACHE_DIR="$tmp/cache" IOS_COMPILE_CACHE_FREE_GB=500

ios_compile_cache_prepare 2>/dev/null
[ -d "$IOS_COMPILE_CACHE_DIR" ] && [ "${ios_cache_args[0]}" = "COMPILATION_CACHE_ENABLE_CACHING=YES" ] && [ "${ios_cache_args[1]}" = "COMPILATION_CACHE_CAS_PATH=$IOS_COMPILE_CACHE_DIR" ] \
  && ok "enables the cache in its own directory" || bad "enable"

# under the cap: kept as it is
dd if=/dev/zero of="$IOS_COMPILE_CACHE_DIR/blob" bs=1048576 count=3 2>/dev/null
IOS_COMPILE_CACHE_MAX_GB=1 ios_compile_cache_prepare 2>/dev/null
[ -f "$IOS_COMPILE_CACHE_DIR/blob" ] && ok "keeps a cache under the cap" || bad "kept cache was deleted"

# over the cap (cap 0 GB: any content is over): deleted whole, and the cache is still used
IOS_COMPILE_CACHE_MAX_GB=0 ios_compile_cache_prepare 2>"$tmp/over"
[ ! -e "$IOS_COMPILE_CACHE_DIR/blob" ] && [ -d "$IOS_COMPILE_CACHE_DIR" ] && grep -q "deleting" "$tmp/over" && [ "${#ios_cache_args[@]}" -eq 2 ] \
  && ok "deletes a cache over the cap and refills it" || bad "over the cap"

# off by switch
IOS_COMPILE_CACHE=0 ios_compile_cache_prepare 2>/dev/null
[ "${#ios_cache_args[@]}" -eq 0 ] && ok "off with IOS_COMPILE_CACHE=0" || bad "switch"

# nearly full disk: no cache, and the old one is gone
mkdir -p "$IOS_COMPILE_CACHE_DIR" && touch "$IOS_COMPILE_CACHE_DIR/blob"
IOS_COMPILE_CACHE_FREE_GB=5 ios_compile_cache_prepare 2>/dev/null
[ "${#ios_cache_args[@]}" -eq 0 ] && [ ! -e "$IOS_COMPILE_CACHE_DIR" ] && ok "off and cleaned up when the disk is nearly full" || bad "low disk"

[ "$failures" -eq 0 ] && echo "compile-cache: all tests passed" || { echo "$failures failure(s)" >&2; exit 1; }
