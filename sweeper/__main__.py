import argparse
import json
import sys
import time
from pathlib import Path

from .agent import Agent, setup_logging
from .config import DEFAULTS, load_config, resolve_github_token, resolve_path
from .db import StateDB
from .engine import Engine, fp_of
from .extract import extract


def _load(args):
    cfg = load_config(args.config)
    setup_logging(cfg)
    return cfg


def _open_db(cfg):
    return StateDB(resolve_path(cfg, cfg.get("database", "data/state.db")),
                   resolve_path(cfg, cfg.get("master_key_file", "data/master.key")))


def cmd_run(args):
    cfg = _load(args)
    agent = Agent(cfg)
    agent.run_forever()
    return 0


def cmd_once(args):
    cfg = _load(args)
    agent = Agent(cfg)
    stats = agent.run_once(only_source=args.source)
    print(json.dumps(stats, indent=2))
    return 0


def cmd_scan(args):
    cfg = _load(args)
    agent = Agent(cfg)
    docs = []
    for p in args.paths:
        if p == "-":
            text = sys.stdin.read()
            docs.append(("stdin", text))
        else:
            path = Path(p)
            raw = path.read_bytes()
            if len(raw) > int(cfg.get("max_text_bytes", 2 * 1024 * 1024)):
                raw = raw[: int(cfg.get("max_text_bytes", 2 * 1024 * 1024))]
            docs.append((str(path), raw.decode("utf-8", errors="replace")))
    for ref, text in docs:
        secrets = extract(text, max_candidates=int(cfg.get("max_candidates_per_doc", 60)))
        print("%s: %d candidate secret(s)" % (ref, len(secrets)))
        for sec in secrets:
            fp = fp_of(sec.kind, sec.secret)
            agent.engine.handle_secret(sec.kind, sec.secret, "scan", ref)
            row = agent.db.get_candidate(fp) or {}
            print("  %s kind=%s status=%s" % (fp[:12], sec.kind, row.get("status")))
            if row.get("detail"):
                print("    " + row["detail"][:600])
    return 0


def cmd_status(args):
    cfg = _load(args)
    from .status import build_status
    db = _open_db(cfg)
    out = build_status(cfg, db)
    out["recent_runs"] = db.recent_runs(limit=args.limit)
    out["recent_txs"] = db.recent_txs(limit=args.limit)
    print(json.dumps(out, indent=2))
    return 0


