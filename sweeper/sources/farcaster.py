import logging
import time

from ..extract import html_to_text
from . import Doc
from .social import DEFAULT_QUERIES, looks_relevant, trim_seen

log = logging.getLogger("sweeper.source.farcaster")

ENDPOINTS = ("https://client.warpcast.com/v2/search-casts", "https://api.warpcast.com/v2/search-casts")


class FarcasterSource:
    """Watches Farcaster (Warpcast) search for leaked keys and bare mnemonic phrases."""

    name = "farcaster"
    background = True

    def __init__(self, cfg, db, session, max_text_bytes):
        self.cfg = cfg or {}
        self.db = db
        self.session = session
        self.max_text_bytes = max_text_bytes
        self.suggested_interval = 0

    def poll(self):
        if not self.cfg.get("enabled", True):
            return []
        queries = self.cfg.get("queries") or list(DEFAULT_QUERIES)
        if not queries:
            return []
        max_docs = int(self.cfg.get("max_docs_per_cycle", 30) or 30)
        max_age_days = float(self.cfg.get("max_age_days", 7) or 7)
        spacing = float(self.cfg.get("request_spacing_s", 1.5) or 1.5)
        limit = int(self.cfg.get("limit", 25) or 25)
        seen = self.db.kv_get("farcaster_seen", {}) or {}
        now = int(time.time())
        docs = []
        changed = False
        got_any = False
        last_req = 0.0
        headers = {"Accept": "application/json", "Origin": "https://warpcast.com",
                   "Referer": "https://warpcast.com/"}
        for q in queries:
            if len(docs) >= max_docs:
                break
            wait = last_req + spacing - time.time()
            if wait > 0:
                time.sleep(wait)
            casts = None
            rate_limited = False
            for url in ENDPOINTS:
                try:
                    r = self.session.get(url, params={"q": q, "limit": limit}, headers=headers, timeout=20)
                except Exception as e:  # noqa: BLE001
                    last_req = time.time()
                    log.debug("farcaster %s failed: %s", url, str(e)[:100])
                    continue
                last_req = time.time()
                if r.status_code == 429:
                    rate_limited = True
                    try:
                        ra = int(r.headers.get("retry-after") or 0)
                        if ra:
                            self.suggested_interval = max(self.suggested_interval, min(ra, 900))
                    except Exception:  # noqa: BLE001
                        pass
                    continue
                if r.status_code != 200:
                    continue
                try:
                    res = (r.json() or {}).get("result") or {}
                    casts = res.get("casts") or []
                    got_any = True
                    break
                except Exception:  # noqa: BLE001
                    continue
            if rate_limited and casts is None:
                self.suggested_interval = max(self.suggested_interval, 60)
                break
            if casts is None:
                continue
            for c in casts:
                h = str(c.get("hash") or "")
                if not h or h in seen:
                    continue
                seen[h] = now
                changed = True
                if len(docs) >= max_docs:
                    continue
                ts = c.get("timestamp")
                try:
                    ts_s = float(ts) / 1000.0 if ts else 0.0
                except (TypeError, ValueError):
                    ts_s = 0.0
                if max_age_days > 0 and ts_s and now - ts_s > max_age_days * 86400:
                    continue
                text = html_to_text(c.get("text") or "").strip()
                if not text or not looks_relevant(text):
                    continue
                if len(text) > self.max_text_bytes:
                    text = text[: self.max_text_bytes]
                author = c.get("author") or {}
                user = author.get("username") or ("fid%s" % author.get("fid"))
                ref = "https://warpcast.com/%s/%s" % (user, h[:10])
                docs.append(Doc("farcaster", ref, text))
        if changed:
            self.db.kv_set("farcaster_seen", trim_seen(seen))
        if not got_any and queries:
            raise RuntimeError("no Farcaster search endpoint responded")
        if docs:
            log.info("farcaster: %d new post(s) queued (queries=%d)", len(docs), len(queries))
        else:
            log.info("farcaster: polled %d queries, no new matching post(s)", len(queries))
        return docs
