#!/usr/bin/env python3
"""Run leak-sweeper inside an ephemeral GitHub Actions job and checkpoint state.

State is kept in a private git repository (force-pushed single-commit snapshots) so
the next scheduled cloud job resumes seamlessly even when every personal device is
offline. Secrets are injected from GitHub Actions secrets and never printed.
"""

import argparse
import gzip
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone


def log(msg):
    print("[orchestrator] " + msg, flush=True)


def snapshot_db(src_path, dst_path):
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    src = sqlite3.connect(src_path)
    try:
        tmp = dst_path + ".tmp"
        dst = sqlite3.connect(tmp)
        try:
            with dst:
                src.backup(dst)
        finally:
            dst.close()
        os.replace(tmp, dst_path)
    finally:
        src.close()


def tail_text(path, max_bytes=200_000):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
        return data.decode("utf-8", "replace")
    except OSError:
        return ""


def checkpoint(app_dir, state_dir):
    """Snapshot the live SQLite DB + bounded agent log into the private state repo."""
    db_path = os.path.join(app_dir, "data", "state.db")
    if not os.path.exists(db_path):
        log("no state DB yet; skipping checkpoint")
        return
    fd, snap = tempfile.mkstemp(prefix="state-", suffix=".db")
    os.close(fd)
    try:
        snapshot_db(db_path, snap)
        gz_path = os.path.join(state_dir, "state.db.gz")
        with open(snap, "rb") as fin, gzip.open(gz_path + ".tmp", "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout)
        os.replace(gz_path + ".tmp", gz_path)
    finally:
        try:
            os.unlink(snap)
        except OSError:
            pass

    tail = tail_text(os.path.join(app_dir, "logs", "agent.log"))
    with open(os.path.join(state_dir, "agent.log"), "w", encoding="utf-8") as f:
        f.write(tail)
    proc_out = tail_text(os.path.join(app_dir, "logs", "process.out"))
    with open(os.path.join(state_dir, "process.out"), "w", encoding="utf-8") as f:
        f.write(proc_out)

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    git = ["git", "-C", state_dir, "-c", "user.name=leak-watch-runner",
           "-c", "user.email=actions@users.noreply.github.com"]
    branch = "state-%d-%d" % (os.getpid(), int(time.time()))
    subprocess.run(git + ["checkout", "--quiet", "--orphan", branch], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(git + ["rm", "-rf", "--quiet", "--cached", "."], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(git + ["add", "-f", "state.db.gz", "agent.log", "process.out"], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(git + ["commit", "--quiet", "--allow-empty", "-m", "state checkpoint " + stamp],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(git + ["branch", "-M", "state"], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    r = subprocess.run(git + ["push", "--quiet", "--force", "origin", "state"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if r.returncode != 0:
        raise RuntimeError("state push failed: " + r.stderr.decode("utf-8", "replace")[-200:])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--state-dir", required=True)
    ap.add_argument("--duration-minutes", type=float, default=325.0)
    ap.add_argument("--checkpoint-seconds", type=float, default=120.0)
    args = ap.parse_args()

    app_dir = os.getcwd()
    os.makedirs(os.path.join(app_dir, "logs"), exist_ok=True)
    os.makedirs(os.path.join(app_dir, "inbox"), exist_ok=True)
    if not os.path.exists(os.path.join(app_dir, "config.json")):
        log("config.json missing")
        return 2
    if not os.path.exists(os.path.join(app_dir, "data", "master.key")):
        log("data/master.key missing")
        return 2

    stop_requested = {"flag": False}

    def _on_sig(signum, _frame):
        stop_requested["flag"] = True

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)

    out = open(os.path.join(app_dir, "logs", "process.out"), "ab", buffering=0)
    # Dependencies come from the pinned deploy/requirements.txt installed fresh for this
    # ephemeral job; don't let sweeper's local daily pip self-update drift from those pins.
    agent_env = dict(os.environ)
    agent_env["LEAK_SWEEPER_DISABLE_SELF_UPDATE"] = "1"
    proc = subprocess.Popen([sys.executable, "-m", "sweeper", "run"], cwd=app_dir,
                            stdout=out, stderr=subprocess.STDOUT, env=agent_env)
    log("agent started pid=%d; budget=%.1f min; checkpoint every %.0fs" % (
        proc.pid, args.duration_minutes, args.checkpoint_seconds))

    started = time.time()
    deadline = started + args.duration_minutes * 60.0
    next_cp = started + args.checkpoint_seconds
    exit_code = 0
    try:
        while proc.poll() is None:
            now = time.time()
            if stop_requested["flag"] or now >= deadline:
                log("stopping agent gracefully")
                proc.terminate()
                try:
                    proc.wait(timeout=45)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=15)
                break
            if now >= next_cp:
                try:
                    checkpoint(app_dir, args.state_dir)
                    log("state checkpointed (%s)" % datetime.now(timezone.utc).strftime("%H:%M:%SZ"))
                except Exception as e:  # noqa: BLE001
                    log("checkpoint failed: %s: %s" % (type(e).__name__, str(e)[:200]))
                next_cp = time.time() + args.checkpoint_seconds
            time.sleep(2.0)
        if proc.returncode not in (0, None):
            exit_code = 1
            log("agent exited rc=%s" % proc.returncode)
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=10)
            except Exception:  # noqa: BLE001
                pass
        try:
            checkpoint(app_dir, args.state_dir)
            log("final state checkpointed")
        except Exception as e:  # noqa: BLE001
            log("final checkpoint failed: %s: %s" % (type(e).__name__, str(e)[:200]))
            exit_code = exit_code or 3
        out.close()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
