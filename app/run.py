"""Double-click launcher: starts the server without debug mode or the
auto-reloader, in a background thread, then opens it in a native app
window (via pywebview) instead of a regular browser tab - no address
bar, tabs, or bookmarks, just the app itself. Closing that window ends
the whole program, server included (see _on_closed below), so there's
never a bare console window or a server still quietly listening after
the user thinks they've closed the program.

On Windows that window needs Microsoft's WebView2 runtime. Without it
pywebview silently falls back to the Internet Explorer engine, which can't
run this app's pages - so in that case Edge or Chrome is opened instead, in
a window of its own, or failing that the default browser (_open_in_browser).
The same happens if WebView2 is there but the page never shows up in the
window (_replace_window_if_blank).

Use `python app.py` instead for development, which keeps Flask's debug
mode/auto-reload and opens in your own regular browser - the webview
window has no DevTools, address bar, or reload button."""

import os

# QtWebEngine (pywebview's Linux fallback backend, via requirements.txt's
# [qt] extra - GTK+WebKit has no pure-pip install path there) bundles its
# own Chromium renderer, which tries to set up a sandbox at startup; on
# many Linux setups (restricted user namespaces, some container/
# filesystem configurations) that check fails hard with a native abort
# before Python ever gets a chance to catch anything. Harmless to disable
# everywhere: it only does anything on the Qt backend, so it's a no-op on
# Windows (WebView2/edgechromium) and macOS (Cocoa/WebKit), and this is
# our own local server, not untrusted web content. Must be set before Qt
# itself initializes, which happens lazily inside webview.start() below -
# setting it this early is simplest and always early enough.
os.environ.setdefault("QTWEBENGINE_DISABLE_SANDBOX", "1")

import logging
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

import webview

import app
import models


def _wait_until_ready(url, timeout_seconds=15):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(url, timeout=0.5)
            return
        except (OSError, urllib.error.URLError):
            time.sleep(0.25)  # server socket isn't listening yet - keep polling


def _on_closed():
    """The server runs as a daemon thread with no clean stop() of its
    own (Flask's dev server is meant to run for a process's whole
    lifetime), so the simplest way to guarantee it - and everything
    else - actually goes away the moment the window closes is to end
    the process outright, rather than trying to tear down each piece
    individually. SQLite's WAL mode (db.get_connection) is specifically
    built to tolerate exactly this kind of abrupt stop without
    corruption, so this is safe even mid-write."""
    os._exit(0)


WINDOW_WIDTH, WINDOW_HEIGHT = 1400, 900

WEBVIEW2_DOWNLOAD_PAGE = "https://developer.microsoft.com/microsoft-edge/webview2/"
_WEBVIEW2_CLIENT = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
_DOTNET_462_RELEASE = 394802  # the oldest .NET Framework pywebview uses WebView2 with


def _registry_value(root, path, name):
    import winreg
    try:
        with winreg.OpenKey(getattr(winreg, root), path) as key:
            return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return None


def _has_webview2():
    """Microsoft's documented check: the runtime's version ("pv") under any
    of these keys, set and not 0.0.0.0."""
    versions = [
        _registry_value("HKEY_LOCAL_MACHINE", rf"SOFTWARE\WOW6432Node\{_WEBVIEW2_CLIENT}", "pv"),
        _registry_value("HKEY_LOCAL_MACHINE", rf"SOFTWARE\{_WEBVIEW2_CLIENT}", "pv"),
        _registry_value("HKEY_CURRENT_USER", rf"SOFTWARE\{_WEBVIEW2_CLIENT}", "pv"),
    ]
    dotnet = _registry_value(
        "HKEY_LOCAL_MACHINE", r"SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full", "Release"
    )
    return any(v and v != "0.0.0.0" for v in versions) and (dotnet or 0) >= _DOTNET_462_RELEASE


def _find_chromium_browser():
    """Path of an installed Edge or Chrome, or None."""
    for exe in ("msedge.exe", "chrome.exe"):
        for root in ("HKEY_LOCAL_MACHINE", "HKEY_CURRENT_USER"):
            path = _registry_value(
                root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}", ""
            )
            path = (path or "").strip('"')
            if path and Path(path).is_file():
                return path
    return None


def _open_in_browser(url, reason):
    """Run without the app's own window: in Edge or Chrome with no address
    bar or tabs, else in the default browser. Returns when the program
    should end."""
    # The pages poll the server every second; don't scroll this message away.
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    print(f"\n{reason}\n"
          "Програмата ще се отвори в браузър. За да работи в собствен прозорец, инсталирайте\n"
          f"(или преинсталирайте) WebView2 Runtime (безплатно, от Microsoft): {WEBVIEW2_DOWNLOAD_PAGE}\n", flush=True)
    browser = _find_chromium_browser()
    if browser:
        # A profile of its own makes this a separate browser process, which
        # ends when its window is closed - that's how we know to stop.
        profile = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "SolarStudio" / "browser"
        started = time.monotonic()
        size_args = (
            ["--start-maximized"] if models.get_window_mode() == "maximized"
            else [f"--window-size={WINDOW_WIDTH},{WINDOW_HEIGHT}"]
        )
        try:
            result = subprocess.run([
                browser, f"--app={url}", f"--user-data-dir={profile}", *size_args,
                "--no-first-run", "--no-default-browser-check", "--disable-background-mode",
            ], check=False)
            if time.monotonic() - started > 5:
                return
            # Gone at once: either it handed the window over to another process
            # (nothing to wait for, keep serving as below) or it doesn't work.
            if result.returncode != 0:
                webbrowser.open(url)
        except OSError:
            webbrowser.open(url)
    else:
        webbrowser.open(url)
    print("Затворете този черен прозорец, за да спрете програмата.", flush=True)
    while True:
        time.sleep(3600)


