import logging
import time

import base58
import requests
from tronpy import Tron
from tronpy.contract import Contract
from tronpy.keys import PrivateKey as TronPrivateKey
from tronpy.providers import HTTPProvider

from ..derive import tron_address_from_priv
from ..models import (
    STATUS_DRY_RUN, STATUS_ERROR, STATUS_PENDING, STATUS_SWEPT, STATUS_UNSWEEPABLE, SweepResult,
)
from ..net import request_json

log = logging.getLogger("sweeper.tron")

# Multiple public endpoints: TronGrid aggressively rate-limits keyless clients, and
# some public nodes only expose one of the two HTTP surfaces (REST vs wallet JSON).
REST_ENDPOINTS_DEFAULT = ["https://api.trongrid.io", "https://tron-mainnet.token.im"]
JSON_ENDPOINTS_DEFAULT = ["https://tron-mainnet.token.im", "https://api.trongrid.io", "https://tron-rpc.publicnode.com"]

# Standard TRC20 transfer ABI, kept locally so no /wallet/getcontract round-trip is needed.
TRC20_ABI = [{
    "name": "transfer", "type": "function", "stateMutability": "nonpayable",
    "inputs": [{"name": "_to", "type": "address"}, {"name": "_value", "type": "uint256"}],
    "outputs": [{"name": "", "type": "bool"}],
}]


def _as_list(v, default):
    if v is None:
        return list(default)
    if isinstance(v, str):
        return [v]
    return list(v)


def _rest_bases(cfg):
    return _as_list(cfg.get("rpc"), REST_ENDPOINTS_DEFAULT)


def _json_endpoints(cfg):
    eps = _as_list(cfg.get("json_rpc"), JSON_ENDPOINTS_DEFAULT)
    for ep in _rest_bases(cfg):
        if ep not in eps and ("trongrid" in ep or "token.im" in ep):
            eps.append(ep)
    return eps


def _self_hex(addr):
    return base58.b58decode_check(addr).hex()


def _perm_weight(perm, self_hex):
    """Return (self_weight, threshold, other_key_addresses). Default permission = self weight 1."""
    if not perm:
        return 1, 1, []
    keys = perm.get("keys") or []
    thr = int(perm.get("threshold", 1) or 1)
    weight = sum(int(k.get("weight", 0) or 0) for k in keys if str(k.get("address", "")).lower() == self_hex.lower())
    others = [str(k.get("address", "")) for k in keys if str(k.get("address", "")).lower() != self_hex.lower()]
    return weight, thr, others


def _permission_summary(acct, addr):
    self_hex = _self_hex(addr)
    if not acct:
        return {"sweepable": True, "note": "uninitialized account (no permissions set)"}
    owner = acct.get("owner_permission")
    actives = acct.get("active_permission") or []
    active0 = actives[0] if actives else None
    o_w, o_thr, o_others = _perm_weight(owner, self_hex)
    a_w, a_thr, a_others = _perm_weight(active0, self_hex)
    others = sorted(set(o_others + a_others))
    # Self key not present at all, or present but under threshold with threshold 1:
    # someone else replaced the permissions -> hijacked, original key is useless.
    if o_w <= 0 or a_w <= 0:
        return {
            "sweepable": False,
            "note": "hijacked: self key missing/zero-weight (owner weight=%d/%d, active weight=%d/%d)" % (o_w, o_thr, a_w, a_thr),
            "others": others,
        }
    # Self key is a signer but cannot meet the threshold alone -> multisig (needs cosigner).
    if o_w < o_thr or a_w < a_thr:
        return {
            "sweepable": False,
            "note": "multisig: threshold owner=%d/%d active=%d/%d (needs additional signer)" % (o_w, o_thr, a_w, a_thr),
            "others": others,
        }
    return {"sweepable": True, "note": "self-owned single-sig"}


def _pending_trc20(results):
    """TRC20 results that still hold tokens and were not swept (native TRX must be kept for them)."""
    return [r for r in results if r.asset != "native" and r.amount_raw > 0 and r.status != STATUS_SWEPT]


def _trc20_balance(acct, contract):
    total = 0
    for item in (acct or {}).get("trc20") or []:
        if isinstance(item, dict):
            try:
                total += int(item.get(contract, 0) or 0)
            except Exception:  # noqa: BLE001
                continue
    return total


