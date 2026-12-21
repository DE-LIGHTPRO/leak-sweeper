import logging
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from eth_account import Account
from eth_utils import keccak, to_checksum_address

from ..models import (
    STATUS_DRY_RUN, STATUS_ERROR, STATUS_PENDING, STATUS_SWEPT, STATUS_UNSWEEPABLE, SweepResult,
)
from ..net import HttpError, make_session, rpc_batch, rpc_call

log = logging.getLogger("sweeper.evm")

# Shared across EvmChain instances (each worker builds its own chain object): token decimals
# never change, so one RPC per token per process is enough.
_DECIMALS_CACHE = {}
_SEND_POOL = ThreadPoolExecutor(max_workers=32, thread_name_prefix="bcast")
_ALREADY_OK = ("already known", "known transaction", "already imported", "transaction already in pool",
               "nonce too low", "already exists")

TRANSFER_SELECTOR = "a9059cbb"
BALANCEOF_SELECTOR = "70a08231"
DECIMALS_SELECTOR = "313ce567"
OP_STACK_ORACLE = "0x420000000000000000000000000000000000000F"
GET_L1_FEE_SELECTOR = "49948e0e"  # getL1Fee(bytes)


def _pad_addr(a):
    a = a.lower()
    if a.startswith("0x"):
        a = a[2:]
    return a.rjust(64, "0")


def _pad_uint(n):
    return hex(int(n))[2:].rjust(64, "0")


def erc20_balanceof_data(holder):
    return "0x" + BALANCEOF_SELECTOR + _pad_addr(holder)


def erc20_transfer_data(to, amount):
    return "0x" + TRANSFER_SELECTOR + _pad_addr(to) + _pad_uint(amount)


