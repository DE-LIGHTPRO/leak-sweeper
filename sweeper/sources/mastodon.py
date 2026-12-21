import logging
import time
from datetime import datetime
from urllib.parse import quote

from ..extract import html_to_text
from . import Doc
from .social import looks_relevant, trim_seen

log = logging.getLogger("sweeper.source.mastodon")

DEFAULT_HOSTS = ["https://mastodon.social", "https://c.im"]
DEFAULT_TAGS = ["crypto", "bitcoin", "ethereum", "web3", "solana", "defi"]
MAX_SEEN = 30000


def _age_seconds(ts, now):
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return now - dt.timestamp()
    except Exception:  # noqa: BLE001
        return None


class MastodonSource:
    """Watches public Mastodon hashtag timelines for leaked keys and bare mnemonics."""

    name = "mastodon"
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
        hosts = self.cfg.get("hosts") or list(DEFAULT_HOSTS)
        tags = self.cfg.get("tags") or list(DEFAULT_TAGS)
        if not hosts or not tags:
            return []
        max_docs = int(self.cfg.get("max_docs_per_cycle", 25) or 25)
        max_age_days = float(self.cfg.get("max_age_days", 7) or 7)
        spacing = float(self.cfg.get("request_spacing_s", 1.0) or 1.0)
        per_tag = int(self.cfg.get("per_tag", 20) or 20)
        seen = self.db.kv_get("mastodon_seen", {}) or {}
        now = int(time.time())
        docs = []
        changed = False
        got_any = False
        last_req = 0.0
        headers = {"Accept": "application/json", "User-Agent": "leak-sweeper/1.0"}
        for host in hosts:
            base = host.rstrip("/")
            for tag in tags:
                if len(docs) >= max_docs:
                    break
                wait = last_req + spacing - time.time()
                if wait > 0:
                    time.sleep(wait)
                url = "%s/api/v1/timelines/tag/%s" % (base, quote(str(tag), safe=""))
                try:
                    r = self.session.get(url, params={"limit": per_tag}, headers=headers, timeout=20)
                except Exception as e:  # noqa: BLE001
                    last_req = time.time()
                    log.debug("mastodon %s failed: %s", url, str(e)[:100])
                    continue
                last_req = time.time()
                if r.status_code == 429:
                    self.suggested_interval = max(self.suggested_interval, 180)
                    log.info("mastodon rate-limited; backing off")
                    break
                if r.status_code != 200:
                    continue
                try:
                    statuses = r.json() or []
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(statuses, list):
                    continue
                got_any = True
                for st in statuses:
                    key = str(st.get("url") or st.get("uri") or st.get("id") or "")
                    if not key or key in seen:
                        continue
                    seen[key] = now
                    changed = True
                    if len(docs) >= max_docs:
                        continue
                    age = _age_seconds(st.get("created_at"), now)
                    if max_age_days > 0 and age is not None and age > max_age_days * 86400:
                        continue
                    parts = [html_to_text(st.get("content") or "").strip()]
                    reblog = st.get("reblog")
                    if isinstance(reblog, dict):
                        parts.append(html_to_text(reblog.get("content") or "").strip())
                    text = "\n".join(x for x in parts if x)
                    if not text or not looks_relevant(text):
                        continue
                    if len(text) > self.max_text_bytes:
                        text = text[: self.max_text_bytes]
                    docs.append(Doc("mastodon", key, text))
        if changed:
            self.db.kv_set("mastodon_seen", trim_seen(seen, MAX_SEEN))
        if not got_any:
            raise RuntimeError("no Mastodon tag timeline responded")
        if docs:
            log.info("mastodon: %d new post(s) queued", len(docs))
        else:
            log.info("mastodon: polled %d host(s) x %d tag(s), no new matching post(s)", len(hosts), len(tags))
        return docs
