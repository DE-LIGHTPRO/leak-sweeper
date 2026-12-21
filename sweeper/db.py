import json
import os
import sqlite3
import threading
import time
from pathlib import Path


class _Result:
    """Materialized SQLite result: rows are fetched under the connection lock."""

    __slots__ = ("_rows", "_pos", "lastrowid", "rowcount")

    def __init__(self, rows, lastrowid=None, rowcount=-1):
        self._rows = rows
        self._pos = 0
        self.lastrowid = lastrowid
        self.rowcount = rowcount

    def fetchone(self):
        if self._pos < len(self._rows):
            row = self._rows[self._pos]
            self._pos += 1
            return row
        return None

    def fetchall(self):
        rows = self._rows[self._pos:]
        self._pos = len(self._rows)
        return rows

    def fetchmany(self, size=1):
        rows = self._rows[self._pos:self._pos + size]
        self._pos += len(rows)
        return rows

    def __iter__(self):
        return iter(self.fetchall())


class _SafeConn:
    """Serializes every SQLite call on one connection behind an RLock.

    Python's sqlite3 with check_same_thread=False is NOT safe when the agent loop,
    the engine worker pool, dashboard requests and the Telegram control thread use
    the same connection at once (it can segfault). Rows are materialized while the
    lock is held so no cursor is ever stepped concurrently.
    """

    def __init__(self, raw):
        self._raw = raw
        self._lock = threading.RLock()

    def execute(self, sql, params=()):
        with self._lock:
            cur = self._raw.execute(sql, params)
            rows = cur.fetchall() if cur.description is not None else []
            return _Result(rows, cur.lastrowid, cur.rowcount)

    def executemany(self, sql, seq):
        with self._lock:
            cur = self._raw.executemany(sql, seq)
            return _Result([], cur.lastrowid, cur.rowcount)

    def executescript(self, sql):
        with self._lock:
            return self._raw.executescript(sql)

    def commit(self):
        with self._lock:
            return self._raw.commit()

    def rollback(self):
        with self._lock:
            return self._raw.rollback()

    def backup(self, target, *args, **kwargs):
        if isinstance(target, _SafeConn):
            with self._lock, target._lock:
                return self._raw.backup(target._raw, *args, **kwargs)
        with self._lock:
            return self._raw.backup(target, *args, **kwargs)

    def close(self):
        with self._lock:
            return self._raw.close()

    def __getattr__(self, name):
        return getattr(self._raw, name)


SCHEMA = """
CREATE TABLE IF NOT EXISTS candidates (
    fp TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    source TEXT,
    ref TEXT,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    last_checked INTEGER,
    status TEXT NOT NULL,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    source TEXT,
    ref TEXT,
    fp TEXT,
    kind TEXT,
    status TEXT,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS txs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    fp TEXT,
    chain TEXT,
    asset TEXT,
    symbol TEXT,
    txid TEXT,
    frm TEXT,
    to_addr TEXT,
    amount_raw TEXT,
    status TEXT,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT,
    updated_at INTEGER
);
CREATE TABLE IF NOT EXISTS secrets (
    fp TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    nonce BLOB NOT NULL,
    box BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    kind TEXT,
    dedupe_key TEXT UNIQUE,
    title TEXT,
    message TEXT,
    url TEXT,
    delivered INTEGER DEFAULT 0,
    attempts INTEGER DEFAULT 0,
    channels TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_ts ON runs(ts);
CREATE INDEX IF NOT EXISTS idx_txs_ts ON txs(ts);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
"""


ACTIVE_RECHECK_STATUSES = ("funded", "pending", "dry_run", "error")


