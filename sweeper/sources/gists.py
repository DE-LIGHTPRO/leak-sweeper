import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor

from ..net import make_session
from . import Doc
from .social import looks_relevant

log = logging.getLogger("sweeper.source.gists")

API = "https://api.github.com"
MAX_SEEN = 20000
WORKERS = 8
TEXT_EXT = {"", "txt", "md", "markdown", "json", "js", "mjs", "cjs", "ts", "tsx", "jsx", "py", "rb", "go",
            "rs", "sol", "sh", "bash", "zsh", "env", "yml", "yaml", "toml", "ini", "cfg", "conf", "csv",
            "log", "tsv", "sql", "html", "htm", "xml", "php", "java", "kt", "swift", "c", "h", "cpp", "hpp",
            "cs", "lua", "pl", "r", "dart", "vue", "svelte"}
SKIP_EXT = {"png", "jpg", "jpeg", "gif", "webp", "ico", "pdf", "zip", "gz", "tar", "tgz", "7z", "rar", "mp4",
            "mov", "mp3", "wav", "woff", "woff2", "ttf", "otf", "eot", "wasm", "bin", "exe", "dmg", "lock"}
INTEREST = re.compile(
    r"(?i)(private[_\- ]?key|priv[_\- ]?key|mnemonic|seed[_\- ]?phrase|secret[_\- ]?key|secret[_\- ]?phrase|"
    r"wallet|keypair|secret\s+recovery|0x[a-fA-F0-9]{64}|PRIVATE_KEY|MNEMONIC|DEPLOYER|WALLET)")


class GistSource:
    name = "gists"
    background = True

    def __init__(self, cfg, db, session, token, max_text_bytes):
        self.cfg = cfg or {}
        self.db = db
        self.session = session
        self.token = token or ""
        self.max_text_bytes = max_text_bytes
        self.suggested_interval = 0

    def _headers(self):
        h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            h["Authorization"] = "Bearer " + self.token
        return h

    def poll(self):
        if not self.cfg.get("enabled", True):
            return []
        interval = float(self.cfg.get("interval", 180) or 180)
        max_files = int(self.cfg.get("max_files_per_cycle", 30))
        seen = self.db.kv_get("gists_seen", {}) or {}
        headers = self._headers()
        try:
            r = self.session.get(API + "/gists/public", params={"per_page": 100}, headers=headers, timeout=25)
        except Exception as e:  # noqa: BLE001
            log.warning("gists request failed: %s", str(e)[:160])
            return []
        if r.status_code in (403, 429) and self.token and "Authorization" in headers:
            # GitHub Actions' installation token (ghs_...) is rejected by some
            # gist endpoints; retry anonymously before backing off.
            anon = dict(headers)
            anon.pop("Authorization", None)
            try:
                r2 = self.session.get(API + "/gists/public", params={"per_page": 100}, headers=anon, timeout=25)
                if r2.status_code < 400:
                    r = r2
            except Exception:  # noqa: BLE001
                pass
        if r.status_code in (403, 429):
            # Rate limited: back off automatically until the window resets.
            wait = 0
            try:
                import datetime
                reset = int(r.headers.get("X-RateLimit-Reset", "0") or 0)
                if reset:
                    wait = max(30, reset - int(time.time()) + 5)
            except Exception:  # noqa: BLE001
                pass
            self.suggested_interval = min(max(interval * 2, wait), 3600)
            log.warning("gists rate-limited (HTTP %s); backing off %ss", r.status_code, self.suggested_interval)
            return []
        if r.status_code >= 400:
            log.warning("gists HTTP %s: %s", r.status_code, r.text[:140])
            return []
        try:
            items = r.json() or []
        except Exception:  # noqa: BLE001
            return []

        now = int(time.time())
        changed = False
        candidates = []
        for g in items:
            gid = g.get("id") or ""
            if not gid:
                continue
            key = "%s@%s" % (gid, g.get("updated_at") or g.get("created_at") or "")
            if key in seen:
                continue
            seen[key] = now
            changed = True
            if len(candidates) >= max_files:
                continue
            files = g.get("files") or {}
            for fname, meta in files.items():
                if len(candidates) >= max_files:
                    break
                if not isinstance(meta, dict):
                    continue
                ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
                if ext in SKIP_EXT or (ext and ext not in TEXT_EXT):
                    continue
                size = int(meta.get("size") or 0)
                if size < 8 or size > self.max_text_bytes:
                    continue
                raw = meta.get("raw_url")
                if not raw:
                    continue
                # Fair-share: cap files per gist so one multi-file gist cannot eat the whole cycle.
                candidates.append((g, fname, raw, key))

        # At most 2 files per gist.
        per_gist = {}
        limited = []
        for c in candidates:
            gid = c[0].get("id") or ""
            per_gist[gid] = per_gist.get(gid, 0) + 1
            if per_gist[gid] <= 2:
                limited.append(c)
        candidates = limited[:max_files]

        docs = []
        if candidates:
            def fetch(c):
                g, fname, raw, key = c
                s = make_session()
                try:
                    rr = s.get(raw, timeout=20)
                    if rr.status_code >= 400:
                        return c, None
                    text = rr.text[: self.max_text_bytes]
                    return c, text
                except Exception:  # noqa: BLE001
                    return c, None
                finally:
                    try:
                        s.close()
                    except Exception:  # noqa: BLE001
                        pass

            with ThreadPoolExecutor(max_workers=min(WORKERS, len(candidates)), thread_name_prefix="gist") as ex:
                results = list(ex.map(fetch, candidates))
            for c, text in results:
                if not text:
                    continue
                if not (INTEREST.search(text) or looks_relevant(text)):
                    continue
                g, fname, _raw, _key = c
                ref = g.get("html_url") or ("https://gist.github.com/%s" % (g.get("id") or ""))
                docs.append(Doc("gists", ref, text))

        if changed:
            if len(seen) > MAX_SEEN:
                keep = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:MAX_SEEN]
                seen = dict(keep)
            self.db.kv_set("gists_seen", seen)
        if docs:
            log.info("gists: %d new file(s) fetched (%d inspected)", len(docs), len(candidates))
        return docs
