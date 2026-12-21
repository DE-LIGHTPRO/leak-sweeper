"""Two-way Telegram control: the agent long-polls getUpdates and answers commands.

Only chat ids listed in `notify.telegram.chat_id` / `allowed_chat_ids` may query or
control the bot. Replies contain only public chain data - never secrets.
"""

import logging
import threading
import time

from .config import resolve_path
from .db import StateDB
from .engine import _fmt_raw
from .notify import _scrub, resolve_telegram, telegram_api, telegram_send

log = logging.getLogger("sweeper.telegram")

HELP = (
    "leak-sweeper commands:\n"
    "/status - liveness, candidate counts, destination balances, last sweeps\n"
    "/sweeps - recent confirmed sweeps with explorer links\n"
    "/dest - destination wallet balances and addresses\n"
    "/events - last notification events\n"
    "/pause - stop polling/sweeping (process stays alive)\n"
    "/resume - resume polling/sweeping\n"
    "/help - this message"
)


def _ts(v):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(v)))
    except Exception:  # noqa: BLE001
        return "-"


class TelegramControl:
    def __init__(self, cfg, agent):
        self.cfg = cfg
        self.agent = agent
        self.db = agent.db
        self._stop = threading.Event()
        self._thread = None

    def _tg_cfg(self):
        tg = dict((self.cfg.get("notify") or {}).get("telegram") or {})
        tg.setdefault("_root", self.cfg.get("_root", "."))
        return tg

    def start(self):
        token, chat_id = resolve_telegram(self._tg_cfg())
        if not token or not chat_id:
            return None
        self._thread = threading.Thread(target=self._loop, name="telegram", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self):
        self._stop.set()

    def _allowed(self, chat_id):
        tg = self._tg_cfg()
        allowed = {str(chat_id)}
        for x in tg.get("allowed_chat_ids") or []:
            allowed.add(str(x))
        return allowed

    def _loop(self):
        token, chat_id = resolve_telegram(self._tg_cfg())
        allowed = self._allowed(chat_id)
        offset = int(self.db.kv_get("telegram_offset", 0) or 0)
        log.info("telegram control active for chat %s", chat_id)
        while not self._stop.is_set():
            try:
                res = telegram_api(token, "getUpdates",
                                   {"offset": offset, "timeout": 25, "allowed_updates": ["message"]},
                                   timeout=40) or []
            except Exception as e:  # noqa: BLE001
                log.debug("telegram poll failed: %s", _scrub(type(e).__name__ + ": " + str(e), (token,)))
                self._stop.wait(5)
                continue
            for upd in res:
                try:
                    offset = max(offset, int(upd.get("update_id", 0)) + 1)
                    self.db.kv_set("telegram_offset", offset)
                except Exception:  # noqa: BLE001
                    pass
                msg = upd.get("message") or {}
                chat = msg.get("chat") or {}
                cid = str(chat.get("id", ""))
                text = (msg.get("text") or "").strip()
                if not cid or not text.startswith("/"):
                    continue
                if cid not in allowed:
                    telegram_send(token, cid,
                                  "Not authorized for this bot.\nYour chat id: %s\n"
                                  "Add it as notify.telegram.chat_id in config.json to authorize." % cid)
                    continue
                try:
                    reply = self.handle(text)
                except Exception as e:  # noqa: BLE001
                    log.warning("telegram command failed: %s", type(e).__name__)
                    reply = "Command failed: %s" % type(e).__name__
                if reply:
                    telegram_send(token, cid, reply)

    def handle(self, text):
        parts = (text or "").strip().split()
        if not parts:
            return ""
        cmd = parts[0].split("@", 1)[0].lower()
        if cmd in ("/help", "/start"):
            return HELP
        if cmd == "/status":
            return self._status_text()
        if cmd == "/sweeps":
            return self._sweeps_text()
        if cmd == "/dest":
            return self._dest_text()
        if cmd == "/events":
            return self._events_text()
        if cmd == "/pause":
            self.db.kv_set("paused", True)
            return "Paused. The agent stays alive; polling/sweeping stops until /resume."
        if cmd == "/resume":
            self.db.kv_set("paused", False)
            return "Resumed."
        return "Unknown command. " + HELP

    def _status_text(self):
        from .status import build_status
        db_file = resolve_path(self.cfg, self.cfg.get("database", "data/state.db"))
        key_file = resolve_path(self.cfg, self.cfg.get("master_key_file", "data/master.key"))
        db = StateDB(db_file, key_file) if db_file.exists() else self.db
        try:
            st = build_status(self.cfg, db)
        finally:
            if db is not self.db:
                db.close()
        a = st["agent"]
        stats = st["stats"]
        by = stats.get("candidates_by_status") or {}
        lines = [
            "leak-sweeper status",
            "mode: %s%s | agent: %s" % ("DRY RUN" if st["dry_run"] else "LIVE", " | PAUSED" if st["paused"] else "",
                                          "alive" if a["alive"] else "heartbeat stale"),
            "cycles: %s | last cycle: %s | last stats: %s" % (
                a.get("cycles"), _ts(a.get("last_cycle_ts")) if a.get("last_cycle_ts") else "never",
                a.get("last_cycle_stats") or "-"),
            "candidates: %d (%s)" % (stats.get("candidates_total", 0),
                                     ", ".join("%s=%s" % (k, v) for k, v in sorted(by.items())) or "-"),
            "sweeps confirmed: %d" % sum(t["count"] for t in st["swept_totals"]),
            "destination: %s" % (", ".join("%s %s %s" % (b["amount"], b["symbol"], b["chain"])
                                            for b in st["destination"]["balances"]) or "empty"),
            "notify: %s | backup: %s" % (", ".join(st["notifications"]["channels"]) or "none",
                                         _ts(st["last_backup_ts"]) if st["last_backup_ts"] else "not yet"),
        ]
        return "\n".join(lines)

    def _sweeps_text(self):
        from .status import build_status
        db_file = resolve_path(self.cfg, self.cfg.get("database", "data/state.db"))
        db = StateDB(db_file) if db_file.exists() else self.db
        try:
            st = build_status(self.cfg, db)
        finally:
            if db is not self.db:
                db.close()
        if not st["recent_sweeps"]:
            return "No confirmed sweeps yet."
        lines = ["Recent confirmed sweeps:"]
        for s in st["recent_sweeps"][:8]:
            lines.append("%s  %s %s on %s\nfrom %s\n%s" % (
                _ts(s["ts"]), s["amount"], s["symbol"], s["chain"], s["from"], s["url"] or s["txid"] or "-"))
        if st["swept_totals"]:
            lines.append("Totals: " + ", ".join("%s %s %s (%d tx)" % (
                t["amount"], t["symbol"], t["chain"], t["count"]) for t in st["swept_totals"]))
        return "\n".join(lines)

    def _dest_text(self):
        snap = self.db.kv_get("dest_balances", {}) or {}
        d = self.cfg["destinations"]
        lines = ["Destination wallet (hot - move funds out to a fresh wallet):",
                 "EVM: %s" % d["evm"], "TRON: %s" % d["tron"], "BTC: %s" % d["btc"], "SOL: %s" % d["solana"], "Balances:"]
        if snap:
            for v in snap.values():
                lines.append("  %s %s on %s" % (_fmt_raw(v["amount_raw"], v["decimals"]), v["symbol"], v["chain"]))
        else:
            lines.append("  (no snapshot yet)")
        ts = self.db.kv_get("dest_balances_ts")
        if ts:
            lines.append("checked: %s" % _ts(ts))
        return "\n".join(lines)

    def _events_text(self):
        ev = self.db.recent_events(limit=8)
        if not ev:
            return "No notification events yet."
        return "\n".join("%s [%s] %s%s" % (_ts(e["ts"]), e["kind"], e["title"],
                                           "" if e["delivered"] else " (undelivered)") for e in ev)
