#!/bin/bash
# Developer entry point, run with bash from any directory inside the checkout.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONUTF8=1
case "${1:-check}" in
  setup)
    command -v git >/dev/null
    xcodebuild -version
    xcrun simctl list runtimes | grep -E '^iOS ' || echo 'Install an iOS Simulator runtime in Xcode.'
    if [[ ! -x .venv/bin/python ]]; then
      if [[ -e .venv ]]; then
        echo 'Existing .venv is not usable. Select a separate checkout.' >&2
        exit 1
      fi
      if command -v python3.12 >/dev/null; then
        python3.12 -m venv .venv
      elif command -v uv >/dev/null; then
        uv venv --python 3.12 --seed .venv
      else
        echo 'A Python 3.12 interpreter or uv is required for the local HTTPS fixture.' >&2
        exit 1
      fi
    fi
    .venv/bin/python -c 'import sys; assert sys.version_info[:2] == (3,12)'
    .venv/bin/python -m pip install -r requirements-web.txt requests pmtiles pillow pillow-heif numpy av
    exec bash scripts/mac.sh check
    ;;
  check|test|serve)
    if [[ ! -x .venv/bin/python ]]; then
      echo 'Run bash scripts/mac.sh setup first' >&2
      exit 1
    fi
    export PATH="$PWD/.venv/bin:$PATH"
    unset FOTOARCHIVE_DATA FOTOARCHIVE_WEB_CONFIG FOTOARCHIVE_WEB_RUNTIME FOTOARCHIVE_SEARCH FOTOARCHIVE_SOURCE_ROOT FOTOARCHIVE_SOURCE_DATA
    if [[ "${1:-check}" == serve ]]; then
      tmp=$(mktemp -d)
      trap 'rm -f "$tmp/fixture.json"; rmdir "$tmp"' EXIT
      echo "https://127.0.0.1:8743  login test  private credentials and certificate fingerprint in $tmp/fixture.json"
      echo 'Only for synthetic local testing. Stop with Ctrl+C.'
      umask 077
      PYTHONPATH=. python3 ios/fixture.py "$tmp/fixture.json"
      exit
    fi
    python3 scripts/check_web.py
    if command -v node >/dev/null; then
      for src in webapp/*.js; do node --check "$src"; done
    fi
    if [[ "${1:-check}" == test ]]; then
      FA_INTEGRATION=1 bash ios/test.sh
    fi
    ;;
  open)
    open ios/FotoArchive.xcodeproj
    ;;
  server-check|deploy)
    : "${FOTOARCHIVE_SSH:?Set FOTOARCHIVE_SSH to a verified SSH alias}"
    if [[ "$1" == deploy ]]; then
      .venv/bin/python scripts/deploy_web.py "$FOTOARCHIVE_SSH" --restricted --apply
    else
      .venv/bin/python scripts/deploy_web.py "$FOTOARCHIVE_SSH" --restricted
    fi
    ;;
  *)
    echo 'Usage: bash scripts/mac.sh setup|check|test|serve|open|server-check|deploy' >&2
    exit 2
    ;;
esac