def _account_info(session, cfg, addr, timeout=25):
    """Fetch account (balance, permissions, trc20) from the first working REST endpoint.

    Returns the account dict, or None for an uninitialized account. Raises if every endpoint fails.
    """
    api_key = cfg.get("api_key") or ""
    headers = {"Accept": "application/json"}
    if api_key:
        headers["TRON-PRO-API-KEY"] = api_key
    last = None
    for base in _rest_bases(cfg):
        try:
            j = request_json(session, "GET", "%s/v1/accounts/%s" % (base.rstrip("/"), addr),
                             headers=headers, timeout=timeout, retries=1)
            # A real TronGrid response always carries a "data" list (empty for uninitialized
            # accounts). Anything else (Error payload, rate-limit body) must fail over instead
            # of being mistaken for "no funds".
            if not isinstance(j, dict) or "data" not in j or not isinstance(j.get("data"), list):
                raise RuntimeError("unexpected TRON account response: %s" % str(j)[:160])
            data = j.get("data") or []
            return data[0] if data else None
        except Exception as e:  # noqa: BLE001
            last = e
    raise last if last else RuntimeError("no TRON endpoint available")


def _make_clients(cfg):
    api_key = cfg.get("api_key") or ""
    clients = []
    for ep in _json_endpoints(cfg):
        try:
            provider = HTTPProvider(endpoint_uri=ep, api_key=(api_key if "trongrid" in ep and api_key else None), timeout=20.0)
            clients.append((ep, Tron(provider=provider, network="mainnet")))
        except Exception as e:  # noqa: BLE001
            log.debug("cannot init TRON client %s: %s", ep, str(e)[:120])
    return clients


def _parse_broadcast(res, fallback_txid):
    if isinstance(res, dict):
        if res.get("result") is True or res.get("result") == "SUCCESS":
            return str(res.get("txid") or res.get("txID") or fallback_txid), False
        code = str(res.get("code") or "")
        if "DUP" in code.upper() or "DUP" in str(res).upper():
            return fallback_txid, True
        raise RuntimeError("broadcast rejected: %s" % str(res)[:200])
    if isinstance(res, str) and res:
        return res, False
    raise RuntimeError("unexpected broadcast result: %r" % (res,))


def _wait_tx(clients, txid, timeout=75):
    """Returns (True, 'ok'), (False, detail) on failure, or (None, 'timeout') if unknown."""
    if not txid:
        return False, "no txid returned"
    deadline = time.time() + timeout
    while time.time() < deadline:
        info = None
        for _ep, client in clients:
            try:
                info = client.get_transaction_info(txid)
                if info:
                    break
            except Exception:  # noqa: BLE001
                info = None
        if info:
            receipt = info.get("receipt") or {}
            res = receipt.get("result") if isinstance(receipt, dict) else None
            if info.get("result") == "FAILED" or (isinstance(res, str) and res not in ("SUCCESS", "")):
                return False, "tx failed: %s %s" % (info.get("result"), res)
            if res == "SUCCESS" or info.get("result") == "SUCCESS" or info.get("blockNumber"):
                return True, "ok"
        time.sleep(0.6)
    return None, "confirmation timeout"


