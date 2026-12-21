import json
import logging
import time
from datetime import datetime

from ..extract import html_to_text
from . import Doc
from .social import DEFAULT_QUERIES, looks_relevant, trim_seen

log = logging.getLogger("sweeper.source.lens")

API_URL = "https://api.lens.xyz/graphql"

# Lens v3 public search across posts; only common metadata types are selected.
POSTS_QUERY = """
query SearchPosts($q: String!) {
  posts(request: { filter: { searchQuery: $q }, pageSize: TEN }) {
    items {
      __typename
      ... on Post {
        id
        slug
        timestamp
        author { username { value } address }
        metadata {
          __typename
          ... on TextOnlyMetadata { content }
          ... on ArticleMetadata { content }
          ... on LinkMetadata { content }
          ... on ImageMetadata { content }
          ... on VideoMetadata { content }
        }
      }
    }
  }
}
"""


def _age_seconds(ts, now):
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return now - dt.timestamp()
    except Exception:  # noqa: BLE001
        return None


class LensSource:
    """Watches Lens Protocol public post search for leaked keys and bare mnemonics."""

    name = "lens"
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
        max_age_days = float(self.cfg.get("max_age_days", 30) or 30)
        spacing = float(self.cfg.get("request_spacing_s", 1.5) or 1.5)
        seen = self.db.kv_get("lens_seen", {}) or {}
        now = int(time.time())
        docs = []
        changed = False
        got_any = False
        last_req = 0.0
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        for q in queries:
            if len(docs) >= max_docs:
                break
            wait = last_req + spacing - time.time()
            if wait > 0:
                time.sleep(wait)
            payload = {"query": POSTS_QUERY, "variables": {"q": q}}
            try:
                r = self.session.post(API_URL, json=payload, headers=headers, timeout=20)
            except Exception as e:  # noqa: BLE001
                last_req = time.time()
                log.debug("lens query failed: %s", str(e)[:120])
                continue
            last_req = time.time()
            if r.status_code == 429:
                self.suggested_interval = max(self.suggested_interval, 120)
                log.info("lens rate-limited; backing off")
                break
            if r.status_code != 200:
                log.debug("lens HTTP %s: %s", r.status_code, r.text[:140])
                continue
            try:
                j = r.json() or {}
            except Exception:  # noqa: BLE001
                continue
            if j.get("errors"):
                log.debug("lens graphql errors: %s", str(j.get("errors"))[:160])
            posts = (((j.get("data") or {}).get("posts") or {}).get("items")) or []
            got_any = True
            for p in posts:
                pid = str(p.get("id") or "")
                if not pid or pid in seen:
                    continue
                seen[pid] = now
                changed = True
                if len(docs) >= max_docs:
                    continue
                age = _age_seconds(p.get("timestamp"), now)
                if max_age_days > 0 and age is not None and age > max_age_days * 86400:
                    continue
                content = ((p.get("metadata") or {}).get("content")) or ""
                text = html_to_text(content).strip()
                if not text or not looks_relevant(text):
                    continue
                if len(text) > self.max_text_bytes:
                    text = text[: self.max_text_bytes]
                slug = p.get("slug") or pid
                docs.append(Doc("lens", "https://hey.xyz/posts/%s" % slug, text))
        if changed:
            self.db.kv_set("lens_seen", trim_seen(seen))
        if not got_any and queries:
            raise RuntimeError("Lens GraphQL API did not respond")
        if docs:
            log.info("lens: %d new post(s) queued (queries=%d)", len(docs), len(queries))
        else:
            log.info("lens: polled %d queries, no new matching post(s)", len(queries))
        return docs
