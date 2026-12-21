"""Python <-> JavaScript bridge (exposed as window.pywebview.api)."""
from __future__ import annotations

import json
import threading
import time
import traceback
import webbrowser
from datetime import date, datetime, timedelta
from pathlib import Path

from . import (analysis, appupdate, countries, evaluation, exporter, generators, google_client, google_drive, rules, stats, ticket_sync,
               updater, version)
from .db import Database
from .paths import resource_dir
from .sources import allwyn, importer, official
from .updater import UpdateError

DEFAULT_SETTINGS = {
    "lang": "el",
    "country": "",                # chosen on the splash screen ("" = not chosen yet)
    "prices": {},                 # price per column the user set, by country code
    "sync_token": "",             # GitHub token (gist) for ticket sync between devices; "" = not connected
    "sync_gist": "",              # id of the private gist that holds the synced tickets
    "sync_provider": "github",    # github | google
    "google_tokens": {},          # Google Drive sign-in (refresh token stays on this device)
    "sync_file": "",              # id of the sync file in the app data folder of Google Drive
    "theme": "dark",
    "auto_update": True,          # download new draws when the app starts
    "check_app_updates": True,    # look for a new app version (GitHub) when the app starts
    "period": "all",
    "columns": 5,
    "algo": generators.AUTO_TICKET,
}


def _new_progress() -> dict:
    return {"running": False, "done": 0, "total": 0, "error": None, "errors": None, "result": None}


