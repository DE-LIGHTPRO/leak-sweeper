import base64
import logging
import math
import struct
import time

import base58
import requests
from nacl.signing import SigningKey
from solders.hash import Hash
from solders.instruction import Instruction
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.transaction import Transaction
from spl.token.instructions import (
    CloseAccountParams,
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    TransferParams,
    close_account,
    create_idempotent_associated_token_account,
    get_associated_token_address,
    transfer,
)

from ..models import (
    STATUS_DRY_RUN, STATUS_ERROR, STATUS_PENDING, STATUS_SWEPT, STATUS_UNSWEEPABLE, SweepResult,
)

log = logging.getLogger("sweeper.solana")

SYSTEM_PROGRAM = "11111111111111111111111111111111"
SYSTEM_PROGRAM_PUBKEY = Pubkey.from_string(SYSTEM_PROGRAM)
COMPUTE_BUDGET = "ComputeBudget111111111111111111111111111111"
TOKEN_PROGRAM_STR = str(TOKEN_PROGRAM_ID)
TOKEN_2022_PROGRAM_STR = str(TOKEN_2022_PROGRAM_ID)
WSOL_MINT = "So11111111111111111111111111111111111111112"
BASE_FEE = 5000
CU_LIMIT_NATIVE = 2000
CU_LIMIT_SPL = 200000
ATA_RENT_LAMPORTS = 2_039_280


def _cu16(n):
    if n < 0x80:
        return bytes([n])
    if n < 0x4000:
        return bytes([(n & 0x7F) | 0x80, n >> 7])
    return bytes([(n & 0x7F) | 0x80, ((n >> 7) & 0x7F) | 0x80, n >> 14])


def _rpc(urls, method, params, timeout=25, attempts=2):
    """JSON-RPC call with failover across endpoints and retries with backoff on 429/5xx/network errors."""
    last = None
    for url in urls:
        for attempt in range(max(1, attempts)):
            retry = False
            try:
                r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                                  headers={"Content-Type": "application/json", "User-Agent": "leak-sweeper/1.0"},
                                  timeout=timeout)
                if r.status_code == 429 or r.status_code >= 500:
                    retry = True
                    raise RuntimeError("HTTP %s" % r.status_code)
                if r.status_code >= 400:
                    raise RuntimeError("HTTP %s" % r.status_code)
                j = r.json()
                if "error" in j:
                    raise RuntimeError("RPC error: %s" % (j["error"],))
                return j.get("result")
            except Exception as e:  # noqa: BLE001
                last = e
                if isinstance(e, requests.RequestException):
                    retry = True
                if not retry or attempt + 1 >= attempts:
                    break
                time.sleep(0.8 * (attempt + 1))
    raise last


def _space(info):
    """Return data length of a solana account info dict."""
    val = (info or {}).get("value")
    if not val:
        return 0
    if isinstance(val, dict) and val.get("space") is not None:
        try:
            return int(val["space"])
        except Exception:  # noqa: BLE001
            pass
    data = val.get("data")
    if isinstance(data, list) and len(data) >= 1:
        try:
            return len(base64.b64decode(data[0]))
        except Exception:  # noqa: BLE001
            return 0
    return 0


