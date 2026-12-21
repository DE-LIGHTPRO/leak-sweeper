import logging
import logging.handlers
import os
import queue
import signal
import threading
import time

from .config import resolve_github_token, resolve_path
from .db import StateDB
from .engine import Engine
from .net import make_session
from .notify import Notifier
from .sources.bluesky import BlueskySource
from .sources.farcaster import FarcasterSource
from .sources.fourchan import FourchanSource
from .sources.gists import GistSource
from .sources.github import GitHubSource
from .sources.hackernews import HackerNewsSource
from .sources.inbox import InboxSource
from .sources.lens import LensSource
from .sources.mastodon import MastodonSource
from .sources.stackexchange import StackExchangeSource
from .sources.twitter import TwitterSource

log = logging.getLogger("sweeper.agent")


def setup_logging(cfg):
    root = logging.getLogger()
    root.setLevel(getattr(logging, str(cfg.get("log_level", "INFO")).upper(), logging.INFO))
    if root.handlers:
        return
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    log_file = resolve_path(cfg, cfg.get("log_file", "logs/agent.log"))
    log_file.parent.mkdir(parents=True, exist_ok=True)
    fh = logging.handlers.RotatingFileHandler(str(log_file), maxBytes=5 * 1024 * 1024, backupCount=3)
    fh.setFormatter(fmt)
    root.addHandler(fh)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    # Silence noisy third-party HTTP loggers.
    for name in ("urllib3", "requests", "tronpy"):
        logging.getLogger(name).setLevel(logging.WARNING)


