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
STATE_GIT_URL = "https://github.com/DE-LIGHTPRO/leak-sweeper-state.git"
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


def git_fetch_snapshot(repo_dir, timeout=45):
    """Fetch the latest state branch over git and return the gzipped snapshot bytes.

    raw.githubusercontent.com is CDN-cached for several minutes, and the REST API is
    slow/flaky on some networks; a shallow git fetch always returns the freshly
    pushed snapshot. The bare cache is pruned after each fetch so it stays tiny.
    """
    repo_dir = Path(repo_dir)
    repo_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(repo_dir, 0o700)
    except OSError:
        pass
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    path = env.get("PATH", "")
    if "/opt/homebrew/bin" not in path.split(":"):
        env["PATH"] = "/opt/homebrew/bin:" + path
    git = shutil.which("git") or "/usr/bin/git"
    if not (repo_dir / "HEAD").exists():
        subprocess.run([git, "init", "--bare", "-q", str(repo_dir)], check=True, env=env,
                       timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    gh = shutil.which("gh", path=env["PATH"]) or "/opt/homebrew/bin/gh"
    base = [git, "-C", str(repo_dir), "-c", "credential.helper="]
    if os.path.exists(gh):
        base += ["-c", "credential.helper=!%s auth git-credential" % gh]
    base += ["-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=15"]
    r = subprocess.run(base + ["fetch", "-q", "--depth=1", "--no-tags", STATE_GIT_URL, STATE_BRANCH],
                       env=env, timeout=timeout, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if r.returncode != 0:
        raise RuntimeError("git fetch failed: " + r.stderr.decode("utf-8", "replace")[-160:])
    r = subprocess.run([git, "-C", str(repo_dir), "show", "FETCH_HEAD:" + STATE_PATH],
                       env=env, timeout=20, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError("git show failed: " + r.stderr.decode("utf-8", "replace")[-160:])
    raw = r.stdout
    # The state branch is force-pushed single-commit snapshots: drop old objects.
    subprocess.run([git, "-C", str(repo_dir), "reflog", "expire", "--expire=now", "--all"],
                   env=env, timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run([git, "-C", str(repo_dir), "gc", "--prune=now", "-q"],
                   env=env, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return raw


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


def _sync_once(session, db_file, repo_dir):
    try:
        raw = git_fetch_snapshot(repo_dir)
    except Exception as e:  # noqa: BLE001
        log.debug("git snapshot fetch failed (%s); trying HTTP fallback", str(e)[:120])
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
    repo_dir = resolve_path(cfg, vc.get("git_cache", "data/cloud-viewer-state.git"))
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
                n = _sync_once(session, db_file, repo_dir)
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
