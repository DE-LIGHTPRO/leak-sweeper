import hashlib
import logging
import os
import shutil
import time
from pathlib import Path

from ..config import resolve_path
from . import Doc

log = logging.getLogger("sweeper.source.inbox")

TEXT_SUFFIXES = {"", ".txt", ".md", ".json", ".csv", ".log", ".yaml", ".yml", ".env", ".ini",
                 ".py", ".js", ".ts", ".toml", ".xml", ".html", ".htm", ".rst", ".conf"}


class InboxSource:
    """Watches a local drop folder; any new text file is scanned as a leak document.

    Processed files are moved into `inbox/processed/` (mode 0600) so dropped leaks do not
    linger in the watched drop folder. They still contain plaintext - delete them after use.
    """

    name = "inbox"

    def __init__(self, cfg, db, max_text_bytes):
        self.cfg = cfg or {}
        self.db = db
        self.max_text_bytes = max_text_bytes
        self.root = Path(self.cfg.get("_root", "."))
        self._paths = {}

    def poll(self):
        if not self.cfg.get("enabled", True):
            return []
        inbox_cfg = self.cfg.get("inbox") or {}
        inbox_dir = resolve_path(self.cfg, inbox_cfg.get("dir") or self.cfg.get("inbox_dir") or "inbox")
        if not inbox_dir.exists():
            return []
        seen = self.db.kv_get("inbox_seen", {}) or {}
        docs = []
        changed = False
        for p in sorted(inbox_dir.iterdir()):
            try:
                if not p.is_file() or p.name.startswith("."):
                    continue
                if p.suffix.lower() not in TEXT_SUFFIXES:
                    continue
                if p.stat().st_size == 0 or p.stat().st_size > self.max_text_bytes:
                    continue
                raw = p.read_bytes()
            except OSError as e:
                log.warning("cannot read inbox file %s: %s", p.name, e)
                continue
            digest = hashlib.sha256(raw).hexdigest()
            if digest in seen:
                continue
            seen[digest] = p.name
            changed = True
            text = raw.decode("utf-8", errors="replace")
            ref = "inbox/" + p.name
            self._paths[ref] = p
            docs.append(Doc("inbox", ref, text))
        if changed:
            self.db.kv_set("inbox_seen", seen)
        if docs:
            log.info("inbox: %d new file(s)", len(docs))
        return docs

    def ack(self, doc):
        """Archive a processed inbox file with restrictive permissions."""
        p = self._paths.pop(doc.ref, None)
        if p is None or not p.exists():
            return
        try:
            processed = p.parent / "processed"
            processed.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(processed, 0o700)
            except OSError:
                pass
            target = processed / p.name
            if target.exists():
                target = processed / ("%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), p.name))
            shutil.move(str(p), str(target))
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
        except OSError as e:
            log.warning("cannot archive inbox file %s: %s", p.name, e)
