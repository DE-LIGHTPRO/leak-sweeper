"""Self-maintenance: make sure every dependency is installed and keep it up to date.

- Missing required packages are installed automatically (pip --user).
- Once a day (default) the latest versions are looked up on PyPI; newer versions are
  upgraded in one pip call and the offline self-test is run against the new versions.
- Every action is appended to logs/updater.log; results are reported through the
  notification channels and `python3 -m sweeper update`.
"""

import importlib.metadata as md
import json
import logging
import os
import re
import subprocess
import sys
import time

import requests

from .config import resolve_path

log = logging.getLogger("sweeper.updater")

# (pip distribution name, import name)
REQUIRED = [
    ("bip_utils", "bip_utils"),
    ("mnemonic", "mnemonic"),
    ("coincurve", "coincurve"),
    ("eth-account", "eth_account"),
    ("eth-utils", "eth_utils"),
    ("rlp", "rlp"),
    ("embit", "embit"),
    ("tronpy", "tronpy"),
    ("solders", "solders"),
    ("solana", "solana"),
    ("PyNaCl", "nacl"),
    ("base58", "base58"),
    ("requests", "requests"),
    ("pypdf", "pypdf"),
]
PYPI = "https://pypi.org/pypi/%s/json"
PIP_FLAGS = ["--disable-pip-version-check", "--no-input", "--quiet"]
if sys.prefix == getattr(sys, "base_prefix", sys.prefix):
    PIP_FLAGS = ["--user"] + PIP_FLAGS  # only valid outside a virtualenv
PY_VERSION = "%d.%d" % sys.version_info[:2]


def _spec_ok(requires_python, pyver=PY_VERSION):
    if not requires_python:
        return True
    try:
        from packaging.specifiers import SpecifierSet
        return SpecifierSet(requires_python).contains(pyver)
    except Exception:  # noqa: BLE001
        return True


def _version_key(v):
    try:
        from packaging.version import Version
        return Version(str(v))
    except Exception:  # noqa: BLE001
        return _vtuple(v)


def _vtuple(s):
    try:
        parts = [int(x) for x in re.findall(r"\d+", str(s))[:4]]
    except Exception:  # noqa: BLE001
        return ()
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts)


def _logfile(cfg):
    p = resolve_path(cfg, "logs/updater.log")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _audit(cfg, msg):
    try:
        with open(_logfile(cfg), "a") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass
    log.info("updater: %s", msg)


def installed_versions():
    out = {}
    for dist, _imp in REQUIRED:
        try:
            out[dist] = md.version(dist)
        except md.PackageNotFoundError:
            out[dist] = None
    return out


def pypi_latest(dist, timeout=10):
    """Latest release of `dist` that can actually be installed on this Python.

    Returns (best_compatible_version_or_None, newest_published_version_or_None).
    """
    try:
        r = requests.get(PYPI % dist, timeout=timeout, headers={"User-Agent": "leak-sweeper/1.0"})
        if r.status_code >= 400:
            return None, None
        j = r.json() or {}
        info = j.get("info") or {}
        newest = info.get("version")
        best = None
        for ver, files in (j.get("releases") or {}).items():
            if not files:
                continue
            req = files[0].get("requires_python") or info.get("requires_python") or ""
            if not _spec_ok(req):
                continue
            try:
                from packaging.version import Version
                v = Version(ver)
                if v.is_prerelease or v.is_devrelease:
                    continue
                if best is None or v > best[0]:
                    best = (v, ver)
            except Exception:  # noqa: BLE001
                if not re.search(r"[a-zA-Z]", str(ver)):
                    if best is None or _version_key(ver) > best[0]:
                        best = (_version_key(ver), ver)
        if best is None and newest and _spec_ok(info.get("requires_python") or ""):
            best = (_version_key(newest), newest)
        return (best[1] if best else None), newest
    except Exception:  # noqa: BLE001
        return None, None


