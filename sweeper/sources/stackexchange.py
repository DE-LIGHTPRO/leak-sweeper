import logging
import time
from concurrent.futures import ThreadPoolExecutor

from ..extract import html_to_text
from ..net import make_session
from . import Doc

log = logging.getLogger("sweeper.source.stackexchange")

API = "https://api.stackexchange.com/2.3"
MAX_WORKERS = 8


class StackExchangeSource:
    name = "stackexchange"
    background = True

    def __init__(self, cfg, db, session, max_text_bytes):
        self.cfg = cfg or {}
        self.db = db
        self.session = session
        self.max_text_bytes = max_text_bytes
        self.suggested_interval = 0

    def _fetch(self, job, pagesize, api_key):
        site, kind = job
        params = {"site": site, "sort": "creation", "order": "desc",
                  "pagesize": pagesize, "filter": "withbody"}
        if api_key:
            params["key"] = api_key
        last = None
        for attempt in range(2):
            s = make_session()
            try:
                r = s.get(API + "/" + kind, params=params, timeout=15)
                if r.status_code == 429 or r.status_code >= 500:
                    last = "HTTP %s" % r.status_code
                    time.sleep(1.2 * (attempt + 1))
                    continue
                if r.status_code >= 400:
                    return job, None, "HTTP %s" % r.status_code
                return job, r.json(), None
            except Exception as e:  # noqa: BLE001
                last = str(e)[:150]
                time.sleep(0.6 * (attempt + 1))
            finally:
                try:
                    s.close()
                except Exception:  # noqa: BLE001
                    pass
        return job, None, last or "request failed"

    def _pace(self, quota, polls_needed):
        """Dynamic request pacing so the daily Stack Exchange quota (300 anonymous, 10000
        with key) is spread over the whole UTC day instead of running out in the first hour."""
        try:
            quota = int(quota)
        except Exception:  # noqa: BLE001
            return 0
        secs_left = 86400 - (time.time() % 86400)
        usable = max(0, quota - 12)  # safety margin
        polls = usable // max(1, polls_needed)
        if polls <= 0:
            return secs_left  # no quota left today: try after the reset
        iv = secs_left / float(polls)
        base = float(self.cfg.get("interval", 300) or 300)
        # Never slower than 6 hours; never faster than the configured base interval.
        return max(0, min(max(base, iv), 6 * 3600))

    def poll(self):
        if not self.cfg.get("enabled", True):
            return []
        sites = self.cfg.get("sites") or []
        pagesize = int(self.cfg.get("pagesize", 100))
        last_ids = self.db.kv_get("se_last_ids", {}) or {}
        quota = self.db.kv_get("se_quota_remaining", None)
        docs = []
        changed = False
        jobs = [(site, kind) for site in sites for kind in ("questions", "answers")]
        if not jobs:
            return []
        if quota is not None and int(quota) < len(jobs) + 5:
            log.warning("Stack Exchange quota low (%s); waiting for reset", quota)
            self.suggested_interval = self._pace(quota, len(jobs))
            return docs
        api_key = self.cfg.get("api_key") or ""
        workers = min(MAX_WORKERS, len(jobs))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="se") as ex:
            responses = list(ex.map(lambda job: self._fetch(job, pagesize, api_key), jobs))
        max_backoff = 0
        for (site, kind), j, err in responses:
            if err or not isinstance(j, dict):
                log.warning("stackexchange %s/%s failed: %s", site, kind, str(err)[:150])
                continue
            quota = j.get("quota_remaining", quota)
            try:
                max_backoff = max(max_backoff, int(j.get("backoff") or 0))
            except Exception:  # noqa: BLE001
                pass
            key = site + ":" + kind
            last_id = int(last_ids.get(key, 0) or 0)
            max_id = last_id
            host = "stackoverflow.com" if site == "stackoverflow" else "%s.stackexchange.com" % site
            id_field = "question_id" if kind == "questions" else "answer_id"
            items = sorted(j.get("items") or [], key=lambda it: int(it.get("creation_date", 0)))
            for it in items:
                iid = int(it.get(id_field, 0) or 0)
                if iid <= 0 or iid <= last_id:
                    continue
                max_id = max(max_id, iid)
                body = it.get("body") or ""
                txt = html_to_text(body)
                if len(txt) > self.max_text_bytes:
                    txt = txt[: self.max_text_bytes]
                if txt.strip():
                    if kind == "questions":
                        link = it.get("link") or ("https://%s/q/%s" % (host, iid))
                    else:
                        link = it.get("link") or ("https://%s/a/%s" % (host, iid))
                    docs.append(Doc("stackexchange", link, txt))
            if max_id != last_id:
                last_ids[key] = max_id
                changed = True
        if changed:
            self.db.kv_set("se_last_ids", last_ids)
        self.db.kv_set("se_quota_remaining", quota)
        self.suggested_interval = self._pace(quota, len(jobs))
        if docs:
            log.info("stackexchange: %d new post(s)", len(docs))
        if max_backoff:
            time.sleep(min(max_backoff, 3))
        return docs
