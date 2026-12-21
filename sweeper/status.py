"""Aggregated, secret-free status for the CLI and the local dashboard."""

import os
import time

from .config import make_evm_chain_config
from .engine import _fmt_raw
from .notify import explorer_url


def notify_summary(cfg):
    n = cfg.get("notify") or {}
    ev = n.get("events") or {}
    channels = []
    if (n.get("macos") or {}).get("enabled", True):
        channels.append("macos")
    if (n.get("ntfy") or {}).get("enabled", False) and (n.get("ntfy") or {}).get("topic"):
        channels.append("ntfy")
    tg = dict(n.get("telegram") or {})
    tg.setdefault("_root", cfg.get("_root", "."))
    from .notify import resolve_telegram
    tg_token, tg_chat = resolve_telegram(tg)
    if tg.get("enabled", False) and tg_token and tg_chat:
        channels.append("telegram")
    if (n.get("webhook") or {}).get("enabled", False) and (n.get("webhook") or {}).get("url"):
        channels.append("webhook")
    return {"enabled": bool(n.get("enabled", True)), "channels": channels, "events": ev}


def dashboard_url(cfg):
    d = cfg.get("dashboard") or {}
    if not d.get("enabled", True):
        return ""
    host = d.get("host", "127.0.0.1")
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return "http://%s:%s/" % (host, d.get("port", 8787))


def build_status(cfg, db, agent_state=None):
    now = int(time.time())
    hb = agent_state if agent_state is not None else (db.kv_get("agent_status", {}) or {})
    hb_ts = int(hb.get("ts") or 0)
    # Cloud runners checkpoint state every 120 s; allow sync + push latency before declaring stale.
    alive = bool(hb_ts and (now - hb_ts) <= 300)
    dest_snap = db.kv_get("dest_balances", {}) or {}
    dest = []
    for v in dest_snap.values():
        dest.append({
            "chain": v.get("chain"), "symbol": v.get("symbol"), "asset": v.get("asset"),
            "decimals": v.get("decimals"), "amount_raw": v.get("amount_raw"),
            "amount": _fmt_raw(v.get("amount_raw", "0"), v.get("decimals", 0)),
        })
    dest.sort(key=lambda x: (x["chain"] or "", x["symbol"] or ""))

    sweeps = []
    for r in db.recent_sweeps(limit=15):
        sweeps.append({
            "ts": r["ts"], "chain": r["chain"], "symbol": r["symbol"],
            "amount": _fmt_raw(r["amount_raw"], r["decimals"]),
            "from": r["frm"], "to": r["to_addr"], "txid": r["txid"],
            "url": explorer_url(cfg, r["chain"], r["txid"]), "detail": r["detail"],
        })
    totals = []
    for t in db.swept_summary():
        totals.append({"chain": t["chain"], "symbol": t["symbol"], "count": t["count"],
                       "amount": _fmt_raw(t["total_raw"], t["decimals"])})

    events = []
    for e in db.recent_events(limit=15):
        events.append({"ts": e["ts"], "kind": e["kind"], "title": e["title"], "message": e["message"],
                       "url": e["url"], "delivered": bool(e["delivered"]), "channels": e["channels"]})

    candidates = []
    for c in db.interesting_candidates(limit=15):
        candidates.append({"fp": c["fp"], "kind": c["kind"], "status": c["status"], "source": c["source"],
                           "ref": c["ref"], "detail": c["detail"], "first_seen": c["first_seen"],
                           "last_checked": c["last_checked"]})

    src_cfg = {
        "github": bool((cfg.get("github") or {}).get("enabled", True)),
        "stackexchange": bool((cfg.get("stackexchange") or {}).get("enabled", True)),
        "gists": bool((cfg.get("gists") or {}).get("enabled", True)),
        "hackernews": bool((cfg.get("hackernews") or {}).get("enabled", True)),
        "fourchan": bool((cfg.get("fourchan") or {}).get("enabled", True)),
        "twitter": bool((cfg.get("twitter") or {}).get("enabled", True)),
        "farcaster": bool((cfg.get("farcaster") or {}).get("enabled", True)),
        "lens": bool((cfg.get("lens") or {}).get("enabled", True)),
        "bluesky": bool((cfg.get("bluesky") or {}).get("enabled", True)),
        "mastodon": bool((cfg.get("mastodon") or {}).get("enabled", True)),
        "inbox": bool((cfg.get("inbox") or {}).get("enabled", True)),
    }
    dest_cfg = cfg.get("destinations") or {}
    dest_addrs = {k: dest_cfg.get(k) for k in ("evm", "btc", "tron", "solana") if dest_cfg.get(k)}

    # Last 24h hourly activity series for the dashboard charts.
    start_hour = now - (now % 3600) - 23 * 3600
    hours = [start_hour + i * 3600 for i in range(24)]

    def hourly(table, col="ts", where=""):
        buckets = {h: 0 for h in hours}
        try:
            q = ("SELECT ((%s / 3600) * 3600) AS h, COUNT(*) FROM %s WHERE %s >= ? %s GROUP BY h"
                 % (col, table, col, where))
            for h, n in db.conn.execute(q, (start_hour,)).fetchall():
                if int(h) in buckets:
                    buckets[int(h)] = int(n)
        except Exception:  # noqa: BLE001
            pass
        return [buckets[h] for h in hours]

    activity = {
        "start": start_hour,
        "hours": hours,
        "candidates": hourly("candidates", "first_seen"),
        "sweeps": hourly("txs"),
        "alerts": hourly("events"),
    }
    return {
        "now": now,
        "version": "1.1",
        "dry_run": bool(cfg.get("dry_run", True)),
        "paused": bool(db.kv_get("paused")),
        "agent": {
            "alive": alive,
            "heartbeat_ts": hb_ts,
            "heartbeat_age_s": (now - hb_ts) if hb_ts else None,
            "pid": hb.get("pid"),
            "started_at": hb.get("started_at"),
            "cycles": hb.get("cycles"),
            "last_cycle_ts": hb.get("last_cycle_ts"),
            "last_cycle_stats": hb.get("last_cycle_stats"),
            "sources": hb.get("sources") or {},
        },
        "stats": db.stats(),
        "secret_store": db.conn.execute("SELECT COUNT(*) FROM secrets").fetchone()[0],
        "swept_totals": totals,
        "recent_sweeps": sweeps,
        "destination": {"balances": dest, "checked_at": db.kv_get("dest_balances_ts"),
                        "addresses": dest_addrs},
        "activity": activity,
        "candidates_interesting": candidates,
        "recent_events": events,
        "notifications": notify_summary(cfg),
        "sources_configured": src_cfg,
        "evm_chains": list(make_evm_chain_config(cfg).keys()),
        "dashboard": dashboard_url(cfg),
        "destination_monitor": cfg.get("destination_monitor") or {"enabled": True, "interval": 120},
        "self_update": cfg.get("self_update") or {"enabled": True, "interval_hours": 24},
        "last_backup_ts": db.kv_get("last_backup_ts"),
        "recheck": {
            "active_after_s": cfg.get("recheck_active_after", 600),
            "empty_after_s": cfg.get("recheck_empty_after", 7 * 24 * 3600),
        },
    }