class Agent:
    def __init__(self, cfg, db=None):
        self.cfg = cfg
        self.session = make_session()
        if db is None:
            db_path = resolve_path(cfg, cfg.get("database", "data/state.db"))
            key_path = resolve_path(cfg, cfg.get("master_key_file", "data/master.key"))
            db = StateDB(db_path, key_path)
        self.db = db
        self.notifier = Notifier(cfg, db)
        self.engine = Engine(cfg, db, session=self.session, notifier=self.notifier)
        self.token = resolve_github_token(cfg)
        max_bytes = int(cfg.get("max_text_bytes", 2 * 1024 * 1024))
        self.sources = []
        if (cfg.get("github") or {}).get("enabled", True):
            self.sources.append(GitHubSource(cfg.get("github"), db, self.session, self.token, max_bytes))
        if (cfg.get("stackexchange") or {}).get("enabled", True):
            self.sources.append(StackExchangeSource(cfg.get("stackexchange"), db, self.session, max_bytes))
        if (cfg.get("gists") or {}).get("enabled", True):
            self.sources.append(GistSource(cfg.get("gists"), db, self.session, self.token, max_bytes))
        if (cfg.get("hackernews") or {}).get("enabled", True):
            self.sources.append(HackerNewsSource(cfg.get("hackernews"), db, self.session, max_bytes))
        if (cfg.get("fourchan") or {}).get("enabled", True):
            self.sources.append(FourchanSource(cfg.get("fourchan"), db, self.session, max_bytes))
        if (cfg.get("twitter") or {}).get("enabled", True):
            self.sources.append(TwitterSource(cfg.get("twitter"), db, self.session, max_bytes))
        for key, cls in (("farcaster", FarcasterSource), ("lens", LensSource),
                         ("bluesky", BlueskySource), ("mastodon", MastodonSource)):
            if (cfg.get(key) or {}).get("enabled", True):
                self.sources.append(cls(cfg.get(key), db, self.session, max_bytes))
        if (cfg.get("inbox") or {}).get("enabled", True):
            inbox = dict(cfg.get("inbox") or {})
            inbox["_root"] = cfg.get("_root", ".")
            inbox["inbox_dir"] = cfg.get("inbox_dir", "inbox")
            self.sources.append(InboxSource(inbox, db, max_bytes))
        self._next_run = {s.name: 0.0 for s in self.sources}
        self._source_errors = {s.name: 0 for s in self.sources}
        self._source_last_ok = {s.name: 0.0 for s in self.sources}
        self._source_last_docs = {s.name: 0 for s in self.sources}
        self.started_at = int(time.time())
        self.cycles = 0
        self.last_cycle_ts = None
        self.last_cycle_stats = None
        self._last_dest_check = 0.0
        self._last_backup = 0.0
        self._last_hb_write = 0
        self._state_lock = threading.Lock()
        # Slow network sources (GitHub, Stack Exchange) poll in their own daemon threads
        # and hand documents to the main loop via a queue, so inbox polling (2 s),
        # rechecks and sweeps never wait on a rate-limited API call.
        self._bg_threads = []
        self._bg_sources = set()
        self._bg_stop = threading.Event()
        self._doc_queue = queue.Queue()
        self._bg_rechecked = 0
        self._bg_docs = 0

    def _interval(self, name):
        return float((self.cfg.get(name) or {}).get("interval", 300) or 300)

    def _source_failure(self, src, e, now):
        log.exception("source %s poll failed: %s", src.name, str(e)[:200])
        fails = self._source_errors.get(src.name, 0) + 1
        self._source_errors[src.name] = fails
        threshold = max(1, int(self.notifier.events.get("source_failure_after", 5) or 5))
        if fails >= threshold and self.notifier.enabled:
            self.notifier.notify(
                "source", "Leak source failing: %s" % src.name,
                "Source %s has failed %d polls in a row.\nLast error: %s" % (
                    src.name, fails, str(e)[:300]),
                priority=3, tags=["warning"],
                dedupe_key="sourcefail:%s:%s" % (src.name, time.strftime("%Y%m%d%H", time.localtime(now))))

    def _source_worker(self, src):
        while not self._bg_stop.is_set():
            if self.db.kv_get("paused"):
                self._bg_stop.wait(1.0)
                continue
            try:
                docs = src.poll()
                self._source_errors[src.name] = 0
                self._source_last_ok[src.name] = time.time()
                self._source_last_docs[src.name] = len(docs)
            except Exception as e:  # noqa: BLE001
                self._source_failure(src, e, time.time())
                docs = []
            iv = max(self._interval(src.name), float(getattr(src, "suggested_interval", 0) or 0))
            self._next_run[src.name] = time.time() + iv
            for doc in docs:
                if self._bg_stop.is_set():
                    break
                self._doc_queue.put((src, doc))
            self._bg_stop.wait(iv)

    def _doc_worker(self):
        """Evaluate documents from background sources without blocking inbox polling or sweeps."""
        while not self._bg_stop.is_set():
            if self.db.kv_get("paused"):
                self._bg_stop.wait(1.0)
                continue
            try:
                src, doc = self._doc_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.engine.process_doc(doc)
                self._bg_docs += 1
            except Exception as e:  # noqa: BLE001
                log.exception("processing doc %s failed: %s", doc.ref, str(e)[:200])
            finally:
                if hasattr(src, "ack"):
                    try:
                        src.ack(doc)
                    except Exception:  # noqa: BLE001
                        pass

    def _maintenance_worker(self):
        """Recheck due candidates, monitor the destination and run nightly maintenance off the main loop."""
        while not self._bg_stop.is_set():
            if not self.db.kv_get("paused"):
                now = time.time()
                try:
                    self._nightly_maintenance(now)
                except Exception as e:  # noqa: BLE001
                    log.warning("maintenance failed: %s", str(e)[:160])
                try:
                    self._check_destination(time.time())
                except Exception as e:  # noqa: BLE001
                    log.exception("destination check failed: %s", str(e)[:200])
                try:
                    self._bg_rechecked += self.engine.recheck_due()
                except Exception as e:  # noqa: BLE001
                    log.exception("recheck failed: %s", str(e)[:200])
            self._bg_stop.wait(3.0)

    def _start_source_workers(self):
        for src in self.sources:
            if getattr(src, "background", False) and src.name not in self._bg_sources:
                self._bg_sources.add(src.name)
                t = threading.Thread(target=self._source_worker, args=(src,), name="src-" + src.name, daemon=True)
                t.start()
                self._bg_threads.append(t)
        if self._bg_sources:
            t = threading.Thread(target=self._doc_worker, name="doc-worker", daemon=True)
            t.start()
            self._bg_threads.append(t)
        t = threading.Thread(target=self._maintenance_worker, name="maintenance", daemon=True)
        t.start()
        self._bg_threads.append(t)

    def _source_state(self):
        now = time.time()
        out = {}
        for s in self.sources:
            last_ok = self._source_last_ok.get(s.name, 0.0)
            out[s.name] = {
                "next_run_in": max(0, int(self._next_run.get(s.name, 0.0) - now)),
                "consecutive_failures": self._source_errors.get(s.name, 0),
                "interval_s": int(self._interval(s.name)),
                "last_ok_ts": int(last_ok) if last_ok else None,
                "last_ok_age_s": int(now - last_ok) if last_ok else None,
                "last_docs": int(self._source_last_docs.get(s.name, 0)),
            }
        return out

    def _write_heartbeat(self, now=None, force=False):
        now = int(time.time() if now is None else now)
        if not force and now - getattr(self, "_last_hb_write", 0) < 5:
            return None
        self._last_hb_write = now
        state = {
            "ts": now, "pid": os.getpid(), "started_at": self.started_at, "cycles": self.cycles,
            "last_cycle_ts": self.last_cycle_ts, "last_cycle_stats": self.last_cycle_stats,
            "dry_run": self.engine.dry_run, "paused": bool(self.db.kv_get("paused")),
            "sources": self._source_state(),
        }
        with self._state_lock:
            self.db.kv_set("agent_status", state)
        return state

    def snapshot(self):
        with self._state_lock:
            return {
                "ts": int(time.time()), "pid": os.getpid(), "started_at": self.started_at, "cycles": self.cycles,
                "last_cycle_ts": self.last_cycle_ts, "last_cycle_stats": self.last_cycle_stats,
                "dry_run": self.engine.dry_run, "paused": bool(self.db.kv_get("paused")),
                "sources": self._source_state(),
            }

    def _self_update_check(self, now):
        """Daily dependency self-update in a background thread (never blocks polling/sweeps)."""
        # Ephemeral cloud runners install the pinned deploy/requirements.txt fresh on every
        # start; upgrading packages mid-run would diverge from those pins. The orchestrator
        # sets this flag so auto-updates apply only to long-lived local/VPS installs.
        if str(os.environ.get("LEAK_SWEEPER_DISABLE_SELF_UPDATE", "")).strip().lower() in (
                "1", "true", "yes", "on"):
            return
        uc = self.cfg.get("self_update") or {}
        if not uc.get("enabled", True):
            return
        hours = float(uc.get("interval_hours", 24) or 24)
        last = float(self.db.kv_get("last_self_update_ts", 0) or 0)
        if last and now - last < hours * 3600:
            return
        self.db.kv_set("last_self_update_ts", int(now))

        def work():
            try:
                from .updater import run_update
                res = run_update(self.cfg, notifier=self.notifier)
                if res["installed_missing"] or res["upgraded"]:
                    log.info("self-update: installed_missing=%s upgraded=%s selftest_ok=%s",
                             res["installed_missing"], res["upgraded"], res["selftest_ok"])
            except Exception as e:  # noqa: BLE001
                log.warning("self-update failed: %s", type(e).__name__)

        threading.Thread(target=work, name="self-update", daemon=True).start()

    def _nightly_maintenance(self, now):
        """Periodic DB backup and dependency self-update. Failures are only logged."""
        self._self_update_check(now)
        hours = float(self.cfg.get("backup_hours", 24) or 0)
        if hours <= 0:
            return
        if self._last_backup and now - self._last_backup < hours * 3600:
            return
        last = float(self.db.kv_get("last_backup_ts", 0) or 0)
        if last and now - last < hours * 3600:
            self._last_backup = now
            return
        db_file = resolve_path(self.cfg, self.cfg.get("database", "data/state.db"))
        bdir = db_file.parent / "backups"
        path = self.db.backup(bdir, int(self.cfg.get("backup_keep", 7) or 7))
        self._last_backup = now
        if path:
            self.db.kv_set("last_backup_ts", int(now))
            log.info("state backup written: %s", path)
        else:
            log.warning("state backup failed")

    def _check_destination(self, now):
        dcfg = self.cfg.get("destination_monitor") or {}
        if not dcfg.get("enabled", True):
            return
        interval = float(dcfg.get("interval", 300) or 300)
        if self._last_dest_check and now - self._last_dest_check < interval:
            return
        self._last_dest_check = now
        try:
            snap = self.engine.check_destination_balances(notify=True)
            log.info("destination balances: %s", ", ".join(
                "%s %s %s" % (v["symbol"], v["chain"], self._fmt(v)) for v in snap.values()) or "empty")
        except Exception as e:  # noqa: BLE001
            log.warning("destination monitor failed: %s", str(e)[:160])

    @staticmethod
    def _fmt(v):
        from .engine import _fmt_raw
        return _fmt_raw(v["amount_raw"], v["decimals"])

    def _send_heartbeat(self, now):
        hours = float(self.notifier.events.get("heartbeat_hours", 0) or 0)
        if hours <= 0 or not self.notifier.enabled:
            return
        last = float(self.db.kv_get("last_heartbeat_ts", 0) or 0)
        if last and now - last < hours * 3600:
            return
        self.db.kv_set("last_heartbeat_ts", int(now))
        if not last:
            return  # first run: just record the baseline, don't notify
        stats = self.db.stats()
        dest = self.db.kv_get("dest_balances", {}) or {}
        dest_txt = ", ".join("%s %s %s" % (self._fmt(v), v["symbol"], v["chain"]) for v in dest.values()) or "empty"
        self.notifier.notify(
            "heartbeat", "leak-sweeper daily summary",
            "Alive and running (dry_run=%s).\nCandidates: %s\nSweeps recorded: %d\nDestination: %s" % (
                self.engine.dry_run, stats.get("candidates_by_status"), stats.get("txs", 0), dest_txt),
            priority=2, tags=["heartbeat"], dedupe_key="heartbeat:%s" % time.strftime("%Y%m%d%H", time.localtime(now)))

    def run_once(self, now=None, only_source=None, ignore_pause=False, maintenance=True, drain_bg=True):
        """Run any due source polls once, then recheck due candidates. Returns stats dict."""
        now = time.time() if now is None else now
        if self.db.kv_get("paused") and not ignore_pause:
            self._write_heartbeat(now)
            return {"paused": True, "docs": 0, "candidates": 0, "rechecked": 0}
        self.engine.cycle_candidates = 0
        docs_total = 0
        pending_docs = []
        if drain_bg and self._bg_sources:
            bg_limit = int(self.cfg.get("max_bg_docs_per_cycle", 10) or 10)
            while len(pending_docs) < bg_limit:
                try:
                    pending_docs.append(self._doc_queue.get_nowait())
                except queue.Empty:
                    break
        for src in self.sources:
            if only_source and src.name != only_source:
                continue
            if src.name in self._bg_sources and not only_source:
                continue  # polled by its own background thread; docs arrive via _doc_queue
            if now < self._next_run.get(src.name, 0.0):
                continue
            try:
                docs = src.poll()
                self._source_errors[src.name] = 0
                self._source_last_ok[src.name] = time.time()
                self._source_last_docs[src.name] = len(docs)
            except Exception as e:  # noqa: BLE001
                self._source_failure(src, e, now)
                docs = []
            # Sources may request a longer interval (e.g. Stack Exchange quota pacing).
            iv = max(self._interval(src.name), float(getattr(src, "suggested_interval", 0) or 0))
            self._next_run[src.name] = time.time() + iv
            for doc in docs:
                pending_docs.append((src, doc))
        for src, doc in pending_docs:
            docs_total += 1
            try:
                self.engine.process_doc(doc, priority=(src.name == "inbox"))
            except Exception as e:  # noqa: BLE001
                log.exception("processing doc %s failed: %s", doc.ref, str(e)[:200])
            finally:
                if hasattr(src, "ack"):
                    try:
                        src.ack(doc)
                    except Exception:  # noqa: BLE001
                        pass
        rechecked = 0
        if not only_source and maintenance:
            try:
                rechecked = self.engine.recheck_due()
            except Exception as e:  # noqa: BLE001
                log.exception("recheck failed: %s", str(e)[:200])
            self._check_destination(time.time())
        self.cycles += 1
        self.last_cycle_ts = int(time.time())
        self.last_cycle_stats = {"docs": docs_total, "candidates": self.engine.cycle_candidates, "rechecked": rechecked}
        self._write_heartbeat()
        return self.last_cycle_stats

    def run_forever(self, stop_event=None, dashboard=True):
        stop_event = stop_event or threading.Event()

        def _stop(signum, _frame):
            log.info("received signal %s; shutting down", signum)
            stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _stop)
            except (ValueError, OSError):
                pass
        log.info("leak-sweeper started (dry_run=%s, evm_chains=%s, notifications=%s)", self.engine.dry_run,
                 ",".join(self.engine.evm_chains.keys()) or "none",
                 ",".join(self.notifier.channel_names()) or "none")
        if dashboard:
            try:
                from .dashboard import start_dashboard
                start_dashboard(self.cfg, self)
            except Exception as e:  # noqa: BLE001
                log.warning("dashboard failed to start: %s", str(e)[:160])
        self.telegram_control = None
        try:
            from .telegram_bot import TelegramControl
            self.telegram_control = TelegramControl(self.cfg, self)
            if self.telegram_control.start() is None:
                self.telegram_control = None
        except Exception as e:  # noqa: BLE001
            log.warning("telegram control failed to start: %s", str(e)[:160])
        self._write_heartbeat()
        self._start_source_workers()
        paused_logged = False
        while not stop_event.is_set():
            try:
                now = time.time()
                if self.db.kv_get("paused"):
                    if not paused_logged:
                        log.info("agent is paused (run 'python3 -m sweeper resume' to continue)")
                        paused_logged = True
                    self._write_heartbeat(now)
                else:
                    paused_logged = False
                    stats = self.run_once(now, maintenance=False, drain_bg=False)
                    if stats.get("docs") or stats.get("candidates") or stats.get("rechecked"):
                        log.info("cycle: docs=%d candidates=%d rechecked=%d",
                                 stats["docs"], stats["candidates"], stats["rechecked"])
                    self._send_heartbeat(now)
            except Exception as e:  # noqa: BLE001
                log.exception("cycle failed: %s", str(e)[:200])
            stop_event.wait(0.25)
        self._bg_stop.set()
        if getattr(self, "telegram_control", None) is not None:
            self.telegram_control.stop()
        try:
            self.engine.shutdown()
        except Exception:  # noqa: BLE001
            pass
        log.info("leak-sweeper stopped")
