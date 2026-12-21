import logging
import time
from concurrent.futures import ThreadPoolExecutor

from ..net import make_session
from . import Doc

log = logging.getLogger("sweeper.source.github")

API = "https://api.github.com"
MAX_SEEN = 30000
BLOB_WORKERS = 8


class GitHubSource:
    name = "github"
    background = True

    def __init__(self, cfg, db, session, token, max_text_bytes):
        self.cfg = cfg or {}
        self.db = db
        self.session = session
        self.token = token or ""
        self.max_text_bytes = max_text_bytes

    def _headers(self, accept="application/vnd.github+json"):
        h = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            h["Authorization"] = "Bearer " + self.token
        return h

    def poll(self):
        if not self.cfg.get("enabled", True):
            return []
        queries = self.cfg.get("queries") or []
        if not queries:
            return []
        if not self.token:
            log.warning("no GitHub token configured; code search will likely be rate-limited or rejected")
        per_query = int(self.cfg.get("per_query", 20))
        max_files = int(self.cfg.get("max_files_per_cycle", 40))
        min_interval = float(self.cfg.get("min_interval_between_requests", 6.1))
        if self.token:
            # Code search has its own bucket (~10 requests/minute even when authenticated).
            min_interval = min(min_interval, float(self.cfg.get("min_interval_authenticated", 6.1)))
        seen = self.db.kv_get("github_seen", {}) or {}
        last_req = float(self.db.kv_get("github_last_request", 0) or 0)
        docs = []
        changed = False
        candidates = []
        pending = set()
        # 1) Discover fresh blobs (search API is rate-limited to ~10 req/min, so sequential).
        for q in queries:
            if len(candidates) >= max_files:
                break
            r = None
            for attempt in range(2):
                wait = last_req + min_interval - time.time()
                if wait > 0:
                    time.sleep(min(wait, 30))
                try:
                    r = self.session.get(
                        API + "/search/code",
                        params={"q": q, "per_page": per_query, "sort": "indexed", "order": "desc"},
                        headers=self._headers(), timeout=30,
                    )
                    last_req = time.time()
                    self.db.kv_set("github_last_request", last_req)
                except Exception as e:  # noqa: BLE001
                    log.warning("github search request failed: %s", str(e)[:200])
                    r = None
                    break
                if r.status_code not in (403, 429):
                    break
                # Code search has its own 10 req/min bucket; wait for the reset window
                # (capped so shutdown stays responsive) and retry this query once.
                try:
                    reset = float(r.headers.get("x-ratelimit-reset") or 0)
                    retry_after = float(r.headers.get("retry-after") or 0)
                except Exception:  # noqa: BLE001
                    reset, retry_after = 0.0, 0.0
                pause = max(retry_after, reset - time.time(), 2.0) if (reset or retry_after) else 0.0
                if attempt == 0 and 0 < pause <= 90:
                    log.info("github search rate limit hit; waiting %.0fs for reset", pause)
                    time.sleep(pause + 1.5)
                    continue
                break
            if r is None:
                continue
            if r.status_code in (403, 429):
                log.warning("github search rate-limited/forbidden (HTTP %s): %s", r.status_code, r.text[:150])
                break
            if r.status_code >= 400:
                log.warning("github search HTTP %s for %r: %s", r.status_code, q, r.text[:150])
                continue
            try:
                items = r.json().get("items") or []
            except Exception:  # noqa: BLE001
                continue
            for item in items:
                if len(candidates) >= max_files:
                    break
                repo = ((item.get("repository") or {}).get("full_name") or "")
                path = item.get("path") or ""
                sha = item.get("sha") or ""
                key = "%s@%s:%s" % (repo, sha, path)
                if not repo or not sha or key in seen or key in pending:
                    continue
                pending.add(key)
                candidates.append((item, repo, sha, key))
        # 2) Fetch blobs concurrently (different API rate bucket, plenty of headroom).
        fetched = 0
        if candidates:
            def fetch(c):
                item, repo, sha, _key = c
                s = make_session()
                try:
                    return self._fetch_blob(repo, sha, session=s)
                finally:
                    try:
                        s.close()
                    except Exception:  # noqa: BLE001
                        pass
            workers = min(BLOB_WORKERS, len(candidates))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ghblob") as ex:
                results = list(ex.map(fetch, candidates))
            now = int(time.time())
            for (item, repo, sha, key), (text, fatal) in zip(candidates, results):
                fetched += 1
                if text is None and not fatal:
                    # transient failure: retry next cycle
                    continue
                seen[key] = now
                changed = True
                if text and text.strip():
                    path = item.get("path") or ""
                    ref = item.get("html_url") or ("https://github.com/%s/blob/%s/%s" % (repo, sha, path))
                    docs.append(Doc("github", ref, text))
        if changed:
            self._trim_seen(seen)
            self.db.kv_set("github_seen", seen)
        if docs:
            log.info("github: %d new file(s) fetched (%d file(s) inspected)", len(docs), fetched)
        return docs

    def _fetch_blob(self, repo, sha, session=None):
        """Returns (text_or_None, fatal_bool). fatal=True means skip/mark-seen."""
        url = "%s/repos/%s/git/blobs/%s" % (API, repo, sha)
        sess = session or self.session
        try:
            r = sess.get(url, headers=self._headers("application/vnd.github.raw+json"), timeout=30, stream=True)
        except Exception as e:  # noqa: BLE001
            log.debug("blob fetch failed %s@%s: %s", repo, sha[:8], str(e)[:120])
            return None, False
        try:
            if r.status_code in (403, 429):
                log.warning("github blob API rate-limited/forbidden (HTTP %s)", r.status_code)
                return None, False
            if r.status_code in (404, 422, 451):
                return None, True
            if r.status_code >= 400:
                return None, False
            # Skip obvious binary blobs.
            chunks = []
            total = 0
            for chunk in r.iter_content(65536):
                chunks.append(chunk)
                total += len(chunk)
                if total > self.max_text_bytes:
                    break
            raw = b"".join(chunks)[: self.max_text_bytes]
            if b"\x00" in raw[:4096]:
                return None, True
            return raw.decode("utf-8", errors="replace"), True
        finally:
            r.close()

    @staticmethod
    def _trim_seen(seen):
        if len(seen) <= MAX_SEEN:
            return
        keep = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[: int(MAX_SEEN * 0.8)]
        seen.clear()
        seen.update(keep)
