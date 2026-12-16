#!/usr/bin/env bash
# Prepares an Ubuntu PC to run the Windows SolarStudio.exe with Wine, for
# testing. Run it once, then use run_exe_wine.sh.
#
#   ./wine_setup.sh             Wine + Windows Edge; the app opens in Edge
#   ./wine_setup.sh --webview2  also .NET and WebView2, for the app's own window
#
# Wine is installed for the whole PC (asks for the sudo password, and replaces
# Ubuntu's older Wine, where Edge doesn't start). Everything else goes into a
# Wine folder of its own, ~/.wine-solar: delete it to start afresh. Set
# SOLAR_WINEPREFIX to use another folder.
set -euo pipefail

WITH_WEBVIEW2=0
case "${1:-}" in
    "") ;;
    --webview2) WITH_WEBVIEW2=1 ;;
    *) sed -n '2,14s/^# \{0,1\}//p' "$0"; exit 1 ;;
esac
[ "$(id -u)" -ne 0 ] || { echo "Run this as your normal user, not with sudo."; exit 1; }

export WINEPREFIX="${SOLAR_WINEPREFIX:-$HOME/.wine-solar}"
export WINEDEBUG="-all"
WINEHQ="https://dl.winehq.org/wine-builds"

step() { printf '\n== %s\n' "$*"; }
installed() { [ "$(dpkg-query -W -f='${db:Status-Status}' "$1" 2>/dev/null)" = installed ]; }
# Installers under Wine can report errors though they worked, or never end.
quietly() { timeout "$1" "${@:2}" >/dev/null 2>&1 || true; }
set_windows_version() { wine winecfg -v "$1" >/dev/null 2>&1; }
# Stops this folder's Wine, which is also when it saves its registry.
# ("wineboot -k" can crash Wine 12 before it gets to that.)
stop_wine() {
    wineserver -k >/dev/null 2>&1 || true
    quietly 30 wineserver -w
}
reg_add() { wine reg add "$@" /f >/dev/null 2>&1; }

# --- Wine itself ---------------------------------------------------------

