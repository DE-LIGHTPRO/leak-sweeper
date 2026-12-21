import logging
import math
import re

from embit import ec as embit_ec
from embit import script as embit_script
from embit.transaction import Transaction, TransactionInput, TransactionOutput

from ..models import (
    STATUS_DRY_RUN, STATUS_ERROR, STATUS_PENDING, STATUS_SWEPT, STATUS_UNSWEEPABLE, SweepResult,
)
from ..net import request_json, request_text

log = logging.getLogger("sweeper.btc")

SIGHASH_ALL = 1


def _apis(cfg):
    apis = cfg.get("api") or ["https://mempool.space/api"]
    if isinstance(apis, str):
        apis = [apis]
    return [a.rstrip("/") for a in apis if a]


def _get_json(session, cfg, path):
    """GET on the first Bitcoin API endpoint that answers (mempool.space, then blockstream.info, ...)."""
    last = None
    for base in _apis(cfg):
        try:
            return request_json(session, "GET", base + path, timeout=cfg.get("_timeout", 25), retries=1)
        except Exception as e:  # noqa: BLE001
            last = e
    raise last if last else RuntimeError("no Bitcoin API endpoint configured")


def get_balance(session, cfg, addr):
    j = _get_json(session, cfg, "/address/%s" % addr) or {}
    cs = j.get("chain_stats") or {}
    ms = j.get("mempool_stats") or {}
    # Include unconfirmed (mempool) deltas: otherwise a brand-new incoming tx would look like an
    # empty wallet and the candidate would not be rechecked for a week.
    confirmed = int(cs.get("funded_txo_sum", 0)) - int(cs.get("spent_txo_sum", 0))
    pending = int(ms.get("funded_txo_sum", 0)) - int(ms.get("spent_txo_sum", 0))
    return confirmed + pending


def get_utxos(session, cfg, addr):
    j = _get_json(session, cfg, "/address/%s/utxo" % addr)
    return j or []


def get_fee_rate(session, cfg):
    maxr = int(cfg.get("max_fee_rate", 500))
    last = None
    for base in _apis(cfg):
        try:
            if "mempool.space" in base:
                j = request_json(session, "GET", base + "/v1/fees/recommended",
                                 timeout=cfg.get("_timeout", 25), retries=1) or {}
                key = cfg.get("fee_priority", "fastestFee")
                rate = j.get(key) or j.get("halfHourFee") or j.get("hourFee") or 1
            else:
                # blockstream.info style: {"1": 12.3, "2": 8.1, ...} sat/vB per target block
                j = request_json(session, "GET", base + "/fee-estimates",
                                 timeout=cfg.get("_timeout", 25), retries=1) or {}
                target = str(int(cfg.get("fee_target_blocks", 1) or 1))
                rate = j.get(target) or j.get("1") or next(iter(j.values()), 1)
            return max(1, min(int(math.ceil(float(rate))), maxr))
        except Exception as e:  # noqa: BLE001
            last = e
    raise last if last else RuntimeError("fee estimate unavailable")


def _dest_script(dest):
    return embit_script.address_to_scriptpubkey(dest)


def _estimate_vsize(subkind, n_in):
    if subkind == "p2wpkh":
        return 11 + 68 * n_in + 31
    if subkind == "p2pkh_unc":
        return 10 + 180 * n_in + 34
    return 10 + 148 * n_in + 34


def _pubkey_for(priv, priv_bytes, subkind):
    if subkind == "p2pkh_unc":
        from coincurve import PrivateKey as CKPrivateKey
        raw_unc = CKPrivateKey(priv_bytes).public_key.format(compressed=False)
        return embit_ec.PublicKey.parse(raw_unc)
    return priv.get_public_key()


