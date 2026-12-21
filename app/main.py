"""Entry point.

Normal mode: native window (pywebview + WebView2).
Fallback mode: if that cannot start (e.g. pythonnet / .NET problems on some PCs) the UI is served from a
local server and opened in Edge/Chrome "app mode" (a chrome-less window). Force it with --browser.
"""
from __future__ import annotations

import os
import subprocess
import sys
import traceback
import webbrowser
from datetime import datetime
from pathlib import Path

from .api import Api
from .db import Database
from .paths import data_dir, resource_dir
from .server import AppServer
from .unblock import unblock_app


def _log(msg: str) -> None:
    try:
        with open(data_dir() / "startup.log", "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
    except OSError:
        pass


def _run_native(api: Api) -> None:
    n = unblock_app()            # downloaded-from-internet flag blocks pythonnet on some PCs; must precede the import
    if n:
        _log(f"removed the internet-download flag from {n} files")
    import webview

    index = resource_dir() / "ui" / "index.html"
    window = webview.create_window(
        "EuroJackpot Analyzer", url=str(index), js_api=api, width=1320, height=860,
        min_size=(900, 600), background_color="#0b1020",
    )
    api._bind(window)
    storage = data_dir() / "webview"
    storage.mkdir(exist_ok=True)
    extra = {"icon": str(resource_dir() / "ui" / "icon.ico")} if sys.platform == "win32" else {}
    # macOS: the default (persistent) WKWebView store keeps the old app.js / styles.css of the previous version (same file path,
    # so after an update the new buttons were missing). Nothing in the UI needs persistent web storage (settings live in the
    # database), so the Mac app uses a non-persistent store and always loads the files of the installed version.
    private = sys.platform == "darwin"
    webview.start(storage_path=str(storage), private_mode=private, debug="--debug" in sys.argv, **extra)


def _find_browser() -> str | None:
    if sys.platform != "win32":
        return None                                   # no Edge app mode outside Windows: use the default browser
    roots = [os.environ.get(k) for k in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData")]
    rel = [r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"]
    for r in rel:
        for root in roots:
            if root and Path(root, r).exists():
                return str(Path(root, r))
    return None


def _run_browser(api: Api) -> None:
    server = AppServer(api)
    server.start()
    exe = _find_browser()
    if exe:
        profile = data_dir() / "browser-profile"      # own profile: separate window, closes independently
        subprocess.Popen([exe, f"--app={server.url}", f"--user-data-dir={profile}", "--window-size=1320,860",
                          "--no-first-run", "--no-default-browser-check"])
    else:
        webbrowser.open(server.url)                   # last resort: a normal browser tab
    server.wait_until_window_closed()
    server.stop()


def selftest() -> int:
    """Start everything except the window (used by the macOS build to prove the bundle works)."""
    import tempfile

    import webview

    from . import version

    with tempfile.TemporaryDirectory() as tmp:
        db = Database(Path(tmp) / "selftest.db")
        api = Api(db)
        state = api.get_state()
        assert state["count"] > 0 and api.get_locale("de")["nav.history"], "bundled data/locales missing"
        assert api.get_countries()["countries"], "countries.json missing"
        db.close()
    import ssl
    import urllib.error
    import urllib.request

    from . import tls

    try:                        # the bundled Python must trust the usual root certificates (macOS had none)
        urllib.request.urlopen("https://api.github.com", timeout=20, context=tls.context()).close()
    except urllib.error.URLError as e:
        if isinstance(getattr(e, "reason", None), ssl.SSLCertVerificationError):
            print(f"selftest FAILED: TLS certificates are not trusted: {e}")
            return 1
    except OSError:
        pass                    # offline runner: not a certificate problem
    try:
        from importlib.metadata import version as dist_version

        wv = dist_version("pywebview")
    except Exception:
        wv = "?"
    print(f"selftest ok: app {version.__version__}, {state['count']} draws, pywebview {wv}, window module {webview.__name__}")
    return 0


def main() -> None:
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    db = Database()
    api = Api(db)
    try:
        if "--browser" in sys.argv:
            _run_browser(api)
        else:
            try:
                _run_native(api)
            except Exception:
                _log("native window failed, using browser fallback:\n" + traceback.format_exc())
                _run_browser(api)
    finally:
        db.close()


if __name__ == "__main__":
    main()