# shellcheck source=/dev/null
. /etc/os-release
missing=()
for package in wget gpg 7zip; do installed "$package" || missing+=("$package"); done
if [ ${#missing[@]} -gt 0 ]; then
    step "Installing ${missing[*]}"
    sudo apt install "${missing[@]}"
fi

if ! installed winehq-staging; then
    sources="winehq-$VERSION_CODENAME.sources"
    wget -q --spider "$WINEHQ/ubuntu/dists/$VERSION_CODENAME/$sources" ||
        { echo "WineHQ has no packages for $PRETTY_NAME."; exit 1; }

    step "Adding the WineHQ repository"
    sudo mkdir -pm755 /etc/apt/keyrings
    # apt only accepts the key in binary form, hence --dearmor.
    wget -qO - "$WINEHQ/winehq.key" | sudo gpg --dearmor --yes -o /etc/apt/keyrings/winehq-archive.key
    sudo chmod 644 /etc/apt/keyrings/winehq-archive.key
    sudo wget -qO "/etc/apt/sources.list.d/$sources" "$WINEHQ/ubuntu/dists/$VERSION_CODENAME/$sources"
    sudo apt update

    # Ubuntu's own Wine goes first: removed later, it would take the new
    # /usr/bin/wine links with it. No autoremove - it can pick up unrelated packages.
    old=()
    for package in wine wine64 wine32 wine-common libwine; do installed "$package" && old+=("$package"); done
    if [ ${#old[@]} -gt 0 ]; then
        step "Removing Ubuntu's older Wine (check the list before you agree)"
        sudo apt remove "${old[@]}"
    fi
    step "Installing Wine (check the list before you agree)"
    sudo apt install --install-recommends winehq-staging
    hash -r
fi
command -v wine >/dev/null || { echo "The wine command is missing. Try: sudo apt install --reinstall winehq-staging"; exit 1; }
wine --version

# --- A Wine folder with Windows Edge ---------------------------------------

[ -n "${DISPLAY:-}" ] || { echo "Run this from the desktop, not over a plain SSH connection."; exit 1; }
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cd "$work"

if [ ! -d "$WINEPREFIX/drive_c" ]; then
    step "Creating the Wine folder $WINEPREFIX"
    WINEDLLOVERRIDES="mscoree=;mshtml=" quietly 180 wineboot -i
fi
set_windows_version win10

find_edge() { find "$WINEPREFIX/drive_c" -ipath '*/Edge/Application/msedge.exe' 2>/dev/null | head -1; }
if [ -z "$(find_edge)" ]; then
    step "Installing Microsoft Edge (a large download)"
    wget -q --show-progress -O edge.msi 'https://go.microsoft.com/fwlink/?LinkID=2093437'
    quietly 600 wine msiexec /i edge.msi /qn
fi
edge="$(find_edge)"
[ -n "$edge" ] || { echo "Edge didn't install."; exit 1; }

# Edge's sandbox and graphics acceleration don't work under Wine (the page
# stays blank). The app finds Edge through the registry, so point that at a
# starter that turns both off; the app itself needs no changes.
step "Setting up Edge for Wine"
printf '@echo off\r\n"%s" --no-sandbox --disable-gpu %%*\r\n' "$(winepath -w "$edge")" \
    > "$WINEPREFIX/drive_c/edge-wine.bat"
reg_add 'HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe' /ve /d 'C:\edge-wine.bat'

# --- .NET and WebView2, for the app's own window ---------------------------

if [ "$WITH_WEBVIEW2" = 1 ]; then
    windows="$WINEPREFIX/drive_c/windows"
    if [ ! -f "$windows/Microsoft.NET/Framework64/v4.0.30319/clr.dll" ]; then
        step "Installing .NET Framework (several minutes, nothing to click)"
        wget -q --show-progress -O net40.exe 'https://download.microsoft.com/download/9/5/A/95A9616B-7A37-4AF6-BC36-D6EA96C8DAAE/dotNetFx40_Full_x86_x64.exe'
        wget -q --show-progress -O net48.exe 'https://download.visualstudio.microsoft.com/download/pr/7afca223-55d2-470a-8edc-6a1739ae3252/abd170b4b0ec15ad0222a809b761a036/ndp48-x86-x64-allos-enu.exe'
        # 4.0 only installs as on Windows XP, and 4.8 only on top of it.
        set_windows_version winxp64
        WINEDLLOVERRIDES="fusion=b" quietly 300 wine net40.exe /q '/c:install.exe /q'

        # Use Microsoft's .NET starter instead of Wine's. Neither installer
        # puts it in place here, nor sets InstallRoot, which it needs.
        7z e -y net40.exe netfx_Core.mzz >/dev/null
        7z e -y netfx_Core.mzz _003_mscoree_dll_amd64 _003_mscoree_dll_x86 >/dev/null
        cp _003_mscoree_dll_amd64 "$windows/system32/mscoree.dll"
        cp _003_mscoree_dll_x86 "$windows/syswow64/mscoree.dll"
        reg_add 'HKCU\Software\Wine\DllOverrides' /v mscoree /d native
        set_install_root() {
            reg_add 'HKLM\Software\Microsoft\.NETFramework' /v InstallRoot /d 'C:\windows\Microsoft.NET\Framework64\\'
            reg_add 'HKLM\Software\Wow6432Node\Microsoft\.NETFramework' /v InstallRoot /d 'C:\windows\Microsoft.NET\Framework\\'
        }
        set_install_root
        set_windows_version win7
        WINEDLLOVERRIDES="fusion=b" quietly 300 wine net48.exe /q /norestart
        set_install_root
        set_windows_version win10
        [ -f "$windows/Microsoft.NET/Framework64/v4.0.30319/clr.dll" ] || { echo ".NET didn't install."; exit 1; }
    fi
    step "Installing WebView2"
    wget -q --show-progress -O webview2.exe 'https://go.microsoft.com/fwlink/p/?LinkId=2124703'
    quietly 400 wine webview2.exe /silent /install
fi

stop_wine
grep -qF 'edge-wine.bat' "$WINEPREFIX/system.reg" || { echo "Wine didn't save its settings. Please run this again."; exit 1; }
step "Done. Start the app with run_exe_wine.sh"