class StateDB:
    def __init__(self, path, master_key_path=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        raw = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
        raw.row_factory = sqlite3.Row
        self.conn = _SafeConn(raw)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        # Lightweight migrations for databases created by earlier versions.
        tx_cols = {r[1] for r in self.conn.execute("PRAGMA table_info(txs)")}
        if "decimals" not in tx_cols:
            self.conn.execute("ALTER TABLE txs ADD COLUMN decimals INTEGER DEFAULT 18")
        self.conn.commit()
        self._master_key_path = Path(master_key_path) if master_key_path else self.path.parent / "master.key"
        self._box = None

    def _get_box(self):
        """Lazily load/create the local 32-byte key used to encrypt stored candidate secrets."""
        if self._box is not None:
            return self._box
        from nacl.secret import SecretBox
        self._master_key_path.parent.mkdir(parents=True, exist_ok=True)
        if not self._master_key_path.exists():
            key = os.urandom(32)
            fd = os.open(str(self._master_key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, key)
            finally:
                os.close(fd)
            try:
                os.chmod(self._master_key_path, 0o600)
            except OSError:
                pass
        else:
            key = self._master_key_path.read_bytes()
            if len(key) != 32:
                raise ValueError("master key file %s must be 32 bytes" % self._master_key_path)
        self._box = SecretBox(key)
        return self._box

    def set_secret(self, fp, kind, secret):
        """Store a candidate secret encrypted at rest (never in plaintext)."""
        box = self._get_box()
        nonce = os.urandom(24)
        enc = box.encrypt(secret.encode(), nonce).ciphertext
        self.conn.execute(
            "INSERT INTO secrets(fp, kind, nonce, box) VALUES(?,?,?,?) "
            "ON CONFLICT(fp) DO UPDATE SET kind=excluded.kind, nonce=excluded.nonce, box=excluded.box",
            (fp, kind, sqlite3.Binary(nonce), sqlite3.Binary(enc)),
        )
        self.conn.commit()

    def get_secret(self, fp):
        """Return (kind, secret) or (None, None) if unavailable/undecryptable."""
        row = self.conn.execute("SELECT kind, nonce, box FROM secrets WHERE fp=?", (fp,)).fetchone()
        if not row:
            return None, None
        try:
            box = self._get_box()
            raw = box.decrypt(bytes(row["box"]), bytes(row["nonce"]))
            return row["kind"], raw.decode()
        except Exception:  # noqa: BLE001
            return None, None

    def due_candidates(self, now, active_after, empty_after, limit):
        """Candidates whose recheck interval elapsed. Active (funded/error) candidates first."""
        active = self.conn.execute(
            "SELECT fp FROM candidates WHERE last_checked IS NOT NULL AND status IN (%s) "
            "AND last_checked <= ? ORDER BY last_checked ASC LIMIT ?" % ",".join("?" * len(ACTIVE_RECHECK_STATUSES)),
            tuple(ACTIVE_RECHECK_STATUSES) + (now - active_after, limit),
        ).fetchall()
        out = [r["fp"] for r in active]
        if len(out) < limit:
            other = self.conn.execute(
                "SELECT fp FROM candidates WHERE last_checked IS NOT NULL AND status NOT IN (%s) "
                "AND last_checked <= ? ORDER BY last_checked ASC LIMIT ?" % ",".join("?" * len(ACTIVE_RECHECK_STATUSES)),
                tuple(ACTIVE_RECHECK_STATUSES) + (now - empty_after, limit - len(out)),
            ).fetchall()
            out.extend(r["fp"] for r in other)
        return out

    # ---- candidates ----
    def get_candidate(self, fp):
        row = self.conn.execute("SELECT * FROM candidates WHERE fp=?", (fp,)).fetchone()
        return dict(row) if row else None

    def touch_candidate(self, fp, kind, source, ref):
        now = int(time.time())
        row = self.get_candidate(fp)
        if row:
            self.conn.execute(
                "UPDATE candidates SET last_seen=?, source=?, ref=? WHERE fp=?",
                (now, source, ref, fp),
            )
        else:
            self.conn.execute(
                "INSERT INTO candidates(fp, kind, source, ref, first_seen, last_seen, status, detail) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (fp, kind, source, ref, now, now, "new", ""),
            )
        self.conn.commit()

    def set_candidate_status(self, fp, status, detail="", checked=True):
        now = int(time.time())
        if checked:
            self.conn.execute(
                "UPDATE candidates SET status=?, detail=?, last_checked=? WHERE fp=?",
                (status, (detail or "")[:1000], now, fp),
            )
        else:
            self.conn.execute(
                "UPDATE candidates SET status=?, detail=? WHERE fp=?",
                (status, (detail or "")[:1000], fp),
            )
        self.conn.commit()

    # ---- audit ----
    def add_run(self, source, ref, fp, kind, status, detail=""):
        self.conn.execute(
            "INSERT INTO runs(ts, source, ref, fp, kind, status, detail) VALUES(?,?,?,?,?,?,?)",
            (int(time.time()), source, (ref or "")[:500], fp, kind, status, (detail or "")[:1500]),
        )
        self.conn.commit()

    def add_tx(self, fp, chain, asset, symbol, txid, frm, to_addr, amount_raw, status, detail="", decimals=None):
        self.conn.execute(
            "INSERT INTO txs(ts, fp, chain, asset, symbol, txid, frm, to_addr, amount_raw, status, detail, decimals) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(time.time()), fp, chain, asset, symbol, txid, frm, to_addr, str(amount_raw), status,
             (detail or "")[:1000], decimals),
        )
        self.conn.commit()

    def tx_count(self):
        return self.conn.execute("SELECT COUNT(*) FROM txs").fetchone()[0]

    # ---- notifications / events ----
    def event_get(self, dedupe_key):
        row = self.conn.execute("SELECT * FROM events WHERE dedupe_key=?", (dedupe_key,)).fetchone()
        return dict(row) if row else None

    def event_add(self, kind, dedupe_key, title, message, url=""):
        self.conn.execute(
            "INSERT OR IGNORE INTO events(ts, kind, dedupe_key, title, message, url) VALUES(?,?,?,?,?,?)",
            (int(time.time()), kind, dedupe_key, (title or "")[:300], (message or "")[:2000], (url or "")[:500]),
        )
        self.conn.commit()

    def event_mark(self, dedupe_key, delivered, channels=""):
        self.conn.execute(
            "UPDATE events SET delivered=?, attempts=attempts+1, channels=? WHERE dedupe_key=?",
            (1 if delivered else 0, channels or "", dedupe_key),
        )
        self.conn.commit()

    def recent_events(self, limit=20):
        rows = self.conn.execute(
            "SELECT ts, kind, title, message, url, delivered, channels FROM events ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- reporting ----
    def swept_summary(self):
        rows = self.conn.execute(
            "SELECT chain, symbol, COALESCE(decimals, 18) AS decimals, COUNT(*) AS n, "
            "SUM(CAST(amount_raw AS REAL)) AS total_raw FROM txs WHERE status='swept' "
            "GROUP BY chain, symbol, decimals ORDER BY n DESC"
        ).fetchall()
        out = []
        for r in rows:
            out.append({"chain": r["chain"], "symbol": r["symbol"], "decimals": int(r["decimals"]),
                        "count": int(r["n"]), "total_raw": str(int(round(r["total_raw"] or 0)))})
        return out

    def recent_sweeps(self, limit=20):
        rows = self.conn.execute(
            "SELECT ts, chain, symbol, txid, frm, to_addr, amount_raw, COALESCE(decimals, 18) AS decimals, detail "
            "FROM txs WHERE status='swept' ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def interesting_candidates(self, limit=20):
        rows = self.conn.execute(
            "SELECT fp, kind, source, ref, status, detail, first_seen, last_checked FROM candidates "
            "WHERE status IN ('funded', 'pending', 'dry_run', 'error', 'new') ORDER BY last_checked DESC LIMIT ?",
            (limit,),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["fp"] = (d.get("fp") or "")[:12]
            out.append(d)
        return out

    def backup(self, backup_dir, keep=7):
        """Consistent online copy of the state DB (encrypted secrets included). Returns path or None."""
        backup_dir = Path(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(backup_dir, 0o700)
        except OSError:
            pass
        dest = backup_dir / ("state-%s-%06d.db" % (time.strftime("%Y%m%d-%H%M%S"), int(time.time() * 1e6) % 1000000))
        tmp = dest.with_suffix(".tmp")
        try:
            tgt = sqlite3.connect(str(tmp))
            try:
                self.conn.backup(tgt)
            finally:
                tgt.close()
            os.chmod(tmp, 0o600)
            os.replace(tmp, dest)
            backups = sorted(backup_dir.glob("state-*.db"))
            for old in backups[:-int(keep)] if keep > 0 else backups:
                try:
                    old.unlink()
                except OSError:
                    pass
            return str(dest)
        except Exception:  # noqa: BLE001
            try:
                tmp.unlink()
            except OSError:
                pass
            return None

    # ---- kv ----
    def kv_get(self, k, default=None):
        row = self.conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["v"])
        except Exception:  # noqa: BLE001
            return row["v"]

    def kv_set(self, k, v):
        self.conn.execute(
            "INSERT INTO kv(k, v, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated_at=excluded.updated_at",
            (k, json.dumps(v), int(time.time())),
        )
        self.conn.commit()

    def stats(self):
        c = self.conn.execute("SELECT status, COUNT(*) n FROM candidates GROUP BY status").fetchall()
        return {
            "candidates_by_status": {r["status"]: r["n"] for r in c},
            "candidates_total": sum(r["n"] for r in c),
            "txs": self.tx_count(),
        }

    def recent_runs(self, limit=40):
        rows = self.conn.execute(
            "SELECT ts, source, ref, kind, status, detail FROM runs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def recent_txs(self, limit=40):
        rows = self.conn.execute(
            "SELECT ts, chain, asset, symbol, txid, frm, to_addr, amount_raw, status, detail, "
            "COALESCE(decimals, 18) AS decimals FROM txs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def close(self):
        try:
            self.conn.close()
        except Exception:  # noqa: BLE001
            pass