def check_and_sweep(priv_hex, dest, cfg, dry_run=False):
    address = tron_address_from_priv(bytes.fromhex(priv_hex))
    timeout = int(cfg.get("_timeout", 25))
    session = requests.Session()
    results = []
    try:
        acct = _account_info(session, cfg, address, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        return [SweepResult("tron", "native", "TRX", 6, address, 0, STATUS_ERROR, detail="account fetch failed: %s" % str(e)[:200])]

    balance_sun = int((acct or {}).get("balance", 0) or 0)
    trc20 = {}
    for item in (acct or {}).get("trc20") or []:
        if isinstance(item, dict):
            for k, v in item.items():
                try:
                    trc20[k] = trc20.get(k, 0) + int(v)
                except Exception:  # noqa: BLE001
                    continue
    usdt_contract = cfg.get("usdt_contract")
    usdt_bal = int(trc20.get(usdt_contract, 0))

    if balance_sun == 0 and usdt_bal == 0:
        return []

    if balance_sun > 0:
        results.append(SweepResult("tron", "native", "TRX", 6, address, balance_sun, STATUS_PENDING, detail="native holdings"))
    if usdt_bal > 0:
        results.append(SweepResult("tron", usdt_contract, "USDT", 6, address, usdt_bal, STATUS_PENDING, detail="TRC20 holdings"))

    perm = _permission_summary(acct, address)
    if not perm["sweepable"]:
        for r in results:
            r.status = STATUS_UNSWEEPABLE
            r.detail = perm["note"]
        return results

    if dry_run:
        for r in results:
            r.status = STATUS_DRY_RUN
        return results

    clients = _make_clients(cfg)
    if not clients:
        for r in results:
            r.status = STATUS_ERROR
            r.detail = "no TRON JSON endpoint configured"
        return results
    pk = TronPrivateKey(bytes.fromhex(priv_hex))

    def refresh():
        try:
            a = _account_info(session, cfg, address, timeout=timeout)
            return int((a or {}).get("balance", 0) or 0)
        except Exception:  # noqa: BLE001
            return balance_sun

    # TRC20 first (needs TRX to pay energy/bandwidth)
    for r in results:
        if r.asset == "native":
            continue
        if not cfg.get("sweep_trc20", True):
            r.status = STATUS_PENDING
            r.detail = "TRC20 sweeping disabled"
            continue
        min_trx = int(cfg.get("trc20_min_trx_sun", 40_000_000))
        now_sun = refresh()
        if now_sun < min_trx:
            r.status = STATUS_PENDING
            r.detail = "insufficient TRX (%d sun) to pay energy for TRC20 transfer (need >= %d)" % (now_sun, min_trx)
            continue
        limit = min(int(cfg.get("trc20_fee_limit_sun", 60_000_000)), max(1_000_000, now_sun - 1_100_000))
        last_err = None
        sent = False
        for ep, client in clients:
            try:
                contract = Contract(r.asset, abi=TRC20_ABI, client=client)
                txn = (
                    contract.functions.transfer(dest, int(r.amount_raw))
                    .with_owner(address)
                    .fee_limit(int(limit))
                    .build()
                    .sign(pk)
                )
                txid, _dup = _parse_broadcast(txn.broadcast(), txn.txid)
                r.txid = txid or ""
                ok, detail = _wait_tx(clients, txid)
                if ok:
                    remaining = None
                    try:
                        remaining = _trc20_balance(_account_info(session, cfg, address, timeout=timeout), r.asset)
                    except Exception:  # noqa: BLE001
                        remaining = None
                    if remaining:
                        r.status = STATUS_PENDING
                        r.detail = "tx %s confirmed but token balance still %d; will retry" % (txid[:18], remaining)
                    else:
                        r.status = STATUS_SWEPT
                        r.detail = "TRC20 swept"
                elif ok is None:
                    r.status = STATUS_PENDING
                    r.detail = "broadcast sent, confirmation unknown"
                else:
                    r.status = STATUS_ERROR
                    r.detail = detail
                sent = True
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
                log.debug("tron TRC20 broadcast failed via %s: %s", ep, str(e)[:160])
                continue
        if not sent:
            r.status = STATUS_ERROR
            r.detail = "TRC20 sweep failed on all endpoints: %s" % str(last_err)[:200]

    # TRX sweep - only when no TRC20 result is left unswept. Otherwise the TRX balance is the
    # only energy/bandwidth the account has, and sweeping it would strand the pending token.
    native_res = next((r for r in results if r.asset == "native"), None)
    blocked = _pending_trc20(results)
    if native_res is not None and blocked and cfg.get("sweep_trc20", True):
        native_res.status = STATUS_PENDING
        native_res.detail = "holding TRX until TRC20 sweep completes (%s)" % ", ".join(
            "%s:%s" % (r.symbol, r.status) for r in blocked)
    elif native_res is not None:
        now_sun = refresh()
        reserve = int(cfg.get("fee_reserve_sun", 1_100_000))
        try:
            d_acct = _account_info(session, cfg, dest, timeout=timeout)
            if not d_acct:
                reserve += int(cfg.get("activation_reserve_sun", 1_100_000))
        except Exception:  # noqa: BLE001
            reserve += int(cfg.get("activation_reserve_sun", 1_100_000))
        amount = now_sun - reserve
        if amount <= 0 or amount < int(cfg.get("min_sweep_sun", 150_000)):
            native_res.status = STATUS_PENDING
            native_res.detail = "balance %d sun <= reserve+fee %d sun" % (now_sun, reserve)
        else:
            last_err = None
            sent = False
            for ep, client in clients:
                try:
                    txn = client.trx.transfer(address, dest, int(amount)).build().sign(pk)
                    txid, _dup = _parse_broadcast(txn.broadcast(), txn.txid)
                    native_res.amount_raw = int(amount)
                    native_res.txid = txid or ""
                    ok, detail = _wait_tx(clients, txid)
                    if ok:
                        native_res.status = STATUS_SWEPT
                        native_res.detail = "native swept"
                    elif ok is None:
                        native_res.status = STATUS_PENDING
                        native_res.detail = "broadcast sent, confirmation unknown"
                    else:
                        native_res.status = STATUS_ERROR
                        native_res.detail = detail
                    sent = True
                    break
                except Exception as e:  # noqa: BLE001
                    last_err = e
                    log.debug("tron TRX broadcast failed via %s: %s", ep, str(e)[:160])
                    continue
            if not sent:
                native_res.status = STATUS_ERROR
                native_res.detail = "native sweep failed on all endpoints: %s" % str(last_err)[:200]
    return results