class _WindowApi:
    """Exposed to the page as window.pywebview.api.* (see create_window's
    js_api= below) - the frameless window has no native title bar, so the
    app's own 4 buttons (main.js) call back into here for what that bar
    would otherwise do. ._window is filled in right after create_window()
    returns, since the window doesn't exist yet when this is constructed.

    Everything kept here must start with "_": pywebview walks every other
    attribute, recursively, for functions to expose to the page. Through the
    window that reaches the native WinForms form, whose objects never end
    (AccessibilityObject.Bounds.Empty.Empty...) - the page's API and its
    loaded event then never arrive."""

    def __init__(self):
        self._window = None
        self._maximized = False

    def _mark_maximized(self):
        self._maximized = True

    def _mark_restored(self):
        self._maximized = False

    def minimize(self):
        self._window.minimize()

    def toggle_maximize(self):
        self._window.restore() if self._maximized else self._window.maximize()

    def close(self):
        self._window.destroy()


PAGE_LOAD_TIMEOUT_SECONDS = 20  # normally it takes a second or two


def _replace_window_if_blank(window, page_loaded, window_given_up):
    """Wait for the first page to load in the app's window. If it doesn't,
    WebView2 is installed but not working: close the blank window and carry
    on in a browser. Runs in its own thread and ends the program itself, so
    it doesn't depend on the window's thread still responding."""
    if page_loaded.wait(PAGE_LOAD_TIMEOUT_SECONDS):
        return
    window_given_up.set()  # closing the window mustn't end the program now
    threading.Thread(target=window.destroy, daemon=True).start()
    _open_in_browser(f"http://127.0.0.1:{app.PORT}/", "WebView2 е инсталиран, но не показа страницата.")
    _on_closed()


if __name__ == "__main__":
    if sys.stdout is not None:
        # Never let a message in Cyrillic stop the program on a console (or a
        # log file) whose encoding can't show it.
        sys.stdout.reconfigure(errors="replace")

    url = f"http://127.0.0.1:{app.PORT}/"

    server_thread = threading.Thread(
        target=app.run_server, kwargs={"debug": False, "open_browser": False}, daemon=True
    )
    server_thread.start()
    _wait_until_ready(url)

    if sys.platform == "win32" and not _has_webview2():
        _open_in_browser(url, "На този компютър липсва WebView2.")
        _on_closed()

    # The titlebar div carries the default "pywebview-drag-region" class
    # (base.html) so its own background - not the buttons inside it - can
    # still move the window with no native title bar. DIRECT_TARGET_ONLY
    # makes that exact, so the minimize/help/settings/close buttons nested
    # inside it stay normally clickable instead of starting a drag.
    webview.settings["DRAG_REGION_DIRECT_TARGET_ONLY"] = True

    window_api = _WindowApi()

    # x/y are left unset below - pywebview centers the window on the screen
    # itself whenever no position is given, so "default" needs nothing extra.
    window = webview.create_window(
        "Solar Studio", url,
        width=WINDOW_WIDTH, height=WINDOW_HEIGHT, min_size=(1000, 650),
        frameless=True, easy_drag=False, js_api=window_api,
    )
    window_api._window = window
    window.events.maximized += window_api._mark_maximized
    window.events.restored += window_api._mark_restored
    if models.get_window_mode() == "maximized":
        # Asking for this straight from create_window's own maximized= flag
        # is unreliable on at least one Linux/Qt setup (the window manager
        # ignores a maximize request made before the window is actually
        # shown) - window.maximize() is decorated to wait for the "shown"
        # event itself, which sidesteps that race on every platform.
        window.events.shown += window.maximize
    page_loaded = threading.Event()
    window_given_up = threading.Event()
    window.events.loaded += lambda: page_loaded.set()
    window.events.closed += lambda: None if window_given_up.is_set() else _on_closed()
    if sys.platform == "win32":
        threading.Thread(
            target=_replace_window_if_blank, args=(window, page_loaded, window_given_up), daemon=True
        ).start()
    try:
        webview.start()
    except Exception as exc:
        if sys.platform != "win32":
            raise
        if not window_given_up.is_set():
            window_given_up.set()
            page_loaded.set()  # this is the fallback, the thread above needn't bother
            _open_in_browser(url, f"Прозорецът на програмата не можа да се отвори ({exc}).")
            _on_closed()
    # The window is gone but the program isn't: _replace_window_if_blank has
    # taken over, and ends the program when it's done.
    while window_given_up.is_set():
        time.sleep(3600)
