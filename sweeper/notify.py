"""Outbound notifications (macOS Notification Center, ntfy, Telegram, generic webhook).

Messages contain only public chain data (addresses, amounts, tx ids, explorer
links) and candidate metadata. Secret material must never be passed here.

Delivery is audited in the `events` table and de-duplicated by `dedupe_key`, so
the same sweep/funding event is not re-sent on every recheck.
"""

import logging
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

import requests

log = logging.getLogger("sweeper.notify")

MAX_ATTEMPTS = 3
MAX_MESSAGE = 1200
_TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _clip(s, n):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _scrub(text, sensitive=()):
    s = str(text)
    for item in sensitive:
        if item:
            s = s.replace(item, "***")
    return s[:200]


class _Channel:
    name = "channel"

    def send(self, kind, title, message, url, priority, tags, click):
        raise NotImplementedError


class MacOSChannel(_Channel):
    name = "macos"

    def __init__(self, cfg):
        self.sound = cfg.get("sound", "Glass") or ""

    def available(self):
        return bool(shutil.which("osascript"))

    def send(self, kind, title, message, url, priority, tags, click):
        body = _clip(message + (("\n" + url) if url else ""), 240)
        script = (
            "on run argv\n"
            "  set t to item 1 of argv\n"
            "  set b to item 2 of argv\n"
            "  set s to item 3 of argv\n"
            "  if s is \"\" then\n"
            "    display notification b with title t\n"
            "  else\n"
            "    display notification b with title t sound name s\n"
            "  end if\n"
            "end run"
        )
        subprocess.run(["osascript", "-e", script, _clip(title, 120), body, self.sound],
                       timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return True


class NtfyChannel(_Channel):
    """Push to a phone/browser via ntfy (https://ntfy.sh or self-hosted).

    The topic name acts as a shared secret; it is never logged.
    """

    name = "ntfy"

    def __init__(self, cfg):
        self.server = (cfg.get("server") or "https://ntfy.sh").rstrip("/")
        self.topic = (cfg.get("topic") or "").strip()
        self.priority = int(cfg.get("priority", 4) or 4)

    def available(self):
        if not self.topic:
            log.warning("notify.ntfy enabled but no topic configured; skipping ntfy")
            return False
        if not _TOPIC_RE.match(self.topic):
            log.warning("notify.ntfy topic must be 8-64 chars of [A-Za-z0-9_-]; skipping ntfy")
            return False
        if not self.server.startswith("https://") and "127.0.0.1" not in self.server and "localhost" not in self.server:
            log.warning("notify.ntfy server should use https://; skipping ntfy")
            return False
        return True

    def send(self, kind, title, message, url, priority, tags, click):
        headers = {
            "Title": "leak-sweeper: " + _ascii(title, 100),
            "Priority": str(max(1, min(5, priority or self.priority))),
            "Tags": ",".join(tags or ["bell"]),
            "Content-Type": "text/plain; charset=utf-8",
        }
        if click:
            headers["Click"] = click
        body = message + (("\n\n" + url) if url else "")
        try:
            r = requests.post("%s/%s" % (self.server, self.topic), data=body.encode("utf-8"),
                              headers=headers, timeout=10)
            if r.status_code >= 400:
                log.warning("ntfy delivery failed: HTTP %s", r.status_code)
                return False
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("ntfy delivery failed: %s", _scrub(type(e).__name__ + ": " + str(e), (self.topic,)))
            return False


def resolve_telegram(cfg):
    """Return (bot_token, chat_id) from notify.telegram config, env vars, or the token file.

    `cfg` may be the full config or the telegram sub-dict (with `_root` set).
    The token is never logged.
    """
    if isinstance(cfg.get("telegram"), dict):
        tg = cfg["telegram"]
    elif isinstance(cfg.get("notify"), dict) and isinstance((cfg.get("notify") or {}).get("telegram"), dict):
        tg = cfg["notify"]["telegram"]
    else:
        tg = cfg
    root = tg.get("_root") or cfg.get("_root") or "."
    token = (tg.get("bot_token") or os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        tf = tg.get("token_file") or ".telegram_token"
        try:
            p = tf if os.path.isabs(tf) else os.path.join(root, tf)
            if os.path.exists(p):
                with open(p, "r") as f:
                    token = f.read().strip()
        except OSError:
            pass
    chat_id = str(tg.get("chat_id") or os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    return token, chat_id


def telegram_api(token, method, payload=None, timeout=10):
    """Low-level Bot API call. Raises RuntimeError on any API/HTTP error (token scrubbed)."""
    try:
        r = requests.post("https://api.telegram.org/bot%s/%s" % (token, method),
                          json=payload or {}, timeout=timeout)
    except requests.RequestException as e:
        raise RuntimeError(_scrub(type(e).__name__ + ": " + str(e), (token,))) from None
    try:
        j = r.json()
    except ValueError:
        j = {}
    if r.status_code >= 400 or not j.get("ok"):
        raise RuntimeError("telegram %s failed: HTTP %s %s" % (
            method, r.status_code, str(j.get("description") or "")[:120]))
    return j.get("result")


def telegram_send(token, chat_id, text, disable_preview=True):
    try:
        telegram_api(token, "sendMessage",
                     {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": disable_preview}, timeout=8)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("telegram delivery failed: %s", _scrub(type(e).__name__ + ": " + str(e), (token,)))
        return False


def telegram_seen_chats(token, timeout=0):
    """List chats that have messaged the bot (used by `notify pair`). Returns {chat_id: info}."""
    res = telegram_api(token, "getUpdates", {"timeout": timeout, "allowed_updates": ["message"]}, timeout=timeout + 15)
    chats = {}
    for upd in res or []:
        msg = upd.get("message") or upd.get("edited_message") or {}
        chat = msg.get("chat") or {}
        cid = chat.get("id")
        if cid is None:
            continue
        name = " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x) or chat.get("title") or ""
        info = chats.setdefault(str(cid), {"chat_id": str(cid), "type": chat.get("type") or "",
                                           "name": name, "username": chat.get("username") or ""})
        info["last_text"] = (msg.get("text") or "")[:80]
    return chats


class TelegramChannel(_Channel):
    name = "telegram"

    def __init__(self, cfg):
        self.token, self.chat_id = resolve_telegram(cfg)

    def available(self):
        if not self.token or not self.chat_id:
            log.warning("notify.telegram enabled but bot_token/chat_id missing; skipping telegram")
            return False
        return True

    def send(self, kind, title, message, url, priority, tags, click):
        text = title + "\n" + message + (("\n" + url) if url else "")
        return telegram_send(self.token, self.chat_id, text)


class WebhookChannel(_Channel):
    name = "webhook"

    def __init__(self, cfg):
        self.url = (cfg.get("url") or "").strip()
        self.fmt = (cfg.get("format") or "json").lower()
        self.headers = dict(cfg.get("headers") or {})
        self.secret = self.url

    def available(self):
        if not self.url:
            log.warning("notify.webhook enabled but url missing; skipping webhook")
            return False
        if not self.url.startswith("https://") and "127.0.0.1" not in self.url and "localhost" not in self.url:
            log.warning("notify.webhook url should use https://; skipping webhook")
            return False
        return True

    def send(self, kind, title, message, url, priority, tags, click):
        text = title + "\n" + message + (("\n" + url) if url else "")
        if self.fmt == "discord":
            payload = {"content": text[:1900]}
        elif self.fmt == "slack":
            payload = {"text": text}
        else:
            payload = {"source": "leak-sweeper", "event": kind, "title": title, "message": message,
                       "url": url or "", "priority": priority, "ts": int(time.time())}
        try:
            r = requests.post(self.url, json=payload, headers=self.headers, timeout=8)
            if r.status_code >= 400:
                log.warning("webhook delivery failed: HTTP %s", r.status_code)
                return False
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("webhook delivery failed: %s", _scrub(type(e).__name__ + ": " + str(e), (self.secret,)))
            return False


def _ascii(s, n):
    s = _clip(s, n)
    s = s.encode("ascii", "ignore").decode("ascii")
    return s or "leak-sweeper"


class Notifier:
    def __init__(self, cfg, db, channels=None):
        ncfg = cfg.get("notify") or {}
        self.cfg = cfg
        self.db = db
        self.enabled = bool(ncfg.get("enabled", True))
        ev = ncfg.get("events") or {}
        self.events = {
            "sweep": bool(ev.get("sweep", True)),
            "sweep_pending": bool(ev.get("sweep_pending", True)),
            "funded": bool(ev.get("funded", True)),
            "error": bool(ev.get("error", False)),
            "destination": bool(ev.get("destination", True)),
            "source_failure_after": int(ev.get("source_failure_after", 5) or 5),
            "heartbeat_hours": float(ev.get("heartbeat_hours", 24) or 0),
        }
        if channels is None:
            channels = []
            if (ncfg.get("macos") or {}).get("enabled", True):
                ch = MacOSChannel(ncfg.get("macos") or {})
                if ch.available():
                    channels.append(ch)
            if (ncfg.get("ntfy") or {}).get("enabled", False):
                ch = NtfyChannel(ncfg.get("ntfy") or {})
                if ch.available():
                    channels.append(ch)
            if (ncfg.get("telegram") or {}).get("enabled", False):
                tg_cfg = dict(ncfg.get("telegram") or {})
                tg_cfg.setdefault("_root", cfg.get("_root", "."))
                ch = TelegramChannel(tg_cfg)
                if ch.available():
                    channels.append(ch)
            if (ncfg.get("webhook") or {}).get("enabled", False):
                ch = WebhookChannel(ncfg.get("webhook") or {})
                if ch.available():
                    channels.append(ch)
        self.channels = channels

    def channel_names(self):
        return [c.name for c in self.channels]

    def summary(self):
        ncfg = self.cfg.get("notify") or {}
        tg_cfg = dict(ncfg.get("telegram") or {})
        tg_cfg.setdefault("_root", self.cfg.get("_root", "."))
        tg_token, tg_chat = resolve_telegram(tg_cfg)
        return {
            "enabled": self.enabled,
            "channels": self.channel_names(),
            "events": self.events,
            "configured": {
                "macos": bool((ncfg.get("macos") or {}).get("enabled", True)),
                "ntfy": bool((ncfg.get("ntfy") or {}).get("enabled", False)
                             and (ncfg.get("ntfy") or {}).get("topic")),
                "telegram": bool((ncfg.get("telegram") or {}).get("enabled", False) and tg_token and tg_chat),
                "webhook": bool((ncfg.get("webhook") or {}).get("enabled", False)
                                and (ncfg.get("webhook") or {}).get("url")),
            },
        }

    def notify(self, kind, title, message, url="", priority=3, tags=None, click="", dedupe_key=None):
        """Send one notification (deduped/audited). Returns True if at least one channel accepted it."""
        if not self.enabled:
            return False
        message = _clip(message, MAX_MESSAGE)
        title = _clip(title, 160)
        if dedupe_key:
            existing = self.db.event_get(dedupe_key)
            if existing and (existing.get("delivered") or int(existing.get("attempts") or 0) >= MAX_ATTEMPTS):
                return False
            if not existing:
                self.db.event_add(kind, dedupe_key, title, message, url)
        else:
            dedupe_key = "evt:%s:%s:%d" % (kind, os.urandom(6).hex(), int(time.time()))
            self.db.event_add(kind, dedupe_key, title, message, url)

        if not self.channels:
            self.db.event_mark(dedupe_key, False, "")
            return False

        delivered, ok_names = False, []

        def _send_one(ch):
            try:
                return ch, bool(ch.send(kind, title, message, url, priority, tags, click or url)), None
            except Exception as e:  # noqa: BLE001
                return ch, False, e

        if len(self.channels) == 1:
            results = [_send_one(self.channels[0])]
        else:
            # Channels are independent: send in parallel so a slow/offline relay (e.g. ntfy)
            # never delays Telegram or macOS alerts.
            with ThreadPoolExecutor(max_workers=len(self.channels), thread_name_prefix="notify") as ex:
                results = list(ex.map(_send_one, self.channels))
        for ch, ok, err in results:
            if err is not None:
                log.warning("notification via %s failed: %s", ch.name, type(err).__name__)
            if ok:
                delivered = True
                ok_names.append(ch.name)
        self.db.event_mark(dedupe_key, delivered, ",".join(ok_names))
        if not delivered:
            log.warning("notification could not be delivered via %s: %s", ",".join(self.channel_names()), title[:120])
        return delivered

    def test(self):
        """Send a test notification through every channel. Returns per-channel results."""
        results = {}
        for ch in self.channels:
            ok = False
            try:
                ok = bool(ch.send("test", "leak-sweeper test notification",
                                  "This is a test. Sweep alerts will look like this.",
                                  "", 3, ["bell"], ""))
            except Exception as e:  # noqa: BLE001
                log.warning("test via %s failed: %s", ch.name, type(e).__name__)
            results[ch.name] = ok
        return results


# ---------------------------------------------------------------------------
# explorer links
# ---------------------------------------------------------------------------

from .config import EVM_CHAINS as _EVM_CHAINS

EVM_CHAIN_NAMES = tuple(_EVM_CHAINS.keys())


def explorer_url(cfg, chain, txid):
    if not txid:
        return ""
    txid = str(txid)
    if chain in EVM_CHAIN_NAMES:
        spec = ((cfg.get("evm") or {}).get("chains") or {}).get(chain) or {}
        tpl = spec.get("explorer_tx")
        if not tpl:
            from .config import EVM_CHAINS
            tpl = (EVM_CHAINS.get(chain) or {}).get("explorer_tx")
        return tpl.format(txid=txid) if tpl else ""
    if chain == "tron":
        return "https://tronscan.org/#/transaction/" + txid
    if chain in ("bitcoin", "btc"):
        return "https://mempool.space/tx/" + txid
    if chain == "solana":
        return "https://solscan.io/tx/" + txid
    return ""
