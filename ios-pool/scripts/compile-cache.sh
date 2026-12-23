# shellcheck shell=bash
# Sourced by the project's own test script: Xcode's compilation cache (COMPILATION_CACHE_ENABLE_CACHING, Swift and C-family, keyed by content, so it
# survives a wiped or new DerivedData and is shared by branches) in a directory of its own with a size cap. ccache cannot do
# this: it does not know Swift. A CI build and a developer's local runs can both get it through that script.
#   IOS_COMPILE_CACHE          0 turns it off
#   IOS_COMPILE_CACHE_DIR      default $HOME/caches/ios/CompilationCache (per user: a cache shared by two users would hit
#                              file permissions; the dedicated folder is the only thing the cap ever deletes)
#   IOS_COMPILE_CACHE_MAX_GB   the cap, default 4: the cache cannot be pruned file by file (its store is internal to the
#                              compiler), so one that has grown past the cap is deleted whole before the build and refilled
#                              by it, like a kept DerivedData
#   IOS_COMPILE_CACHE_MIN_FREE_GB  default 15: with less free disk the cache is deleted and not used
# ios_cache_args (build settings for xcodebuild) is empty when the cache is off.
ios_cache_args=()

ios_compile_cache_prepare() {
  ios_cache_args=()
  [ "${IOS_COMPILE_CACHE:-1}" = 0 ] && { echo "compile cache: off (IOS_COMPILE_CACHE=0)" >&2; return 0; }
  local dir=${IOS_COMPILE_CACHE_DIR:-$HOME/caches/ios/CompilationCache}
  local cap_gb=${IOS_COMPILE_CACHE_MAX_GB:-4} min_free_gb=${IOS_COMPILE_CACHE_MIN_FREE_GB:-15}
  local free_gb size_kb=0
  free_gb=${IOS_COMPILE_CACHE_FREE_GB:-$(df -g "$HOME" | awk 'NR==2 {print $4}')}
  [ -d "$dir" ] && size_kb=$(du -sk "$dir" | awk '{print $1}')
  if [ "$free_gb" -lt "$min_free_gb" ]; then
    echo "compile cache: off, ${free_gb} GB free is below ${min_free_gb} GB (deleting $dir)" >&2
    rm -rf "$dir"
    return 0
  fi
  if [ "$size_kb" -gt $((cap_gb * 1024 * 1024)) ]; then
    echo "compile cache: deleting $dir ($((size_kb / 1024 / 1024)) GB, cap ${cap_gb} GB); this build refills it" >&2
    rm -rf "$dir"
    size_kb=0
  fi
  mkdir -p "$dir"
  echo "compile cache: $dir ($((size_kb / 1024)) MB of ${cap_gb} GB)" >&2
  ios_cache_args=(COMPILATION_CACHE_ENABLE_CACHING=YES "COMPILATION_CACHE_CAS_PATH=$dir")
}