def check_updates():
    """Return {dist: {'installed': v|None, 'latest': v|None, 'latest_any': v|None, 'newer': bool}}.

    `latest` is the newest release compatible with the running Python, so an old
    interpreter never causes a misleading "upgrade available" every cycle.
    """
    out = {}
    for dist, cur in installed_versions().items():
        latest, latest_any = pypi_latest(dist)
        newer = bool(latest and (cur is None or _version_key(latest) > _version_key(cur)))
        out[dist] = {"installed": cur, "latest": latest, "latest_any": latest_any, "newer": newer}
    return out


def _pip(cfg, args, timeout=600):
    cmd = [sys.executable, "-m", "pip", "install"] + PIP_FLAGS + list(args)
    _audit(cfg, "pip " + " ".join(args[:6]) + (" ..." if len(args) > 6 else ""))
    try:
        with open(_logfile(cfg), "ab") as lf:
            p = subprocess.run(cmd, stdout=lf, stderr=subprocess.STDOUT, timeout=timeout)
        return p.returncode == 0
    except Exception as e:  # noqa: BLE001
        _audit(cfg, "pip failed to run: %s" % type(e).__name__)
        return False


def run_selftest(cfg, timeout=180):
    try:
        p = subprocess.run([sys.executable, "-m", "sweeper", "selftest"],
                           cwd=str(resolve_path(cfg, ".")), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout)
        tail = (p.stdout or b"").decode("utf-8", errors="replace").strip().splitlines()[-1:]
        return p.returncode == 0, (tail[0] if tail else "")
    except Exception as e:  # noqa: BLE001
        return False, "selftest run failed: %s" % type(e).__name__


def run_update(cfg, check_only=False, notifier=None):
    """Install missing packages, upgrade outdated ones, verify with selftest."""
    result = {"checked_at": int(time.time()), "installed_missing": [], "upgraded": [], "selftest_ok": None,
              "details": {}}
    before = check_updates()
    result["details"] = before
    missing = [d for d, v in before.items() if v["installed"] is None]
    newer = [d for d, v in before.items() if v["newer"] and v["installed"] is not None]
    result["available"] = newer
    if check_only:
        return result
    if missing:
        if _pip(cfg, ["--upgrade"] + missing):
            result["installed_missing"] = missing
            _audit(cfg, "installed missing packages: %s" % ", ".join(missing))
    if newer:
        if _pip(cfg, ["--upgrade"] + newer):
            result["upgraded"] = newer
            _audit(cfg, "upgraded: %s" % ", ".join(
                "%s %s->%s" % (d, before[d]["installed"], before[d]["latest"]) for d in newer))
        else:
            _audit(cfg, "pip upgrade failed for: %s" % ", ".join(newer))
    if missing or newer:
        ok, tail = run_selftest(cfg)
        result["selftest_ok"] = ok
        _audit(cfg, "post-update selftest: %s (%s)" % ("PASS" if ok else "FAIL", tail[:120]))
        # Re-read versions so the report/notification reflects what actually got installed.
        after = check_updates()
        changed_missing = [d for d in result["installed_missing"] if after[d]["installed"] is not None]
        changed_up = [d for d in result["upgraded"] if after[d]["installed"] == before[d]["latest"]]
        result["installed_missing"] = changed_missing
        result["upgraded"] = changed_up
        result["unchanged"] = sorted(set(missing + newer) - set(changed_missing) - set(changed_up))
        if notifier is not None and notifier.enabled and (changed_missing or changed_up):
            lines = []
            if result["installed_missing"]:
                lines.append("Installed: " + ", ".join(result["installed_missing"]))
            if result["upgraded"]:
                lines.append("Upgraded: " + ", ".join(
                    "%s %s -> %s" % (d, before[d]["installed"], before[d]["latest"]) for d in result["upgraded"]))
            lines.append("Self-test after update: %s %s" % ("PASS" if ok else "FAIL", tail[:80]))
            notifier.notify(
                "update", "Dependencies updated" if ok else "Dependency update needs attention",
                "\n".join(lines), priority=3 if ok else 4,
                tags=["arrows_counterclockwise"] if ok else ["warning"],
                dedupe_key="update:%s" % time.strftime("%Y%m%d%H", time.localtime()),
            )
    return result
