import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

from ..extract import html_to_text
from . import Doc
from .social import INTEREST, looks_relevant, trim_seen, MAX_SEEN

log = logging.getLogger("sweeper.source.twitter")

API_SEARCH = "https://api.x.com/2/tweets/search/recent"
DEFAULT_INSTANCES = ("https://xcopy.uk",)


class TwitterSource:
    """Watches X/Twitter for leaked keys, mnemonics and seed phrases.

    Uses the official X API v2 recent-search endpoint when a bearer token is configured
    (`twitter.bearer_token` or TWITTER_BEARER_TOKEN), otherwise falls back to public
    Nitter-compatible RSS search mirrors (`twitter.instances`).
    """

    name = "twitter"
    background = True

    def __init__(self, cfg, db, session, max_text_bytes):
        self.cfg = cfg or {}
        self.db = db
        self.session = session
        self.max_text_bytes = max_text_bytes
        self.suggested_interval = 0

    def _bearer(self):
        tok = (self.cfg.get("bearer_token") or "").strip()
        if tok:
            return tok
        tok = (os.environ.get("TWITTER_BEARER_TOKEN") or os.environ.get("X_BEARER_TOKEN") or "").strip()
        if tok:
            return tok
        try:
            from ..config import load_config, resolve_path
            # Optional token file, same pattern as the Telegram token.
            p = resolve_path(load_config(), self.cfg.get("token_file") or ".x_token")
            if p.exists():
                return p.read_text().strip()
        except Exception:  # noqa: BLE001
            pass
        return ""

    def _trim(self, seen):
        return trim_seen(seen, MAX_SEEN)

    def _too_old(self, pub_date, now):
        days = float(self.cfg.get("max_age_days", 7) or 7)
        if days <= 0 or not pub_date:
            return False
        try:
            ts = parsedate_to_datetime(pub_date).timestamp()
            return now - ts > days * 86400
        except Exception:  # noqa: BLE001
            return False

    def _poll_api(self, queries, seen, now, max_docs):
        token = self._bearer()
        docs = []
        changed = False
        for q in queries:
            if len(docs) >= max_docs:
                break
            try:
                r = self.session.get(API_SEARCH, params={
                    "query": q + " -is:retweet", "max_results": 25,
                    "tweet.fields": "created_at,text,entities,author_id",
                }, headers={"Authorization": "Bearer " + token}, timeout=20)
            except Exception as e:  # noqa: BLE001
                log.warning("twitter api query failed: %s", str(e)[:140])
                continue
            if r.status_code != 200:
                log.warning("twitter api HTTP %s: %s", r.status_code, r.text[:140])
                if r.status_code == 429:
                    try:
                        reset = int(r.headers.get("x-rate-limit-reset") or 0)
                        if reset:
                            self.suggested_interval = max(60, min(reset - int(time.time()) + 5, 900))
                    except Exception:  # noqa: BLE001
                        pass
                return None  # signal caller to try Nitter fallback
            try:
                data = (r.json() or {}).get("data") or []
            except Exception:  # noqa: BLE001
                continue
            for t in data:
                tid = str(t.get("id") or "")
                if not tid or tid in seen:
                    continue
                seen[tid] = now
                changed = True
                if len(docs) >= max_docs:
                    continue
                text = (t.get("text") or "").strip()
                if not text or not looks_relevant(text):
                    continue
                if len(text) > self.max_text_bytes:
                    text = text[: self.max_text_bytes]
                docs.append(Doc("twitter", "https://x.com/i/web/status/" + tid, text))
        return docs, changed

    def _poll_nitter(self, queries, seen, now, max_docs):
        instances = self.cfg.get("instances") or list(DEFAULT_INSTANCES)
        spacing = float(self.cfg.get("request_spacing_s", 2.5) or 2.5)
        docs = []
        changed = False
        got_any = False
        last_req = 0.0
        for q in queries:
            if len(docs) >= max_docs:
                break
            items = None
            rate_limited = False
            for base in instances:
                url = base.rstrip("/") + "/search/rss"
                wait = last_req + spacing - time.time()
                if wait > 0:
                    time.sleep(wait)
                try:
                    r = self.session.get(url, params={"f": "tweets", "q": q}, timeout=20,
                                         headers={"Accept": "application/rss+xml, application/xml, text/xml, */*"})
                except Exception as e:  # noqa: BLE001
                    last_req = time.time()
                    log.debug("twitter nitter %s failed: %s", base, str(e)[:100])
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
                body = r.text or ""
                if r.status_code != 200 or "<rss" not in body[:300]:
                    continue
                try:
                    root = ET.fromstring(body)
                except Exception:  # noqa: BLE001
                    continue
                channel = root.find("channel")
                if channel is None:
                    continue
                items = channel.findall("item")
                got_any = True
                break
            if rate_limited and items is None:
                # All mirrors throttled this query; back off once and retry the first mirror.
                pause = min(max(self.suggested_interval or 12.0, 8.0), 30.0)
                log.info("twitter mirrors rate-limited; backing off %.0fs", pause)
                time.sleep(pause)
                base = instances[0].rstrip("/")
                try:
                    r = self.session.get(base + "/search/rss", params={"f": "tweets", "q": q}, timeout=20,
                                         headers={"Accept": "application/rss+xml, application/xml, text/xml, */*"})
                    last_req = time.time()
                    if r.status_code == 200 and "<rss" in (r.text or "")[:300]:
                        root = ET.fromstring(r.text)
                        channel = root.find("channel")
                        if channel is not None:
                            items = channel.findall("item")
                            got_any = True
                except Exception as e:  # noqa: BLE001
                    log.debug("twitter nitter retry failed: %s", str(e)[:100])
            if items is None:
                continue
            for it in items:
                link = (it.findtext("link") or "").strip()
                guid = (it.findtext("guid") or "").strip()
                m = re.search(r"https?://[^/]+/([^/]+)/status/(\d+)", link or guid)
                if m:
                    user, tid = m.group(1), m.group(2)
                    key = tid
                    canon = "https://x.com/%s/status/%s" % (user, tid)
                else:
                    key = guid or link
                    canon = link or guid
                if not key or key in seen:
                    continue
                seen[key] = now
                changed = True
                if len(docs) >= max_docs:
                    continue
                pub = (it.findtext("pubDate") or "").strip()
                if self._too_old(pub, now):
                    continue
                title = html_to_text(it.findtext("title") or "").strip()
                desc = html_to_text(it.findtext("description") or "").strip()
                text = "\n".join(x for x in (title, desc) if x)
                if not text.strip() or not looks_relevant(text):
                    continue
                if len(text) > self.max_text_bytes:
                    text = text[: self.max_text_bytes]
                docs.append(Doc("twitter", canon, text))
        if not got_any and queries:
            raise RuntimeError("no Twitter/X RSS mirror responded")
        return docs, changed

    def poll(self):
        if not self.cfg.get("enabled", True):
            return []
        queries = self.cfg.get("queries") or []
        if not queries:
            return []
        max_docs = int(self.cfg.get("max_docs_per_cycle", 30) or 30)
        seen = self.db.kv_get("twitter_seen", {}) or {}
        now = int(time.time())
        docs, changed = [], False
        if self._bearer():
            res = self._poll_api(queries, seen, now, max_docs)
            if res is not None:
                docs, changed = res
            else:
                docs, changed = self._poll_nitter(queries, seen, now, max_docs)
        else:
            docs, changed = self._poll_nitter(queries, seen, now, max_docs)
        if changed:
            seen = self._trim(seen)
            self.db.kv_set("twitter_seen", seen)
        if docs:
            log.info("twitter: %d new post(s) queued (queries=%d)", len(docs), len(queries))
        else:
            log.info("twitter: polled %d queries, no new matching post(s)", len(queries))
        return docs