def _priority_price(priority_fee_lamports, cu_limit):
    if not priority_fee_lamports or priority_fee_lamports <= 0:
        return 0
    return -(-int(priority_fee_lamports) * 1_000_000 // int(cu_limit))


def build_transfer_tx(seed32, pub32, dst32, lamports, priority_fee_lamports, blockhash):
    """Native SOL transfer (plain system accounts only)."""
    h = base58.b58decode(blockhash)
    if len(h) != 32:
        raise ValueError("bad blockhash")
    sys_pid = base58.b58decode(SYSTEM_PROGRAM)
    cb_pid = base58.b58decode(COMPUTE_BUDGET)
    price = _priority_price(priority_fee_lamports, CU_LIMIT_NATIVE)
    keys = [pub32, dst32, sys_pid, cb_pid]
    msg = bytearray([1, 0, 2])
    msg += _cu16(len(keys))
    for k in keys:
        msg += k
    msg += h
    instrs = []
    if price > 0:
        d1 = bytes([2]) + struct.pack("<I", CU_LIMIT_NATIVE)   # SetComputeUnitLimit
        instrs.append(bytes([3]) + _cu16(0) + _cu16(len(d1)) + d1)
        d2 = bytes([3]) + struct.pack("<Q", price)             # SetComputeUnitPrice
        instrs.append(bytes([3]) + _cu16(0) + _cu16(len(d2)) + d2)
    d3 = struct.pack("<IQ", 2, int(lamports))                  # System Transfer
    instrs.append(bytes([2]) + _cu16(2) + bytes([0, 1]) + _cu16(len(d3)) + d3)
    msg += _cu16(len(instrs))
    for ix in instrs:
        msg += ix
    msg = bytes(msg)
    sig = SigningKey(seed32).sign(msg).signature
    return base64.b64encode(_cu16(1) + sig + msg).decode()


def build_spl_sweep_tx(seed32, dest, blockhash, source_ata, mint, amount, token_program, dest_ata_exists, priority_fee_lamports):
    """Build a signed SPL-token sweep for one token account.

    - amount > 0: create destination ATA idempotently, transfer all tokens, close source ATA
      (rent goes to the destination wallet).
    - amount == 0: just close the source ATA and send its rent to the destination wallet.
    """
    src_kp = Keypair.from_seed(seed32)
    src = src_kp.pubkey()
    dest_pk = Pubkey.from_string(dest)
    mint_pk = Pubkey.from_string(mint)
    prog_pk = Pubkey.from_string(token_program)
    src_ata_pk = Pubkey.from_string(source_ata)
    dest_ata_pk = get_associated_token_address(dest_pk, mint_pk, prog_pk)
    price = _priority_price(priority_fee_lamports, CU_LIMIT_SPL)
    cb = Pubkey.from_string(COMPUTE_BUDGET)
    ixs = []
    if price > 0:
        ixs.append(Instruction(cb, bytes([2]) + struct.pack("<I", CU_LIMIT_SPL), []))
        ixs.append(Instruction(cb, bytes([3]) + struct.pack("<Q", price), []))
    if amount > 0 and mint != WSOL_MINT:
        if not dest_ata_exists:
            ixs.append(create_idempotent_associated_token_account(src, dest_pk, mint_pk, prog_pk))
        ixs.append(transfer(TransferParams(
            program_id=prog_pk, source=src_ata_pk, dest=dest_ata_pk, owner=src, amount=int(amount))))
    # Closing sends the source ATA's lamports (rent, and wrapped SOL if mint == WSOL) to dest.
    ixs.append(close_account(CloseAccountParams(
        program_id=prog_pk, account=src_ata_pk, dest=dest_pk, owner=src)))
    bh = Hash.from_string(blockhash)
    msg = Message.new_with_blockhash(ixs, src, bh)
    tx = Transaction([src_kp], msg, bh)
    return base64.b64encode(bytes(tx)).decode()


def _wait_sig(urls, sig, timeout=45):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            st = _rpc(urls, "getSignatureStatuses", [[sig], {"searchTransactionHistory": True}])
            val = ((st or {}).get("value") or [None])[0]
        except Exception:  # noqa: BLE001
            val = None
        if val:
            err = val.get("err")
            if err:
                return False, "tx error: %s" % (err,)
            if val.get("confirmationStatus") in ("confirmed", "finalized"):
                return True, val.get("confirmationStatus")
            if (val.get("status") or {}).get("Err"):
                return False, "tx error: %s" % (val["status"]["Err"],)
        time.sleep(0.5)
    return None, "confirmation timeout"


def _collect_token_accounts(urls, address, cap):
    """Return list of dicts for legacy SPL and Token-2022 token accounts owned by address."""
    out = []
    for prog in (TOKEN_PROGRAM_STR, TOKEN_2022_PROGRAM_STR):
        try:
            tok = _rpc(urls, "getTokenAccountsByOwner", [address, {"programId": prog}, {"encoding": "jsonParsed"}])
        except Exception as e:  # noqa: BLE001
            log.debug("getTokenAccountsByOwner(%s) failed: %s", prog, str(e)[:120])
            continue
        for t in ((tok or {}).get("value") or []):
            try:
                pubkey = t["pubkey"]
                acc = t["account"]
                info = acc["data"]["parsed"]["info"]
                amt = int(info["tokenAmount"]["amount"])
                dec = int(info["tokenAmount"].get("decimals", 0) or 0)
                out.append({
                    "ata": pubkey, "mint": info.get("mint", ""), "amount": amt, "decimals": dec,
                    "program": prog, "lamports": int(acc.get("lamports", 0) or 0),
                })
            except Exception:  # noqa: BLE001
                continue
            if len(out) >= cap:
                return out
    return out


def check_and_sweep(session, account, dest, cfg, dry_run=False):
    urls = cfg.get("rpc") or ["https://api.mainnet-beta.solana.com"]
    address = account.address
    try:
        bal_res = _rpc(urls, "getBalance", [address])
        lamports = int((bal_res or {}).get("value", 0) or 0)
        info = _rpc(urls, "getAccountInfo", [address, {"encoding": "base64"}])
    except Exception as e:  # noqa: BLE001
        return [SweepResult("solana", "native", "SOL", 9, address, 0, STATUS_ERROR, detail="balance check failed: %s" % str(e)[:200])]

    results = []
    token_results = []
    max_tokens = int(cfg.get("max_token_accounts", 20))
    tokens = _collect_token_accounts(urls, address, max_tokens) if lamports > 0 else []
    for t in tokens:
        if t["amount"] > 0:
            sym = "WSOL" if t["mint"] == WSOL_MINT else "SPL"
            token_results.append(SweepResult(
                "solana", t["mint"], sym, t["decimals"], t["ata"], t["amount"], STATUS_PENDING,
                detail="SPL token holdings"))
        elif t["lamports"] > 0:
            token_results.append(SweepResult(
                "solana", t["mint"], "RENT", 9, t["ata"], t["lamports"], STATUS_PENDING,
                detail="empty token account rent"))
    results.extend(token_results)

    native = SweepResult("solana", "native", "SOL", 9, address, lamports, STATUS_PENDING, detail="native holdings")
    val = (info or {}).get("value")
    space = _space(info)
    plain_account = (not val) or ((val.get("owner") == SYSTEM_PROGRAM) and space == 0)
    if lamports > 0:
        results.append(native)
    elif not token_results:
        return []

    if dry_run:
        for r in token_results:
            r.status = STATUS_DRY_RUN
        if lamports > 0:
            native.status = STATUS_DRY_RUN if plain_account else STATUS_UNSWEEPABLE
            if not plain_account:
                native.detail = "account not a plain system account (owner=%s, space=%s; likely nonce/Program account)" % (
                    (val or {}).get("owner", "")[:12], space)
        return results

    if not plain_account and lamports > 0:
        native.status = STATUS_UNSWEEPABLE
        native.detail = "native SOL not transferable: account not a plain system account (owner=%s, space=%s; likely nonce/Program account)" % (
            (val or {}).get("owner", "")[:12], space)

    priority = int(cfg.get("priority_fee_lamports", 20000) or 0)
    seed32, pub32 = base58.b58decode(account.key)[:32], base58.b58decode(account.key)[32:]
    if bytes(SigningKey(seed32).verify_key) != pub32:
        for r in results:
            r.status = STATUS_ERROR
            r.detail = "keypair mismatch"
        return results
    dst32 = base58.b58decode(dest)
    if len(dst32) != 32:
        for r in results:
            r.status = STATUS_ERROR
            r.detail = "bad destination"
        return results

    # ---- SPL token accounts (and rent from empty token accounts) first ----
    for t, r in zip(tokens, token_results):
        if r.status != STATUS_PENDING:
            continue
        try:
            cur_lamports = int((_rpc(urls, "getBalance", [address]) or {}).get("value", 0) or 0)
        except Exception:  # noqa: BLE001
            cur_lamports = lamports
        fee = BASE_FEE + priority
        # Determine whether destination ATA already exists (rent cost only if missing).
        need_rent = 0
        dest_ata_exists = True
        if t["amount"] > 0 and t["mint"] != WSOL_MINT:
            try:
                dest_ata = str(get_associated_token_address(Pubkey.from_string(dest), Pubkey.from_string(t["mint"]), Pubkey.from_string(t["program"])))
                ai = _rpc(urls, "getAccountInfo", [dest_ata, {"encoding": "base64"}])
                dest_ata_exists = bool((ai or {}).get("value"))
            except Exception:  # noqa: BLE001
                dest_ata_exists = False
            if not dest_ata_exists:
                need_rent = ATA_RENT_LAMPORTS
        if cur_lamports < fee + need_rent:
            r.status = STATUS_PENDING
            r.detail = "insufficient SOL for SPL sweep fee/rent (need %d lamports, have %d)" % (fee + need_rent, cur_lamports)
            continue
        last_err = None
        done = False
        for _attempt in range(3):
            try:
                bh = (_rpc(urls, "getLatestBlockhash", [{"commitment": "confirmed"}]) or {}).get("value") or {}
                blockhash = bh.get("blockhash")
                txb64 = build_spl_sweep_tx(
                    seed32, dest, blockhash, t["ata"], t["mint"], t["amount"], t["program"],
                    dest_ata_exists, priority)
                sig = _rpc(urls, "sendTransaction", [txb64, {"encoding": "base64", "skipPreflight": True,
                                                              "maxRetries": 5, "preflightCommitment": "confirmed"}])
            except Exception as e:  # noqa: BLE001
                last_err = e
                time.sleep(1.0)
                continue
            ok, detail = _wait_sig(urls, sig)
            r.txid = sig or ""
            if ok:
                r.status = STATUS_SWEPT
                if t["amount"] > 0 and t["mint"] == WSOL_MINT:
                    r.detail = "WSOL account closed; wrapped SOL + rent sent to destination as SOL (fee %d lamports)" % fee
                elif t["amount"] > 0:
                    r.detail = "SPL swept to destination ATA (fee %d lamports)" % fee
                else:
                    r.detail = "closed empty token account; rent %d lamports sent to destination" % t["lamports"]
                done = True
                break
            if ok is None:
                r.status = STATUS_PENDING
                r.detail = "broadcast sent, confirmation unknown"
                done = True
                break
            last_err = RuntimeError(detail)
            time.sleep(1.0)
        if not done and r.status == STATUS_PENDING:
            r.status = STATUS_ERROR
            r.detail = "SPL sweep failed: %s" % str(last_err)[:200]

    # ---- native SOL ----
    # Only sweep SOL when every token account result is settled; otherwise the SOL balance is
    # needed to pay fees for the remaining token sweep/close transactions on the next recheck.
    blocked = [r for r in token_results if r.amount_raw > 0 and r.status not in (STATUS_SWEPT, STATUS_UNSWEEPABLE)]
    if lamports > 0 and plain_account and blocked:
        native.status = STATUS_PENDING
        native.detail = "holding SOL until token sweep completes (%s)" % ", ".join(
            "%s:%s" % (r.symbol, r.status) for r in blocked[:5])
    elif lamports > 0 and plain_account:
        try:
            cur_lamports = int((_rpc(urls, "getBalance", [address]) or {}).get("value", 0) or 0)
        except Exception:  # noqa: BLE001
            cur_lamports = lamports
        fee = BASE_FEE + max(0, priority)
        amount = cur_lamports - fee
        if amount <= 0 or amount < int(cfg.get("min_sweep_lamports", 1)):
            if native.status == STATUS_PENDING:
                native.detail = "balance %d lamports <= fee %d" % (cur_lamports, fee)
        else:
            last_err = None
            for _attempt in range(3):
                bh = (_rpc(urls, "getLatestBlockhash", [{"commitment": "confirmed"}]) or {}).get("value") or {}
                blockhash = bh.get("blockhash")
                txb64 = build_transfer_tx(seed32, pub32, dst32, amount, priority, blockhash)
                try:
                    sig = _rpc(urls, "sendTransaction", [txb64, {"encoding": "base64", "skipPreflight": True,
                                                                  "maxRetries": 5, "preflightCommitment": "confirmed"}])
                except Exception as e:  # noqa: BLE001
                    last_err = e
                    time.sleep(1.0)
                    continue
                ok, detail = _wait_sig(urls, sig)
                native.txid = sig or ""
                native.amount_raw = amount
                if ok:
                    native.status = STATUS_SWEPT
                    native.detail = "SOL swept (fee %d lamports, priority %d)" % (fee, priority)
                    break
                if ok is None:
                    native.status = STATUS_PENDING
                    native.detail = "broadcast sent, confirmation unknown (fee %d)" % fee
                    break
                last_err = RuntimeError(detail)
                time.sleep(1.0)
            else:
                native.status = STATUS_ERROR
                native.detail = "sweep failed: %s" % str(last_err)[:200]
    return results
