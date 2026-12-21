import logging
import re
import time

from ..extract import html_to_text
from . import Doc
from .social import looks_relevant

log = logging.getLogger("sweeper.source.fourchan")

INTEREST = re.compile(
    r"(?i)(private\s*key|privkey|seed\s*phrase|seed\s*words|mnemonic|secret\s*(recovery\s*)?phrase|"
    r"leaked\s+(key|wallet|seed|mnemonic)|wallet\s+(leak|seed|recovery|mnemonic)|0x[a-fA-F0-9]{64}|"
    r"trust\s*wallet|metamask|phantom\s+wallet|\b12\s+words\b|\b24\s*words\b)")
MAX_TRACKED = 600


class FourchanSource:
    """Watches 4chan boards (/biz/, /g/) for threads discussing or posting leaked keys."""

    name = "fourchan"
    background = True

    def __init__(self, cfg, db, session, max_text_bytes):
        self.cfg = cfg or {}
        self.db = db
        self.session = session
        self.max_text_bytes = max_text_bytes
        self.suggested_interval = 0

    def _json(self, url):
        r = self.session.get(url, timeout=20, headers={"User-Agent": "leak-sweeper/1.0"})
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            raise RuntimeError("HTTP %s" % r.status_code)
        return r.json()

    def poll(self):
        if not self.cfg.get("enabled", True):
            return []
        boards = self.cfg.get("boards") or ["biz", "g"]
        max_threads = int(self.cfg.get("max_threads_per_cycle", 12))
        threads = self.db.kv_get("fourchan_threads", {}) or {}
        now = int(time.time())
        candidates = []
        for board in boards:
            try:
                pages = self._json("https://a.4cdn.org/%s/catalog.json" % board) or []
            except Exception as e:  # noqa: BLE001
                log.warning("fourchan catalog %s failed: %s", board, str(e)[:140])
                continue
            for page in pages:
                for t in page.get("threads") or []:
                    no = int(t.get("no") or 0)
                    if not no:
                        continue
                    blob = " ".join([str(t.get("sub") or ""), str(t.get("com") or "")] +
                                    [str(r.get("com") or "") for r in (t.get("last_replies") or [])])
                    if not (INTEREST.search(blob) or looks_relevant(blob)):
                        continue
                    key = "%s:%d" % (board, no)
                    candidates.append((board, no, key, int(t.get("last_modified") or t.get("time") or 0)))
        # Newest threads first; prioritise ones we have never inspected.
        candidates.sort(key=lambda c: (c[2] in threads, -c[3]))
        docs = []
        fetched = 0
        changed = False
        for board, no, key, _lm in candidates:
            if fetched >= max_threads:
                break
            prev = int((threads.get(key) or {}).get("last") or 0)
            # A thread with no new posts since last check can be skipped only if recently checked;
            # catalog threads stay alive with replies, so check last post number via thread fetch.
            try:
                data = self._json("https://a.4cdn.org/%s/thread/%d.json" % (board, no)) or {}
            except Exception as e:  # noqa: BLE001
                log.debug("fourchan thread %s failed: %s", key, str(e)[:100])
                continue
            fetched += 1
            posts = data.get("posts") or []
            if not posts:
                threads[key] = {"last": 10 ** 12, "seen": now}
                changed = True
                continue
            new_posts = [p for p in posts if int(p.get("no") or 0) > prev]
            max_no = max(int(p.get("no") or 0) for p in posts)
            old = threads.get(key) or {}
            if new_posts and old.get("last"):
                parts = []
                for p in new_posts:
                    txt = html_to_text(" ".join([str(p.get("sub") or ""), str(p.get("com") or "")])).strip()
                    if txt:
                        parts.append(txt)
                text = "\n\n".join(parts)[: self.max_text_bytes]
                if text.strip() and (INTEREST.search(text) or looks_relevant(text)):
                    docs.append(Doc("fourchan", "https://boards.4chan.org/%s/thread/%d" % (board, no), text))
            elif new_posts and not old.get("last"):
                # First time seeing this thread: scan the newest posts (and OP) only, so a
                # long-running mega-thread doesn't flood the extractor with old chatter.
                recent = [p for p in new_posts if int(p.get("no") or 0) > max_no - 30 or p is posts[0]]
                parts = []
                for p in recent:
                    txt = html_to_text(" ".join([str(p.get("sub") or ""), str(p.get("com") or "")])).strip()
                    if txt:
                        parts.append(txt)
                text = "\n\n".join(parts)[: self.max_text_bytes]
                if text.strip() and (INTEREST.search(text) or looks_relevant(text)):
                    docs.append(Doc("fourchan", "https://boards.4chan.org/%s/thread/%d" % (board, no), text))
            if max_no > prev:
                threads[key] = {"last": max_no, "seen": now}
                changed = True
        if changed:
            if len(threads) > MAX_TRACKED:
                keep = sorted(threads.items(), key=lambda kv: kv[1].get("seen", 0), reverse=True)[:MAX_TRACKED]
                threads = dict(keep)
            self.db.kv_set("fourchan_threads", threads)
        if docs:
            log.info("fourchan: %d thread update(s) queued (%d threads checked)", len(docs), fetched)
        return docs