class EvmChain:
    def __init__(self, name, spec, session, timeout=25, receipt_timeout=60):
        self.name = name
        self.spec = spec
        self.session = session
        self.timeout = timeout
        self.receipt_timeout = float(receipt_timeout or 60)
        self.chain_id = int(spec["chain_id"])
        self.rpcs = list(spec.get("rpc") or [])
        self.private_rpcs = list(spec.get("private_rpc") or [])
        self.tokens = dict(spec.get("tokens") or {})
        self._decimals_cache = {}
        self.public_delay = float(spec.get("public_broadcast_delay", 1.2))

    # ---------- RPC helpers ----------
    def _rpc(self, method, params):
        last = None
        for url in self.rpcs:
            try:
                return rpc_call(self.session, url, method, params, timeout=self.timeout, retries=1)
            except Exception as e:  # noqa: BLE001
                last = e
        raise last

    def _rpc_batch(self, calls):
        """Returns (results_by_id, errors_by_id) from the first RPC endpoint that answers."""
        last = None
        for url in self.rpcs:
            try:
                return rpc_batch(self.session, url, calls, timeout=self.timeout, retries=1)
            except Exception as e:  # noqa: BLE001
                last = e
        raise last

    def _send_raw(self, raw_hex):
        """Broadcast a signed transaction as fast and privately as possible.

        - Private / MEV-protected relays (e.g. Flashbots Protect) are sent immediately, all
          in parallel; if one accepts, we return right away and never touch the public mempool.
        - If no private relay answers within `public_delay` seconds (or none is configured),
          the public RPC endpoints are raced in parallel and the first acceptance wins.
        - "already known / nonce too low" responses count as accepted (tx hash is derived from
          the signed bytes), so a previously propagated tx is confirmed instead of erroring.
        """
        txid = "0x" + keccak(bytes.fromhex(raw_hex[2:] if raw_hex.startswith("0x") else raw_hex)).hex()

        def attempt(url):
            try:
                r = rpc_call(make_session(), url, "eth_sendRawTransaction", [raw_hex],
                             timeout=self.timeout, retries=0)
                return ("ok", r)
            except Exception as e:  # noqa: BLE001
                low = str(e).lower()
                if any(k in low for k in _ALREADY_OK):
                    return ("ok", txid)
                return ("err", e)

        pending = set()

        def submit(urls):
            for u in urls:
                pending.add(_SEND_POOL.submit(attempt, u))

        priv = list(self.private_rpcs)
        pub = list(self.rpcs)
        if not priv:
            submit(pub)
        else:
            submit(priv)
            deadline = time.time() + max(0.0, self.public_delay)
            while pending:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                done, pending = wait(pending, timeout=remaining, return_when=FIRST_COMPLETED)
                for f in done:
                    kind, val = f.result()
                    if kind == "ok":
                        return val
            if not pending:
                raise RuntimeError("all private relays rejected the transaction")
            submit(pub)
        last = None
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for f in done:
                kind, val = f.result()
                if kind == "ok":
                    return val
                last = val
        raise last if last else RuntimeError("broadcast failed: no RPC endpoint accepted the transaction")

    # ---------- reads ----------
    def get_native(self, addr):
        r = self._rpc("eth_getBalance", [addr, "latest"])
        return int(r, 16) if r else 0

    def get_code(self, addr):
        return self._rpc("eth_getCode", [addr, "latest"]) or "0x"

    def get_token_balances(self, addr):
        if not self.tokens:
            return []
        syms = list(self.tokens.keys())
        adds = [self.tokens[s] for s in syms]
        calls = [("eth_call", [{"to": t, "data": erc20_balanceof_data(addr)}, "latest"]) for t in adds]
        res, _errors = self._rpc_batch(calls)
        out = []
        for i, sym in enumerate(syms):
            r = res.get(i)
            if r and r not in ("0x", "0x0"):
                try:
                    v = int(r, 16)
                except ValueError:
                    v = 0
                if v > 0:
                    out.append((sym, adds[i], v))
        return out

    def get_balances(self, addr, include_tokens=True):
        """Return (native_wei, [(symbol, token_address, raw_balance), ...]) in one batch."""
        syms = list(self.tokens.keys()) if include_tokens else []
        calls = [("eth_getBalance", [addr, "latest"])]
        for sym in syms:
            calls.append(("eth_call", [{"to": self.tokens[sym], "data": erc20_balanceof_data(addr)}, "latest"]))
        res, errors = self._rpc_batch(calls)
        # A JSON-RPC error on the native balance must not be mistaken for a zero balance
        # (that would mark a funded candidate as empty and skip it for a week).
        if 0 in errors:
            raise RuntimeError("eth_getBalance RPC error: %s" % (errors[0],))
        r0 = res.get(0)
        if r0 is None:
            raise RuntimeError("eth_getBalance returned no result")
        native = int(r0, 16) if r0 not in ("0x", "0x0") else 0
        out = []
        for i, sym in enumerate(syms):
            r = res.get(i + 1)
            if r and r not in ("0x", "0x0"):
                try:
                    v = int(r, 16)
                except ValueError:
                    v = 0
                if v > 0:
                    out.append((sym, self.tokens[sym], v))
        return native, out

    def get_token_balance(self, addr, token):
        """Single-token balanceOf; used to verify a token transfer really moved the tokens."""
        r = self._rpc("eth_call", [{"to": token, "data": erc20_balanceof_data(addr)}, "latest"])
        if not r or r in ("0x", "0x0"):
            return 0
        return int(r, 16)

    def token_decimals(self, token):
        token = to_checksum_address(token)
        key = (self.name, token)
        if token in self._decimals_cache:
            return self._decimals_cache[token]
        if key in _DECIMALS_CACHE:
            self._decimals_cache[token] = _DECIMALS_CACHE[key]
            return _DECIMALS_CACHE[key]
        dec = 18
        try:
            r = self._rpc("eth_call", [{"to": token, "data": "0x" + DECIMALS_SELECTOR}, "latest"])
            if r and r not in ("0x", "0x0"):
                dec = int(r, 16)
            else:
                # empty result: do not cache forever, maybe transient
                return dec
        except Exception:  # noqa: BLE001
            return dec
        self._decimals_cache[token] = dec
        _DECIMALS_CACHE[key] = dec
        return dec

    def get_fees(self):
        """Returns (base_fee_wei_or_None, priority_fee_wei, max_fee_wei). One batched RPC when possible."""
        base = priority = gp = None
        try:
            res, errors = self._rpc_batch([
                ("eth_getBlockByNumber", ["latest", False]),
                ("eth_maxPriorityFeePerGas", []),
                ("eth_gasPrice", []),
            ])
            blk = res.get(0) or {}
            if isinstance(blk, dict) and blk.get("baseFeePerGas"):
                base = int(blk["baseFeePerGas"], 16)
            if 1 not in errors and res.get(1):
                priority = int(res[1], 16)
            if res.get(2):
                gp = int(res[2], 16)
        except Exception:  # noqa: BLE001
            pass
        if base is None and gp is None:
            blk = self._rpc("eth_getBlockByNumber", ["latest", False]) or {}
            base = int(blk["baseFeePerGas"], 16) if blk.get("baseFeePerGas") else None
            gp = int(self._rpc("eth_gasPrice", []) or "0x0", 16)
        if base is None:
            return None, gp, gp
        if priority is None or priority <= 0:
            if gp is None:
                try:
                    gp = int(self._rpc("eth_gasPrice", []) or "0x0", 16)
                except Exception:  # noqa: BLE001
                    gp = base + 1_000_000_000
            priority = max(1, gp - base)
        priority = max(priority, 1)
        return base, priority, base * 2 + priority

    def op_l1_fee(self, fallback_wei):
        if not self.spec.get("op_stack"):
            return 0
        try:
            dummy = "ab" * 110
            # bytes head: offset 32, length, data padded
            data = GET_L1_FEE_SELECTOR + _pad_uint(32) + _pad_uint(len(dummy) // 2) + dummy.ljust(64 * ((len(dummy) // 2 + 31) // 32), "0")[:64 * ((len(dummy) // 2 + 31) // 32)]
            r = self._rpc("eth_call", [{"to": OP_STACK_ORACLE, "data": "0x" + data}, "latest"])
            if r and r not in ("0x", "0x0"):
                return int(int(r, 16) * 1.25)
        except Exception:  # noqa: BLE001
            pass
        return int(fallback_wei)

    def wait_receipt(self, txid, timeout=None):
        timeout = self.receipt_timeout if timeout is None else timeout
        deadline = time.time() + timeout
        delay = 0.4
        while time.time() < deadline:
            try:
                r = self._rpc("eth_getTransactionReceipt", [txid])
            except Exception:  # noqa: BLE001
                r = None
            if r:
                return r
            time.sleep(min(delay, max(0.0, deadline - time.time())))
            delay = min(delay * 1.6, 1.5)
        return None

    # ---------- signing / sending ----------
    def _sign(self, priv_hex, tx):
        signed = Account.sign_transaction(tx, "0x" + priv_hex)
        raw = signed.raw_transaction.hex()
        if not raw.startswith("0x"):
            raw = "0x" + raw
        return raw

    def _build_tx(self, priv_hex, addr, nonce, base, priority, max_fee, gas, to, value=0, data=b""):
        if base is None:
            return {
                "nonce": nonce, "gasPrice": max_fee, "gas": gas, "to": to_checksum_address(to),
                "value": value, "data": data, "chainId": self.chain_id,
            }
        return {
            "type": 2, "chainId": self.chain_id, "nonce": nonce,
            "maxFeePerGas": max_fee, "maxPriorityFeePerGas": priority,
            "gas": gas, "to": to_checksum_address(to), "value": value, "data": data,
        }


def _fmt(results, chain_name):
    return results


def check_and_sweep(chain, priv_hex, dest, cfg, chain_cfg, dry_run=False):
    """Check one EVM address on one chain and sweep if live. Returns list[SweepResult]."""
    addr = to_checksum_address(Account.from_key("0x" + priv_hex).address)
    results = []
    native_sym = chain.spec.get("native_symbol", chain.name.upper())
    try:
        native, tok_balances = chain.get_balances(addr, include_tokens=bool(cfg.get("sweep_tokens", True)))
    except Exception as e:  # noqa: BLE001
        return [SweepResult(chain.name, "native", native_sym, 18, addr, 0, STATUS_ERROR, detail="balance check failed: %s" % str(e)[:200])]

    if native == 0 and not tok_balances:
        return []

    for sym, token, bal in tok_balances:
        dec = chain.token_decimals(token)
        results.append(SweepResult(chain.name, token, sym, dec, addr, bal, STATUS_PENDING, detail="token holdings"))
    if native > 0:
        results.append(SweepResult(chain.name, "native", native_sym, 18, addr, native, STATUS_PENDING, detail="native holdings"))

    if dry_run:
        for r in results:
            r.status = STATUS_DRY_RUN
        return results

    try:
        code = chain.get_code(addr)
    except Exception as e:  # noqa: BLE001
        code = "0x"
    if code not in ("0x", "0x0", "", None):
        for r in results:
            r.status = STATUS_UNSWEEPABLE
            r.detail = "account has code (contract or EIP-7702 delegation)"
        return results

    try:
        base, priority, max_fee = chain.get_fees()
        l1_fee = chain.op_l1_fee(cfg.get("op_stack_l1_fee_fallback_wei", 20_000_000_000_000))
        nonce = int(chain._rpc("eth_getTransactionCount", [addr, "pending"]), 16)
    except Exception as e:  # noqa: BLE001
        for r in results:
            r.status = STATUS_ERROR
            r.detail = "fee/nonce fetch failed: %s" % str(e)[:200]
        return results

    buffer = float(cfg.get("gas_buffer", 1.15))
    native_left = native
    hold_native = False

    # 1) ERC20 transfers first, if native can pay for them
    if cfg.get("sweep_tokens", True):
        for r in results:
            if r.asset == "native":
                continue
            data = erc20_transfer_data(dest, r.amount_raw)
            try:
                gas_est = int(chain._rpc("eth_estimateGas", [{"from": addr, "to": r.asset, "data": data}]), 16)
            except Exception as e:  # noqa: BLE001
                # Do not blindly send a token transfer that cannot be estimated (blacklist/honeypot):
                # a revert would only burn gas. Leave it pending for a later recheck.
                r.status = STATUS_PENDING
                r.detail = "gas estimation failed: %s" % str(e)[:160]
                continue
            gas = int(max(gas_est, 50_000) * buffer)
            cost = gas * max_fee + l1_fee
            if native_left < cost:
                r.status = STATUS_PENDING
                r.detail = "insufficient native balance for token transfer fee (need %d wei, have %d)" % (cost, native_left)
                continue
            tx = chain._build_tx(priv_hex, addr, nonce, base, priority, max_fee, gas, r.asset, 0, bytes.fromhex(data[2:]))
            sent = False
            try:
                raw = chain._sign(priv_hex, tx)
                txid = chain._send_raw(raw)
                if not isinstance(txid, str) or not txid.startswith("0x"):
                    raise RuntimeError("unexpected send result: %r" % (txid,))
                sent = True
                r.txid = txid
                rcpt = chain.wait_receipt(txid)
                if rcpt is None:
                    r.status = STATUS_PENDING
                    r.detail = "broadcast sent, receipt not yet seen"
                    nonce += 1
                    continue
                ok = int(rcpt.get("status", "0x1"), 16) == 1
                nonce += 1
                if ok:
                    # Some tokens return false instead of reverting. Trust the receipt only if the
                    # source balance is actually gone (or verification is unavailable after retries).
                    left_tok = None
                    for _ in range(3):
                        try:
                            left_tok = chain.get_token_balance(addr, r.asset)
                            break
                        except Exception:  # noqa: BLE001
                            time.sleep(0.6)
                    if left_tok is not None and left_tok > 0:
                        r.status = STATUS_PENDING
                        r.detail = ("tx %s confirmed but source still holds %d raw units "
                                    "(token returned false or partial transfer); will retry" % (txid[:18], left_tok))
                    else:
                        r.status = STATUS_SWEPT
                        r.detail = "ERC20 swept" if left_tok is not None else "ERC20 swept (receipt ok, balance verification unavailable)"
                else:
                    r.status = STATUS_ERROR
                    r.detail = "token transfer tx reverted"
                try:
                    native_left = chain.get_native(addr)
                except Exception:  # noqa: BLE001
                    if not ok:
                        native_left = max(0, native_left - cost)
            except Exception as e:  # noqa: BLE001
                r.status = STATUS_ERROR
                r.detail = "token sweep failed: %s" % str(e)[:250]
                if sent:
                    hold_native = True
                else:
                    # Broadcast outcome is ambiguous (e.g. relay timeout): ask the chain whether the
                    # nonce was consumed. If not, keep the nonce free but do not risk replacing a tx
                    # that may still be in flight by immediately sending the native sweep.
                    try:
                        pend = int(chain._rpc("eth_getTransactionCount", [addr, "pending"]), 16)
                    except Exception:  # noqa: BLE001
                        pend = nonce
                    if pend > nonce:
                        nonce = pend
                    else:
                        hold_native = True
                try:
                    native_left = chain.get_native(addr)
                except Exception:  # noqa: BLE001
                    pass

    # 2) native sweep - only if no token result is left unswept (otherwise the native balance
    #    is the only gas the leaked account has and must be kept for the next token attempt).
    native_res = next((r for r in results if r.asset == "native"), None)
    if native_res is not None:
        blocked = [r for r in results if r.asset != "native" and r.status != STATUS_SWEPT]
        if blocked or hold_native:
            native_res.status = STATUS_PENDING
            native_res.detail = "holding native balance until token sweep completes (%s)" % (
                ", ".join("%s:%s" % (r.symbol, r.status) for r in blocked) or "send outcome uncertain")
            return results
        try:
            native_left = chain.get_native(addr)
        except Exception:  # noqa: BLE001
            pass
        gas = int(chain.spec.get("native_gas", 21000))
        cost = gas * max_fee + l1_fee
        amount = native_left - cost
        if amount <= 0 or amount < int(cfg.get("min_sweep_wei", 0)):
            native_res.status = STATUS_PENDING
            native_res.detail = "balance %d <= gas cost %d" % (native_left, cost)
        else:
            tx = chain._build_tx(priv_hex, addr, nonce, base, priority, max_fee, gas, dest, amount, b"")
            try:
                raw = chain._sign(priv_hex, tx)
                txid = chain._send_raw(raw)
                if not isinstance(txid, str) or not txid.startswith("0x"):
                    raise RuntimeError("unexpected send result: %r" % (txid,))
                rcpt = chain.wait_receipt(txid)
                native_res.amount_raw = amount
                if rcpt is None:
                    native_res.status = STATUS_PENDING
                    native_res.txid = txid
                    native_res.detail = "broadcast sent, receipt not yet seen"
                elif int(rcpt.get("status", "0x1"), 16) == 1:
                    native_res.status = STATUS_SWEPT
                    native_res.txid = txid
                    native_res.detail = "native swept"
                else:
                    native_res.status = STATUS_ERROR
                    native_res.txid = txid
                    native_res.detail = "native tx reverted"
            except Exception as e:  # noqa: BLE001
                native_res.status = STATUS_ERROR
                native_res.detail = "native sweep failed: %s" % str(e)[:250]
    return results
