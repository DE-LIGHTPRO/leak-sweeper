"""Read-only local viewer for the cloud runner's state.

Runs ONLY the dashboard web server on the Mac. It never starts the agent, never
polls Telegram, and never touches wallets or sweeps, so it is safe to run while
the GitHub Actions chain is live. It periodically downloads the latest private
state snapshot (state.db.gz) from the private state repo and serves the Mission
Control dashboard on localhost from that snapshot.

Controls (/pause, /resume, /status, ...) remain with the Telegram bot running in
the cloud; the local viewer is read-only.
"""

import copy
import gzip
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import requests

from .config import load_config, resolve_path
from .dashboard import start_dashboard

log = logging.getLogger("sweeper.cloudview")

STATE_REPO = "DE-LIGHTPRO/leak-sweeper-state"
STATE_BRANCH = "state"
STATE_PATH = "state.db.gz"
API_URL = "https://api.github.com/repos/%s/contents/%s?ref=%s" % (STATE_REPO, STATE_PATH, STATE_BRANCH)
RAW_URL = "https://raw.githubusercontent.com/%s/%s/%s" % (STATE_REPO, STATE_BRANCH, STATE_PATH)
USER_AGENT = "leak-sweeper-cloudview"


def _gh_token():
    """Token for the private state repo: env first, then the gh CLI credential."""
    for k in ("LEAK_SWEEPER_STATE_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        v = (os.environ.get(k) or "").strip()
        if v:
            return v
    gh = shutil.which("gh") or "/opt/homebrew/bin/gh"
    if not gh or not os.path.exists(gh):
        return ""
    try:
        out = subprocess.check_output([gh, "auth", "token"], stderr=subprocess.DEVNULL, timeout=15)
        return out.decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001
        return ""


def _headers(token):
    h = {"Accept": "application/vnd.github.raw", "User-Agent": USER_AGENT}
    if token:
        h["Authorization"] = "Bearer " + token
    return h


def download_snapshot(session, token=None, timeout=30):
    """Return the raw gzipped snapshot bytes from the private state repo."""
    tok = token if token is not None else _gh_token()
    last = None
    # raw.githubusercontent.com is a CDN and far more reliable than the rate-limited API here
    for url in (RAW_URL, API_URL):
        try:
            r = session.get(url, headers=_headers(tok), timeout=timeout)
            if r.status_code in (401, 403) and tok:
                fresh = _gh_token()
                if fresh and fresh != tok:
                    tok = fresh
                    r = session.get(url, headers=_headers(tok), timeout=timeout)
            if r.status_code == 200 and r.content:
                return r.content
            last = RuntimeError("%s -> HTTP %s" % (url.split("/")[2], r.status_code))
        except Exception as e:  # noqa: BLE001
            last = e
    raise RuntimeError("snapshot download failed: %s" % (str(last)[:160] if last else "unknown"))


def install_snapshot(raw, dest):
    """Validate a gzipped SQLite snapshot and atomically install it at `dest` (0600)."""
    dest = Path(dest)
    try:
        data = gzip.decompress(raw)
    except Exception as e:  # noqa: BLE001
        raise ValueError("snapshot is not valid gzip: %s" % type(e).__name__)
    if len(data) < 100 or not data.startswith(b"SQLite format 3\x00"):
        raise ValueError("snapshot is not a SQLite database")
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".cloud-viewer-", suffix=".db", dir=str(dest.parent))
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        # immutable=1 lets us validate a WAL-mode database without creating -shm/-wal files
        con = sqlite3.connect(Path(tmp).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            chk = con.execute("PRAGMA quick_check").fetchone()
            if not chk or chk[0] != "ok":
                raise ValueError("snapshot failed sqlite integrity check")
            con.execute("SELECT COUNT(*) FROM kv").fetchone()
        finally:
            con.close()
        for suf in ("-wal", "-shm"):
            try:
                os.unlink(str(dest) + suf)
            except FileNotFoundError:
                pass
        os.replace(tmp, dest)
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _sync_once(session, db_file):
    raw = download_snapshot(session)
    install_snapshot(raw, db_file)
    return len(raw)


def run_viewer(config_path=None, port=None):
    cfg = load_config(config_path)
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for name in ("urllib3", "requests"):
        logging.getLogger(name).setLevel(logging.WARNING)

    vc = cfg.get("cloud_viewer") or {}
    db_file = resolve_path(cfg, vc.get("snapshot_file", "data/cloud-viewer.db"))
    interval = max(10, int(vc.get("sync_interval", 30)))

    view_cfg = copy.deepcopy(cfg)
    view_cfg["database"] = str(db_file)
    d = dict(view_cfg.get("dashboard") or {})
    d["read_only"] = True
    if port is not None:
        d["port"] = int(port)
    view_cfg["dashboard"] = d

    session = requests.Session()
    stop = threading.Event()
    synced = threading.Event()

    def sync_loop():
        last_err = ""
        while not stop.is_set():
            try:
                n = _sync_once(session, db_file)
                if not synced.is_set():
                    log.info("cloud snapshot synced (%d bytes) -> %s", n, db_file)
                else:
                    log.debug("cloud snapshot synced (%d bytes)", n)
                synced.set()
                last_err = ""
            except Exception as e:  # noqa: BLE001
                msg = "%s: %s" % (type(e).__name__, str(e)[:160])
                if msg != last_err:
                    log.warning("cloud snapshot sync failed (will retry): %s", msg)
                    last_err = msg
            stop.wait(interval)

    t = threading.Thread(target=sync_loop, name="cloudview-sync", daemon=True)
    t.start()

    # Wait for a first snapshot (retry loop notices stop only on Ctrl+C).
    while not synced.wait(1.0):
        if not t.is_alive():
            break
    try:
        srv = start_dashboard(view_cfg, None)
    except Exception as e:  # noqa: BLE001
        log.error("dashboard failed to start: %s", str(e)[:160])
        stop.set()
        return 1
    if srv is None:
        log.error("dashboard is disabled in config.json (dashboard.enabled=false)")
        stop.set()
        return 1
    log.info("cloud viewer ready: read-only mirror of %s@%s (sync every %ss)", STATE_REPO, STATE_BRANCH, interval)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:  # noqa: BLE001
            pass
    return 0