def build_sweep_tx(priv_hex, priv_bytes, subkind, utxos, dest, fee_rate):
    """Returns (raw_hex, amount_sats, fee_sats) or raises ValueError."""
    if subkind not in ("p2wpkh", "p2pkh", "p2pkh_unc"):
        raise ValueError("unsupported btc subkind: %s" % subkind)
    priv = embit_ec.PrivateKey(priv_bytes)
    pub = _pubkey_for(priv, priv_bytes, subkind)
    spk = embit_script.p2wpkh(pub) if subkind == "p2wpkh" else embit_script.p2pkh(pub)
    total = sum(int(u["value"]) for u in utxos)
    vsize = _estimate_vsize(subkind, len(utxos))
    fee = int(math.ceil(vsize * fee_rate))
    amount = total - fee
    if amount <= 0:
        raise ValueError("fee exceeds balance")
    tx = Transaction(version=2, vin=[], vout=[], locktime=0)
    for u in utxos:
        tx.vin.append(TransactionInput(bytes.fromhex(u["txid"]), int(u["vout"]), sequence=0xFFFFFFFD))
    tx.vout.append(TransactionOutput(int(amount), _dest_script(dest)))
    if subkind == "p2wpkh":
        for i, u in enumerate(utxos):
            h = tx.sighash_segwit(i, spk, int(u["value"]), sighash=SIGHASH_ALL)
            sig = priv.sign(h)
            tx.vin[i].witness = embit_script.witness_p2wpkh(sig, pub, sighash=SIGHASH_ALL)
    else:
        for i in range(len(utxos)):
            h = tx.sighash_legacy(i, spk, sighash=SIGHASH_ALL)
            sig = priv.sign(h)
            tx.vin[i].script_sig = embit_script.script_sig_p2pkh(sig, pub, sighash=SIGHASH_ALL)
    raw = tx.serialize()
    # safety: parsed txid must be deterministic and non-empty
    if not tx.txid():
        raise ValueError("failed to build tx")
    return raw.hex(), int(amount), fee


def broadcast(session, cfg, raw_hex):
    last = None
    for base in _apis(cfg):
        try:
            txt = request_text(session, "POST", base + "/tx", data=raw_hex,
                               headers={"Content-Type": "text/plain"}, timeout=cfg.get("_timeout", 25), retries=1)
            txid = (txt or "").strip()
            if not re.fullmatch(r"[0-9a-fA-F]{64}", txid):
                raise RuntimeError("unexpected broadcast response: %s" % txid[:120])
            return txid.lower()
        except Exception as e:  # noqa: BLE001
            last = e
    raise last if last else RuntimeError("broadcast failed")


def check_and_sweep(session, account, dest, cfg, dry_run=False):
    """account: derive.Account with family='btc'. Returns list[SweepResult]."""
    out = []
    try:
        bal = get_balance(session, cfg, account.address)
    except Exception as e:  # noqa: BLE001
        return [SweepResult("bitcoin", "native", "BTC", 8, account.address, 0, STATUS_ERROR, detail="balance check failed: %s" % str(e)[:200])]
    if bal <= 0:
        return []
    r = SweepResult("bitcoin", "native", "BTC", 8, account.address, bal, STATUS_PENDING, detail="utxo holdings")
    out.append(r)
    if dry_run:
        r.status = STATUS_DRY_RUN
        return out
    try:
        utxos = get_utxos(session, cfg, account.address)
    except Exception as e:  # noqa: BLE001
        r.status = STATUS_ERROR
        r.detail = "utxo fetch failed: %s" % str(e)[:200]
        return out
    confirmed = [u for u in utxos if (u.get("status") or {}).get("confirmed", False)]
    if not confirmed:
        r.status = STATUS_PENDING
        r.detail = "only unconfirmed UTXOs (%d)" % len(utxos)
        return out
    try:
        rate = get_fee_rate(session, cfg)
    except Exception:  # noqa: BLE001
        rate = 20
    try:
        raw_hex, amount, fee = build_sweep_tx(account.key, bytes.fromhex(account.key), account.subkind, confirmed, dest, rate)
    except Exception as e:  # noqa: BLE001
        r.status = STATUS_PENDING
        r.detail = "cannot build sweep tx: %s" % str(e)[:200]
        return out
    if amount < int(cfg.get("min_sweep_sats", 1000)):
        r.status = STATUS_PENDING
        r.detail = "amount %d sats below min after fee (%d sats @ %d sat/vB)" % (amount, fee, rate)
        return out
    # destination script must be a P2WPKH script; do not blindly send to arbitrary scripts
    try:
        dspk = _dest_script(dest)
        if dspk.data[0] not in (0x00, 0x76):  # P2WPKH/P2WSH or P2PKH
            r.status = STATUS_UNSWEEPABLE
            r.detail = "unsupported destination script type"
            return out
    except Exception as e:  # noqa: BLE001
        r.status = STATUS_ERROR
        r.detail = "bad destination: %s" % str(e)[:200]
        return out
    try:
        txid = broadcast(session, cfg, raw_hex)
        r.txid = txid
        r.amount_raw = amount
        r.status = STATUS_SWEPT
        r.detail = "BTC swept (fee %d sats @ %d sat/vB, %d inputs)" % (fee, rate, len(confirmed))
    except Exception as e:  # noqa: BLE001
        r.status = STATUS_ERROR
        r.detail = "broadcast failed: %s" % str(e)[:250]
    return out
