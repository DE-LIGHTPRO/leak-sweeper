import logging
import re
import time

from ..extract import html_to_text
from . import Doc
from .social import looks_relevant

log = logging.getLogger("sweeper.source.hackernews")

API = "https://hn.algolia.com/api/v1/search_by_date"
MAX_SEEN = 30000
INTEREST = re.compile(
    r"(?i)(private[_\- ]?key|priv[_\- ]?key|mnemonic|seed[_\- ]?phrase|secret[_\- ]?(key|phrase)|"
    r"secret\s+recovery\s+phrase|keypair|0x[a-fA-F0-9]{64}|\b[5KL][1-9A-HJ-NP-Za-km-z]{50,51}\b|"
    r"(leaked|exposed|dumped|pasted)\s+(key|seed|mnemonic|wallet))")


class HackerNewsSource:
    name = "hackernews"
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
        queries = self.cfg.get("queries") or []
        if not queries:
            return []
        hits_per = int(self.cfg.get("hits_per_query", 30))
        max_docs = int(self.cfg.get("max_docs_per_cycle", 40))
        seen = self.db.kv_get("hn_seen", {}) or {}
        now = int(time.time())
        docs = []
        changed = False
        for q in queries:
            if len(docs) >= max_docs:
                break
            try:
                r = self.session.get(API, params={"query": q, "tags": "comment", "hitsPerPage": hits_per},
                                     timeout=20)
            except Exception as e:  # noqa: BLE001
                log.warning("hackernews query failed: %s", str(e)[:140])
                continue
            if r.status_code == 429:
                self.suggested_interval = max(float(self.cfg.get("interval", 180) or 180), 300)
                log.warning("hackernews rate-limited; backing off")
                break
            if r.status_code >= 400:
                log.warning("hackernews HTTP %s: %s", r.status_code, r.text[:120])
                continue
            try:
                hits = (r.json() or {}).get("hits") or []
            except Exception:  # noqa: BLE001
                continue
            for h in hits:
                oid = str(h.get("objectID") or "")
                if not oid or oid in seen:
                    continue
                seen[oid] = now
                changed = True
                if len(docs) >= max_docs:
                    continue
                html = h.get("comment_text") or ""
                if not html:
                    continue
                text = html_to_text(html).strip()
                if not text or not (INTEREST.search(text) or looks_relevant(text)):
                    continue
                if len(text) > self.max_text_bytes:
                    text = text[: self.max_text_bytes]
                docs.append(Doc("hackernews", "https://news.ycombinator.com/item?id=%s" % oid, text))
        if changed:
            if len(seen) > MAX_SEEN:
                keep = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:MAX_SEEN]
                seen = dict(keep)
            self.db.kv_set("hn_seen", seen)
        if docs:
            log.info("hackernews: %d new comment(s) queued", len(docs))
        return docs