def _update_config_file(cfg, mutate):
    """Apply `mutate(raw_dict)` to the on-disk config.json (mode 0600, atomic replace)."""
    import os
    path = Path(cfg["_path"])
    raw = json.loads(path.read_text()) if path.exists() else {}
    mutate(raw)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(raw, f, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _set_telegram(cfg, token=None, chat_id=None, enable=True):
    def mutate(raw):
        tg = raw.setdefault("notify", {}).setdefault("telegram", {})
        if token is not None:
            tg["bot_token"] = token
            tg["token_file"] = tg.get("token_file") or ".telegram_token"
        if chat_id is not None:
            tg["chat_id"] = str(chat_id)
        if enable:
            tg["enabled"] = True
    _update_config_file(cfg, mutate)


def cmd_notify(args):
    cfg = _load(args)
    from .notify import Notifier, resolve_telegram, telegram_seen_chats
    tg_cfg = dict((cfg.get("notify") or {}).get("telegram") or {})
    tg_cfg.setdefault("_root", cfg.get("_root", "."))
    if args.action == "token":
        token = args.value or sys.stdin.read().strip()
        if not token or ":" not in token:
            print("usage: python3 -m sweeper notify token [<bot_token from @BotFather>]  (or pipe it on stdin)")
            return 2
        _set_telegram(cfg, token=token)
        print("telegram bot token saved to config.json (mode 0600, hidden)")
        return 0
    if args.action == "pair":
        token, current = resolve_telegram(tg_cfg)
        if not token:
            print("no telegram bot token configured yet; run: python3 -m sweeper notify token <token>")
            return 2
        if args.chat:
            _set_telegram(cfg, chat_id=args.chat)
            print("telegram chat_id %s saved and telegram notifications enabled; run 'notify test'" % args.chat)
            return 0
        try:
            chats = telegram_seen_chats(token)
        except Exception as e:  # noqa: BLE001
            print("telegram getUpdates failed: %s" % str(e)[:200])
            return 1
        if not chats:
            print("no chats seen yet. Open your bot in Telegram, press Start / send any message, then run 'notify pair' again.")
            return 1
        for c in chats.values():
            print("chat_id=%s type=%s name=%s username=%s last=%r" % (
                c["chat_id"], c["type"], c["name"], ("@" + c["username"]) if c["username"] else "", c.get("last_text", "")))
        if current and str(current) in chats:
            print("current chat_id %s is present" % current)
            return 0
        if len(chats) == 1:
            cid = next(iter(chats))
            _set_telegram(cfg, chat_id=cid)
            print("saved only seen chat_id %s and enabled telegram notifications" % cid)
            return 0
        print("multiple chats seen; pick one: python3 -m sweeper notify pair --chat <chat_id>")
        return 0
    db = _open_db(cfg)
    n = Notifier(cfg, db)
    print("channels:", ", ".join(n.channel_names()) or "none")
    if args.action == "test":
        results = n.test()
        print(json.dumps(results, indent=2))
        return 0 if results and all(results.values()) else 1
    print(json.dumps(n.summary(), indent=2))
    return 0


def cmd_update(args):
    cfg = _load(args)
    from .updater import run_update
    res = run_update(cfg, check_only=bool(args.check))
    print(json.dumps(res, indent=2))
    return 0


def cmd_cloudview(args):
    from .cloudview import run_viewer
    return run_viewer(args.config, port=args.port)


def cmd_pause(args):
    cfg = _load(args)
    db = _open_db(cfg)
    db.kv_set("paused", args.cmd == "pause")
    print("paused" if db.kv_get("paused") else "resumed")
    return 0


def cmd_doctor(args):
    cfg = _load(args)
    from .net import make_session, rpc_call
    from .status import build_status, dashboard_url
    s = make_session()
    print("dry_run:", cfg.get("dry_run"))
    print("destinations:", json.dumps(cfg["destinations"]))
    print("github token:", "present" if resolve_github_token(cfg) else "MISSING")
    db = _open_db(cfg)
    st = build_status(cfg, db)
    print("agent:", "alive pid=%s cycles=%s" % (st["agent"]["pid"], st["agent"]["cycles"]) if st["agent"]["alive"]
          else "NOT RUNNING / stale heartbeat")
    print("notify channels:", ",".join(st["notifications"]["channels"]) or "none (alerts will not be delivered)")
    print("dashboard:", dashboard_url(cfg) or "disabled")
    db.close()
    from .config import make_evm_chain_config
    for name, spec in make_evm_chain_config(cfg).items():
        try:
            cid = rpc_call(s, spec["rpc"][0], "eth_chainId", [], timeout=cfg["http_timeout"], retries=0)
            ok = int(cid, 16) == int(spec["chain_id"])
            print("evm %-10s chain_id=%s %s" % (name, int(cid, 16), "OK" if ok else "MISMATCH"))
        except Exception as e:  # noqa: BLE001
            print("evm %-10s ERROR %s" % (name, str(e)[:120]))
    tron_cfg = cfg.get("tron") or {}
    try:
        import requests
        from .chains import tron as tron_chain
        acct = tron_chain._account_info(requests.Session(), tron_cfg, cfg["destinations"]["tron"], timeout=20)
        print("tron account API OK, dest balance sun:", int((acct or {}).get("balance", 0) or 0))
    except Exception as e:  # noqa: BLE001
        print("tron account API ERROR", str(e)[:120])
    try:
        from .chains import solana as sol
        r = sol._rpc((cfg.get("solana") or {}).get("rpc"), "getBalance", [cfg["destinations"]["solana"]])
        print("solana getBalance OK:", r)
    except Exception as e:  # noqa: BLE001
        print("solana ERROR", str(e)[:120])
    try:
        from .chains import btc as btc
        b = btc.get_balance(s, dict(cfg.get("btc") or {}, _timeout=20), cfg["destinations"]["btc"])
        print("btc mempool.space OK, dest balance sats:", b)
    except Exception as e:  # noqa: BLE001
        print("btc ERROR", str(e)[:120])
    return 0


def cmd_selftest(args):
    from . import selftest
    return 0 if selftest.run() else 1


def build_parser():
    p = argparse.ArgumentParser(prog="sweeper", description="24/7 leaked-key watcher and sweeper")
    p.add_argument("--config", default=None, help="path to config.json (default: ./config.json)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("run", help="run the 24/7 supervisor loop (foreground)")
    sp.set_defaults(func=cmd_run)
    sp = sub.add_parser("once", help="poll due sources once and recheck due candidates")
    sp.add_argument("--source", default=None, choices=["github", "stackexchange", "inbox"], help="poll only this source")
    sp.set_defaults(func=cmd_once)
    sp = sub.add_parser("scan", help="scan local file(s) or '-' (stdin) as leak documents")
    sp.add_argument("paths", nargs="+")
    sp.set_defaults(func=cmd_scan)
    sp = sub.add_parser("status", help="show candidate stats and recent audit records")
    sp.add_argument("--limit", type=int, default=20)
    sp.set_defaults(func=cmd_status)
    sp = sub.add_parser("doctor", help="read-only connectivity/config checks")
    sp.set_defaults(func=cmd_doctor)
    sp = sub.add_parser("notify", help="notification channels: show, test, or configure telegram")
    sp.add_argument("action", nargs="?", default="show", choices=["show", "test", "token", "pair"])
    sp.add_argument("value", nargs="?", default=None, help="token for 'notify token'")
    sp.add_argument("--chat", default=None, help="chat id for 'notify pair'")
    sp.set_defaults(func=cmd_notify)
    sp = sub.add_parser("update", help="check for / install dependency updates and verify with selftest")
    sp.add_argument("--check", action="store_true", help="only report available versions")
    sp.set_defaults(func=cmd_update)
    sp = sub.add_parser("cloudview", help="local read-only dashboard mirror of the cloud runner state (no agent/Telegram/sweeps)")
    sp.add_argument("--port", type=int, default=None, help="override dashboard port (default from config.json)")
    sp.set_defaults(func=cmd_cloudview)
    sp = sub.add_parser("pause", help="pause polling/sweeps of the running agent (keeps process alive)")
    sp.set_defaults(func=cmd_pause)
    sp = sub.add_parser("resume", help="resume a paused agent")
    sp.set_defaults(func=cmd_pause)
    sp = sub.add_parser("selftest", help="offline self-tests (no network, no funds moved)")
    sp.set_defaults(func=cmd_selftest)
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
