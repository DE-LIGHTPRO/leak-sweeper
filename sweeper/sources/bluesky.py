import logging
import time
from datetime import datetime

from ..extract import html_to_text
from . import Doc
from .social import DEFAULT_QUERIES, looks_relevant, trim_seen

log = logging.getLogger("sweeper.source.bluesky")

SEARCH_URL = "https://api.bsky.app/xrpc/app.bsky.feed.searchPosts"


def _age_seconds(ts, now):
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return now - dt.timestamp()
    except Exception:  # noqa: BLE001
        return None


class BlueskySource:
    """Watches Bluesky (AT Protocol) public post search for leaked keys and bare mnemonics."""

    name = "bluesky"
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
        seen = self.db.kv_get("bluesky_seen", {}) or {}
        now = int(time.time())
        docs = []
        changed = False
        got_any = False
        last_req = 0.0
        headers = {"Accept": "application/json", "User-Agent": "leak-sweeper/1.0"}
        for q in queries:
            if len(docs) >= max_docs:
                break
            wait = last_req + spacing - time.time()
            if wait > 0:
                time.sleep(wait)
            try:
                r = self.session.get(SEARCH_URL, params={"q": q, "limit": limit, "sort": "latest"},
                                     headers=headers, timeout=20)
            except Exception as e:  # noqa: BLE001
                last_req = time.time()
                log.debug("bluesky query failed: %s", str(e)[:120])
                continue
            last_req = time.time()
            if r.status_code == 429:
                self.suggested_interval = max(self.suggested_interval, 120)
                log.info("bluesky rate-limited; backing off")
                break
            if r.status_code != 200:
                log.debug("bluesky HTTP %s: %s", r.status_code, r.text[:140])
                continue
            try:
                posts = (r.json() or {}).get("posts") or []
            except Exception:  # noqa: BLE001
                continue
            got_any = True
            for p in posts:
                uri = str(p.get("uri") or "")
                if not uri or uri in seen:
                    continue
                seen[uri] = now
                changed = True
                if len(docs) >= max_docs:
                    continue
                rec = p.get("record") or {}
                age = _age_seconds(rec.get("createdAt"), now)
                if max_age_days > 0 and age is not None and age > max_age_days * 86400:
                    continue
                text = html_to_text(rec.get("text") or "").strip()
                if not text or not looks_relevant(text):
                    continue
                if len(text) > self.max_text_bytes:
                    text = text[: self.max_text_bytes]
                handle = (p.get("author") or {}).get("handle") or "unknown"
                rkey = uri.rsplit("/", 1)[-1]
                ref = "https://bsky.app/profile/%s/post/%s" % (handle, rkey)
                docs.append(Doc("bluesky", ref, text))
        if changed:
            self.db.kv_set("bluesky_seen", trim_seen(seen))
        if not got_any and queries:
            raise RuntimeError("Bluesky search endpoint did not respond")
        if docs:
            log.info("bluesky: %d new post(s) queued (queries=%d)", len(docs), len(queries))
        else:
            log.info("bluesky: polled %d queries, no new matching post(s)", len(queries))
        return docs
