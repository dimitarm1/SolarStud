#!/usr/bin/env bash
# Runs the Windows SolarStudio.exe with Wine. Prepare the PC once first, with
# wine_setup.sh.
#
#   ./run_exe_wine.sh [path/to/SolarStudio.exe]
#
# Without a path it uses SolarStudio.exe next to this script, or else the one
# build_exe_wine.sh makes (dist/SolarStudio.exe). As on Windows, the app keeps
# its data in a "data" folder next to the .exe.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exe="${1:-}"
if [ -z "$exe" ]; then
    for exe in "$here/SolarStudio.exe" "$here/dist/SolarStudio.exe"; do [ -f "$exe" ] && break; done
fi
[ -f "$exe" ] || { echo "Not found: $exe"; exit 1; }

export WINEPREFIX="${SOLAR_WINEPREFIX:-$HOME/.wine-solar}"
export WINEDEBUG="${WINEDEBUG:--all}"
# Chromium's sandbox and graphics acceleration don't work under Wine.
export WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS="--no-sandbox --disable-gpu"

if ! command -v wine >/dev/null || [ ! -f "$WINEPREFIX/drive_c/edge-wine.bat" ]; then
    echo "Wine isn't prepared yet. Run wine_setup.sh first."
    exit 1
fi
if ss -ltn | grep -q ':5000 '; then
    echo "Port 5000 is in use - Solar Studio is probably running already. Close it first."
    exit 1
fi

cd "$(dirname "$exe")"
echo "Starting $(basename "$exe"), data in $PWD/data"
exec wine "./$(basename "$exe")"