class Api:
    def __init__(self, db: Database):
        self._db = db
        self._window = None
        self._progress = _new_progress()
        self._app_progress = {"running": False, "done": 0, "total": 0, "error": None, "restart": False}
        self._release: dict | None = None
        self._next: tuple[float, dict | None] = (0.0, None)      # (time fetched, next draw with its jackpot)
        self._lock = threading.Lock()
        self._settings_lock = threading.Lock()
        self._seed_info = self._load_seed()
        self.evaluate_tickets()

    def _bind(self, window) -> None:
        self._window = window

    # offline seed -----------------------------------------------------
    def _load_seed(self) -> dict | None:
        """Pre-fill an empty database from the snapshot bundled with the app (works offline)."""
        if self._db.count():
            return None
        path = resource_dir() / "seed" / "draws.json"
        if not path.exists():
            return None
        try:
            draws = importer.parse_text(path.read_text(encoding="utf-8"), path.name)
            self._db.upsert_draws(draws)
            self._db.set_meta("seed_loaded", datetime.now().isoformat(timespec="seconds"))
            return {"count": len(draws), "last": self._db.last_date()}
        except Exception:
            traceback.print_exc()
            return None

    # settings ---------------------------------------------------------
    def get_settings(self) -> dict:
        raw = self._db.get_meta("settings")
        s = dict(DEFAULT_SETTINGS)
        if raw:
            try:
                s.update(json.loads(raw))
            except ValueError:
                pass
        return s

    def set_setting(self, key: str, value) -> dict:
        with self._settings_lock:   # read-modify-write must be atomic (UI fires calls concurrently)
            s = self.get_settings()
            if key in DEFAULT_SETTINGS:
                s[key] = value
                self._db.set_meta("settings", json.dumps(s))
            return s

    def get_locale(self, lang: str) -> dict:
        name = lang if lang in countries.languages() else "en"
        path = resource_dir() / "locales" / f"{name}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    # ticket sync between devices (private gist of the user) -------------
    def _sync_connected(self, s: dict | None = None) -> bool:
        s = s or self.get_settings()
        if s.get("sync_provider") == "google" and not (s.get("google_tokens") or {}).get("refresh_token") and s.get("sync_token"):
            self.set_setting("sync_provider", "github")        # a Google sign-in that did not finish must not hide the GitHub connection
            s = self.get_settings()
        if s.get("sync_provider") == "google":
            return bool((s.get("google_tokens") or {}).get("refresh_token"))
        return bool(s.get("sync_token"))

    def sync_status(self) -> dict:
        connected = self._sync_connected()
        s = self.get_settings()                 # after the check: it may have switched the provider back to GitHub
        return {"connected": connected, "provider": s.get("sync_provider") or "github", "gist": s.get("sync_gist") or None,
                "google_available": google_client.available(), "last": self._db.get_meta("sync_last")}

    def google_connect_start(self) -> dict:
        """Sign in with Google: opens the system browser; poll google_connect_status() until it says done."""
        if not google_client.available():
            raise ValueError("Google sign-in is not available in this build")
        t = self.get_locale(self.get_settings().get("lang") or "en")       # the page that Google leaves in the browser speaks the language of the app
        flow = google_drive.LoopbackFlow({"title": t["sync.connected_google"], "text": t["sync.google_close"], "error": t["sync.error"]})
        self._google = {"state": "waiting", "error": None, "url": flow.url}
        before = {k: self.get_settings().get(k) for k in ("sync_provider", "google_tokens", "sync_file")}

        def run():
            try:
                tokens = flow.wait(300)
                self.set_setting("sync_provider", "google")
                self.set_setting("google_tokens", tokens)
                self.set_setting("sync_file", "")
                res = self.sync_now()
                self._google = {"state": "done", "error": None, "url": None, "result": res}
            except Exception as e:          # shown in the settings page; whatever was connected before (e.g. GitHub) stays as it was
                for k, v in before.items():
                    self.set_setting(k, v)
                self._google = {"state": "error", "error": str(e), "url": None}

        threading.Thread(target=run, daemon=True).start()
        try:
            webbrowser.open(flow.url)
        except Exception:
            pass
        return dict(self._google)

    def google_connect_status(self) -> dict:
        return dict(getattr(self, "_google", None) or {"state": "idle", "error": None, "url": None})

    def sync_connect(self, token: str) -> dict:
        token = (token or "").strip()
        if not token:
            raise ValueError("token is empty")
        self.set_setting("sync_provider", "github")
        self.set_setting("sync_token", token)
        self.set_setting("sync_gist", "")
        try:
            return self.sync_now()
        except Exception:
            self.set_setting("sync_token", "")
            raise

    def sync_disconnect(self) -> dict:
        """Disconnect the provider that is in use; the credentials of the other one (if any) are kept."""
        if self.get_settings().get("sync_provider") == "google":
            self.set_setting("google_tokens", {})
            self.set_setting("sync_file", "")
        else:
            self.set_setting("sync_token", "")
            self.set_setting("sync_gist", "")
        self._google = {"state": "idle", "error": None, "url": None}
        return self.sync_status()

    def _sync_provider(self, s: dict):
        """The place the tickets are synced with: the Google Drive app data folder or a private GitHub gist."""
        if s.get("sync_provider") == "google":
            return google_drive.Drive(s["google_tokens"], s.get("sync_file") or None, on_tokens=lambda t: self.set_setting("google_tokens", t))
        return ticket_sync.Gist(s["sync_token"], s.get("sync_gist") or None)

    def sync_now(self) -> dict:
        """Merge the local tickets with the gist (last change wins per ticket) and upload the result."""
        s = self.get_settings()
        if not self._sync_connected(s):
            raise ValueError("not connected")
        gist = self._sync_provider(s)
        remote = gist.pull_or_create()
        local = [ticket_sync.sync_view(t) for t in self._db.all_tickets()]
        merged, tombs = ticket_sync.merge(local, remote, self._db.tombstones())
        changed = self._db.apply_synced(merged, tombs)
        doc = ticket_sync.to_doc(merged, tombs)
        pushed = remote is None or {k: remote.get(k) for k in ("tickets", "tombstones")} != {"tickets": doc["tickets"], "tombstones": doc["tombstones"]}
        if pushed:
            gist.push(doc)
        self.set_setting("sync_file" if s.get("sync_provider") == "google" else "sync_gist", gist.id)
        self._db.set_meta("sync_last", datetime.now().isoformat(timespec="seconds"))
        self.evaluate_tickets()
        return {**changed, "pushed": pushed, "tickets": len(merged), **self.sync_status()}

    def get_countries(self) -> dict:
        return countries.catalogue()

    # state ------------------------------------------------------------
    def get_state(self) -> dict:
        return {
            "count": self._db.count(),
            "last_draw": self._db.last_date(),
            "last_update": self._db.get_meta("last_update"),
            "seed": self._seed_info,
            "settings": self.get_settings(),
            "price": countries.effective_price(self.get_settings()),
            "default_price": countries.default_price(self.get_settings().get("country")),
            "max_columns": rules.MAX_COLUMNS,
            "algos": generators.ALGOS,
            "euro_max": rules.current_euro_max(),
            "version": version.__version__,
            "repo_configured": bool(version.GITHUB_REPO),
            "unseen_wins": self.get_tickets()["unseen_wins"],
            "sync": self._sync_connected(),
        }

    # draw-data updating -----------------------------------------------
    def start_update(self) -> dict:
        with self._lock:
            if self._progress["running"]:
                return self._progress
            self._progress = _new_progress()
            self._progress["running"] = True
        threading.Thread(target=self._run_update, daemon=True).start()
        return self._progress

    def _run_update(self) -> None:
        def prog(done, total):
            self._progress["done"], self._progress["total"] = done, total

        try:
            res = updater.update(self._db, prog)
            try:
                res["verified"] = updater.verify_with_allwyn(self._db).get("ok")
            except Exception:
                res["verified"] = None
            res["tickets"] = self.evaluate_tickets()      # cross-check saved tickets with the new draws
            self._progress["result"] = res
        except UpdateError as e:       # both sources failed: tell the UI which and why
            self._progress["error"] = str(e)
            self._progress["errors"] = e.errors
        except Exception as e:         # never crash the app
            traceback.print_exc()
            self._progress["error"] = f"{type(e).__name__}: {e}"
        finally:
            self._progress["running"] = False

    def get_progress(self) -> dict:
        return dict(self._progress)

    def diagnose(self) -> list:
        """Check every online source separately (helps when a PC gets 403 etc.)."""
        checks = [
            ("eurojackpot.com", lambda: official.fetch_day(date.fromisoformat(self._db.last_date() or "2026-10-13"))),
            ("allwyn.gr (api.opap.gr)", allwyn.last_draw),
            ("github.com", lambda: appupdate.check("octocat/Hello-World")),
        ]
        out = []
        for name, fn in checks:
            t = time.time()
            try:
                r = fn()
                ok, msg = True, "OK"
                if isinstance(r, dict) and r.get("error") and "latest" in r and r["error"] != "no releases yet":
                    ok, msg = False, r["error"]      # "no releases yet" still proves github.com is reachable
            except Exception as e:
                ok, msg = False, str(e)
            out.append({"name": name, "ok": ok, "message": msg, "ms": int((time.time() - t) * 1000)})
        return out

    # statistics -------------------------------------------------------
    @staticmethod
    def _window_for(period: str, last_date: str | None) -> tuple[str | None, str | None]:
        if period in (None, "", "all") or not last_date:
            return None, None
        if period.startswith("custom:"):
            _, a, b = period.split(":")
            return (a or None), (b or None)
        years = {"1y": 1, "3y": 3, "5y": 5, "10y": 10}.get(period)
        if years:
            end = date.fromisoformat(last_date)
            return (end - timedelta(days=365 * years)).isoformat(), None
        return None, None

    def get_stats(self, period: str = "all") -> dict:
        draws = self._db.all_draws()
        since, until = self._window_for(period, self._db.last_date())
        if period and period.startswith("last:"):   # last N draws
            n = int(period.split(":")[1])
            since = draws[-n]["date"] if len(draws) >= n else None
        s = stats.compute(draws, since, until)
        s["recent"] = draws[-10:][::-1]
        return s

    def get_draws(self, limit: int = 100) -> list:
        return self._db.all_draws()[-int(limit):][::-1]

    def get_draw(self, date_str: str) -> dict | None:
        """One draw with prize details (winners worldwide / in Greece, prize per winner)."""
        d = self._db.get_draw(date_str)
        if d:
            d["euro_max"] = rules.euro_max(date.fromisoformat(date_str))
            d["greek_data"] = date_str >= allwyn.FIRST_DATE.isoformat()
        return d

    # tickets ----------------------------------------------------------
    def generate(self, columns: int, algo: str, keep: list | None = None, period: str = "all",
                 ticket_id: int | None = None, target_date: str | None = None) -> dict:
        """Generate a ticket and store it in the history for the next draw.

        While the ticket is still unplayed and unevaluated, generating again with its ``ticket_id`` replaces it
        (so experimenting does not fill the history); a played ticket is never overwritten."""
        s = self.get_stats(period)
        if not s["n_draws"]:
            raise ValueError("no data")
        keep = [k if k else None for k in (keep or [])]
        t = generators.generate_ticket(s, int(columns), algo, keep=keep,
                                       price=countries.effective_price(self.get_settings()))
        existing = self._db.get_ticket(int(ticket_id)) if ticket_id else None
        if existing and not existing["played"] and not existing["result"]:
            target = target_date or existing["target_date"]
            self._db.update_ticket(existing["id"], columns=t["columns"], algo=algo, price=t["total"],
                                   target_date=target)
            tid, played = existing["id"], False
        else:
            target = target_date or rules.next_draw_dates(datetime.now(), 1)[0].isoformat()
            tid = self._db.add_ticket(datetime.now().isoformat(timespec="seconds"), target, algo, t["columns"],
                                      t["total"])
            played = False
        return {**t, "id": tid, "target_date": target, "played": played}

    @staticmethod
    def _clean_columns(columns: list) -> list[dict]:
        """Validate the columns sent by the UI: 1-12 columns of 5 distinct numbers 1-50 + 2 distinct Euro numbers 1-12."""
        out = []
        for c in columns or []:
            main, euro = sorted(int(n) for n in c["main"]), sorted(int(n) for n in c["euro"])
            if not importer._valid(main, euro):
                raise ValueError("invalid column")
            out.append({"main": main, "euro": euro, "algo": "manual"})
        if not 1 <= len(out) <= rules.MAX_COLUMNS:
            raise ValueError(f"columns must be 1..{rules.MAX_COLUMNS}")
        return out

    def save_manual_ticket(self, columns: list, target_date: str | None = None) -> dict:
        """A ticket picked by the user (not generated). Stored like any other ticket."""
        cols = self._clean_columns(columns)
        price = countries.effective_price(self.get_settings())
        target = target_date or rules.next_draw_dates(datetime.now(), 1)[0].isoformat()
        date.fromisoformat(target)
        tid = self._db.add_ticket(datetime.now().isoformat(timespec="seconds"), target, "manual", cols, round(price * len(cols), 2))
        return {**self._db.get_ticket(tid)}

    def analyze_columns(self, columns: list) -> dict:
        """Probabilities, expected prize, statistical profile and the history check of a ticket (see analysis.py)."""
        cols = self._clean_columns(columns)
        s = self.get_settings()
        draws = self._db.all_draws(with_details=True)
        return analysis.analyze(cols, draws, stats.compute(draws), countries.effective_price(s), s.get("country") or "")

    def get_next_jackpot(self) -> dict | None:
        """The jackpot of the next draw ({"jackpot": EUR, "draw_time": UTC ISO, "draw_id"}) from Allwyn; None when it is not
        known (offline, source down). Cached for 10 minutes, the old value is kept while the source is unreachable."""
        fetched, cached = self._next
        if time.time() - fetched < 600:
            return cached
        try:
            cached = allwyn.next_draw()
        except Exception:                       # noqa: BLE001 - a missing jackpot must never break the screen
            pass
        self._next = (time.time(), cached)
        return cached

    def get_next_draws(self, n: int = 4) -> list:
        return [d.isoformat() for d in rules.next_draw_dates(datetime.now(), int(n))]

    def set_ticket_played(self, ticket_id: int, played: bool) -> dict | None:
        self._db.update_ticket(int(ticket_id), played=1 if played else 0)
        return self._db.get_ticket(int(ticket_id))

    def set_ticket_target(self, ticket_id: int, target_date: str) -> dict | None:
        t = self._db.get_ticket(int(ticket_id))
        if t and not t["result"]:
            date.fromisoformat(target_date)          # validates
            self._db.update_ticket(t["id"], target_date=target_date)
        return self._db.get_ticket(int(ticket_id))

    def delete_ticket(self, ticket_id: int) -> bool:
        self._db.delete_ticket(int(ticket_id))
        return True

    def evaluate_tickets(self) -> dict:
        """Cross-check every ticket whose draw is now in the database. Returns newly evaluated wins."""
        wins, evaluated = [], 0
        for t in self._db.all_tickets():
            res = t["result"]
            if res and res.get("complete"):
                continue
            draw = self._db.get_draw(t["target_date"])
            if not draw:
                continue
            if res and not draw.get("details"):      # still no prize table: nothing new to learn
                continue
            new = evaluation.evaluate_ticket(t["columns"], draw)
            self._db.update_ticket(t["id"], result=new, seen=0 if (new["winning_columns"] and not res) else int(t["seen"]))
            if not res:
                evaluated += 1
                if new["winning_columns"] and t["played"]:
                    wins.append({"id": t["id"], "target_date": t["target_date"], "total_prize": new["total_prize"]})
        return {"evaluated": evaluated, "wins": wins}

    def get_tickets(self) -> dict:
        tickets = self._db.all_tickets()
        played = [t for t in tickets if t["played"]]
        done = [t for t in played if t["result"]]
        spent = round(sum(t["price"] for t in played), 2)
        won = round(sum(t["result"]["total_prize"] for t in done), 2)
        return {
            "tickets": tickets,
            "totals": {
                "tickets": len(tickets), "played": len(played), "evaluated": len(done),
                "pending": len([t for t in played if not t["result"]]),
                "spent": spent, "won": won, "net": round(won - sum(t["price"] for t in done), 2),
                "best": max([t["result"]["total_prize"] for t in done], default=0.0),
            },
            "unseen_wins": sum(1 for t in tickets if t["played"] and t["result"] and t["result"]["winning_columns"]
                               and not t["seen"]),
        }

    def mark_tickets_seen(self) -> bool:
        for t in self._db.all_tickets():
            if t["result"] and not t["seen"]:
                self._db.update_ticket(t["id"], seen=1)
        return True

    # import / export --------------------------------------------------
    def _import_draws(self, draws: list[dict]) -> dict:
        before = self._db.count()
        if draws:
            self._db.upsert_draws(draws)
            self._db.set_meta("last_import", datetime.now().isoformat(timespec="seconds"))
        self.evaluate_tickets()
        return {"found": len(draws), "added": self._db.count() - before, "total": self._db.count(),
                "last_draw": self._db.last_date()}

    def import_text(self, filename: str, text: str) -> dict:
        res = self._import_draws(importer.parse_text(text, filename))
        res["tickets"] = self._db.import_tickets(importer.parse_tickets(text))
        if res["tickets"]:
            self.evaluate_tickets()
        return res

    def import_file(self) -> dict | None:
        import webview

        if not self._window:
            return None
        res = self._window.create_file_dialog(
            webview.OPEN_DIALOG, file_types=("Data files (*.csv;*.json;*.txt)", "All files (*.*)")
        )
        if not res:
            return None
        with open(res[0], "rb") as f:
            raw = f.read()
        return self.import_text(Path(res[0]).name, raw.decode("utf-8-sig", "replace"))

    def export_text(self, fmt: str = "json") -> dict:
        """Export content as text (used by the browser/dev mode, which downloads it itself)."""
        draws = self._db.all_draws(with_details=True)
        text = exporter.to_csv(draws) if fmt == "csv" else exporter.to_json(draws, self._db.all_tickets())
        return {"filename": exporter.default_filename("csv" if fmt == "csv" else "json"), "text": text,
                "count": len(draws)}

    def export_file(self, fmt: str = "json") -> dict | None:
        import webview

        data = self.export_text(fmt)
        if not self._window:
            return None
        res = self._window.create_file_dialog(
            webview.SAVE_DIALOG, save_filename=data["filename"],
            file_types=("JSON (*.json)",) if fmt != "csv" else ("CSV (*.csv)",),
        )
        if not res:
            return None
        path = res if isinstance(res, str) else res[0]
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(data["text"])
        return {"path": str(path), "count": data["count"]}

    # application updates (GitHub releases) -----------------------------
    def check_app_update(self) -> dict:
        res = appupdate.check()
        self._release = res if res.get("newer") else None
        res = {k: v for k, v in res.items() if k not in ("zip_url", "sha_url")}
        return res

    def start_app_update(self) -> dict:
        if not self._release:
            return {"error": "no update available"}
        if self._app_progress["running"]:
            return self._app_progress
        self._app_progress = {"running": True, "done": 0, "total": 0, "error": None, "restart": False}
        threading.Thread(target=self._run_app_update, daemon=True).start()
        return self._app_progress

    def _run_app_update(self) -> None:
        def prog(done, total):
            self._app_progress["done"], self._app_progress["total"] = done, total

        try:
            appupdate.install(self._release, prog)
            self._app_progress["restart"] = True
            time.sleep(1.2)               # let the UI show "restarting"
            if self._window:
                self._window.destroy()    # the helper script replaces the files and relaunches
        except Exception as e:
            traceback.print_exc()
            self._app_progress["error"] = str(e)
        finally:
            self._app_progress["running"] = False

    def get_app_update_progress(self) -> dict:
        return dict(self._app_progress)

    def open_url(self, url: str) -> bool:
        """Open a GitHub page in the default browser (only github.com links)."""
        import webbrowser

        if not url.startswith(("https://github.com/", "https://vezrevoulis.github.io/")):
            return False
        return webbrowser.open(url)

    # window -----------------------------------------------------------
    def toggle_fullscreen(self) -> None:
        if self._window:
            self._window.toggle_fullscreen()

    def today(self) -> str:
        return datetime.now().date().isoformat()
