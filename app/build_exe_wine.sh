#!/usr/bin/env bash
# Builds app/dist/SolarStudio.exe on Linux, using Wine. PyInstaller can't
# cross-compile, so this runs the real Windows Python (and PyInstaller)
# under Wine. Same result as build_exe.bat on a Windows machine.
#
#   ./build_exe_wine.sh
#
# Needs wine, curl and unzip. The first run downloads Windows Python and the
# packages into a cache folder with its own Wine prefix (~/.wine isn't
# touched); later runs reuse it. Delete that folder to start afresh.
#
# The app's window can't be tested under Wine (it needs .NET and WebView2),
# so try the result on real Windows before using it.
set -euo pipefail

PYTHON_VERSION="3.12.10"
PYTHON_SHA256="0eb85c2dfccccf1b17352de4c397f69194035b7d37149eacc16f1147d93de3b8"
PYINSTALLER="pyinstaller==6.11.1"  # keep in step with build_exe.bat

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$APP_DIR")"
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/solarstudio-winbuild"
PYTHON="$CACHE/python-$PYTHON_VERSION/tools/python.exe"

for tool in wine curl unzip sha256sum; do
    command -v "$tool" >/dev/null || { echo "Missing: $tool. Install it and try again."; exit 1; }
done

export WINEPREFIX="$CACHE/prefix"
export WINEDEBUG="-all"
export WINEDLLOVERRIDES="mshtml="  # don't offer to install Wine's browser engine
export PYTHONDONTWRITEBYTECODE=1
unset DISPLAY WAYLAND_DISPLAY      # nothing here needs a window
mkdir -p "$CACHE"

if [ ! -f "$PYTHON" ]; then
    echo "Downloading Windows Python $PYTHON_VERSION..."
    archive="$CACHE/python.zip"
    curl -fsSL -o "$archive" "https://www.nuget.org/api/v2/package/python/$PYTHON_VERSION"
    echo "$PYTHON_SHA256  $archive" | sha256sum --check --quiet
    rm -rf "$CACHE/python.tmp"
    unzip -q "$archive" -d "$CACHE/python.tmp"
    mv "$CACHE/python.tmp" "$CACHE/python-$PYTHON_VERSION"
    rm "$archive"
fi

if [ ! -d "$WINEPREFIX/drive_c" ]; then
    echo "Preparing Wine..."
    wineboot -i >/dev/null 2>&1
fi

# Reinstall the packages only when their list has changed.
wanted="$(cat "$APP_DIR/requirements.txt" <(echo "$PYTHON_VERSION $PYINSTALLER") | sha256sum)"
if [ "$(cat "$CACHE/installed" 2>/dev/null || true)" != "$wanted" ]; then
    echo "Installing the packages..."
    wine "$PYTHON" -m pip install --quiet --disable-pip-version-check --no-warn-script-location \
        -r "$(winepath -w "$APP_DIR/requirements.txt")" "$PYINSTALLER"
    echo "$wanted" > "$CACHE/installed"
fi

# Build from a copy, so nothing but the finished file lands in the project.
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
tar -C "$PROJECT_DIR" --exclude=app/venv --exclude=app/build --exclude=app/dist \
    --exclude='__pycache__' -cf - app assets | tar -C "$work" -xf -

echo "Building SolarStudio.exe - this takes a minute or so..."
cd "$work/app"
if ! wine "$PYTHON" -m PyInstaller --noconfirm solarstudio.spec >"$CACHE/build.log" 2>&1; then
    tail -n 30 "$CACHE/build.log"
    echo "Build failed - the full output is in $CACHE/build.log"
    exit 1
fi

mkdir -p "$APP_DIR/dist"
cp "$work/app/dist/SolarStudio.exe" "$APP_DIR/dist/SolarStudio.exe"

echo
echo "Done: $APP_DIR/dist/SolarStudio.exe"
if [ -n "$(git -C "$PROJECT_DIR" status --porcelain -- app assets 2>/dev/null)" ]; then
    echo "Note: it includes changes that aren't committed yet."
fi
