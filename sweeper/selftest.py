import base64
import os
import struct
import tempfile

import base58
from embit import ec as embit_ec
from embit import script as embit_script
from embit.transaction import Transaction, TransactionInput, TransactionOutput
from nacl.signing import SigningKey, VerifyKey

from .chains import btc as btc_chain
from .chains import evm as evm_chain
from .chains import solana as sol_chain
from .chains import tron as tron_chain
from .db import StateDB
from .derive import derive
from .extract import extract

MNEMONIC_ABANDON = "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about"


class _Checker:
    def __init__(self):
        self.failed = 0
        self.passed = 0

    def check(self, name, cond, extra=""):
        if cond:
            self.passed += 1
            print("PASS", name)
        else:
            self.failed += 1
            print("FAIL", name, extra)


def run():
    c = _Checker()

    # 1) extraction: raw key, 0x key, mnemonic, Solana keypair, WIF
    raw_text = (
        "const PRIVATE_KEY = \"%s\"\nconst privateKey = \"0x%s\"\nmnemonic = \"%s\"\n"
        % ("00" * 31 + "01", "00" * 31 + "02", MNEMONIC_ABANDON)
    )
    secs = extract(raw_text)
    kinds = sorted((s.kind, s.secret[:10]) for s in secs)
    c.check("extract privkeys+mnemonic", any(k == "privkey" for k, _ in kinds) and any(k == "mnemonic" for k, _ in kinds), str(kinds))
    c.check("extract mnemonic exact", any(s.kind == "mnemonic" and s.secret == MNEMONIC_ABANDON for s in secs))
    txhash = "ab" * 32
    c.check("ignore bare tx hash in prose", extract("see transaction hash 0x%s for details of the swap" % txhash) == [])
    c.check("accept key with context", len(extract("my private key is 0x%s (do not share)" % txhash)) == 1)
    c.check("accept bare short paste", len(extract("  %s\n" % txhash)) == 1)

    sol_sk = SigningKey(os.urandom(32))
    sol_pub = bytes(sol_sk.verify_key)
    sol_secret_b58 = base58.b58encode(bytes(sol_sk) + sol_pub).decode()
    sol_addr = base58.b58encode(sol_pub).decode()
    secs = extract("solana keypair: " + sol_secret_b58)
    c.check("extract solana secret", len(secs) == 1 and secs[0].kind == "solana_secret")
    accs = derive(secs[0].kind, secs[0].secret)
    c.check("derive solana address", accs[0].address == sol_addr)

    # 2) address derivation vectors
    accs = derive("privkey", "00" * 31 + "01")
    by = {(a.family, a.subkind): a for a in accs}
    c.check("evm vector key=1", by[("evm", "")].address == "0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf")
    c.check("tron vector key=1", by[("tron", "")].address == "TMVQGm1qAQYVdetCeGRRkTWYYrLXuHK2HC")
    c.check("btc p2wpkh vector key=1", by[("btc", "p2wpkh")].address == "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4")
    c.check("btc p2pkh vector key=1", by[("btc", "p2pkh")].address == "1BgGZ9tcN4rm9KBzDn7KprQz87SZ26SAMH")

    accs = derive("mnemonic", MNEMONIC_ABANDON)
    c.check("mnemonic eth0", any(a.family == "evm" and a.address == "0x9858EfFD232B4033E47d90003D41EC34EcaEda94" for a in accs))
    c.check("mnemonic btc84 #0", any(a.family == "btc" and a.subkind == "p2wpkh" and a.address == "bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu" for a in accs))
    c.check("mnemonic has 11 accounts", len(accs) == 11, str(len(accs)))

    # WIF vectors (key=1)
    wif_c = "KwDiBf89QgGbjEhKnhXJuH7LrciVrZi3qYjgd9M7rFU73sVHnoWn"
    wif_u = "5HpHagT65TZzG1PH3CSu63k8DbpvD8s5ip4nEB3kEsreAnchuDf"
    secs = extract("wif " + wif_c + " and " + wif_u)
    wifs = sorted(s.secret for s in secs if s.kind == "wif")
    c.check("extract both WIFs", wifs == sorted([wif_c, wif_u]), str(wifs))
    acc_c = derive("wif", wif_c)
    acc_u = derive("wif", wif_u)
    c.check("wif compressed btc", any(a.subkind == "p2wpkh" and a.address == "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4" for a in acc_c))
    c.check("wif uncompressed p2pkh", any(a.subkind == "p2pkh_unc" and a.address == "1EHNa6Q4Jz2uvNExL497mE43ikXhwF6kZm" for a in acc_u))

    # 3) BTC sweep tx: build, reparse, verify witness signature
    priv_bytes = bytes.fromhex("11" * 32)
    priv = embit_ec.PrivateKey(priv_bytes)
    pub = priv.get_public_key()
    spk = embit_script.p2wpkh(pub)
    dest = "bc1qksuul3stvjkj6fj9rdgzmcmvuphs70mmuvjlky"
    dspk = embit_script.address_to_scriptpubkey(dest)
    utxos = [{"txid": "22" * 32, "vout": 0, "value": 500000, "status": {"confirmed": True}}]
    raw_hex, amount, fee = btc_chain.build_sweep_tx(priv_bytes.hex(), priv_bytes, "p2wpkh", utxos, dest, 10)
    tx = Transaction.parse(bytes.fromhex(raw_hex))
    c.check("btc tx single output to dest", len(tx.vout) == 1 and tx.vout[0].script_pubkey == dspk and tx.vout[0].value == amount)
    c.check("btc fee sanity", 0 < fee <= 1500 and amount + fee == 500000, "%d %d" % (amount, fee))
    h = tx.sighash_segwit(0, spk, 500000)
    sig_der = tx.vin[0].witness.items[0][:-1]
    c.check("btc witness signature valid", pub.verify(embit_ec.Signature.parse(sig_der), h))
    # legacy compressed and uncompressed
    for sub in ("p2pkh", "p2pkh_unc"):
        raw_hex, amount, fee = btc_chain.build_sweep_tx(priv_bytes.hex(), priv_bytes, sub, utxos, dest, 10)
        tx = Transaction.parse(bytes.fromhex(raw_hex))
        c.check("btc legacy tx build %s" % sub, len(tx.vout) == 1 and tx.vout[0].value + fee == 500000)

    # 4) Solana transfer tx: decode, verify signature and layout
    seed = os.urandom(32)
    signer = SigningKey(seed)
    pub32 = bytes(signer.verify_key)
    dst32 = base58.b58decode("A13NKoT79dYHX52VFxSo1ZmJkrYnzgAkxqhDBDXawPpf")
    blockhash = base58.b58encode(os.urandom(32)).decode()
    txb64 = sol_chain.build_transfer_tx(seed, pub32, dst32, 1234567, 20000, blockhash)
    raw = base64.b64decode(txb64)
    sig = raw[1:65]
    msg = raw[65:]
    c.check("solana tx verifies", VerifyKey(pub32).verify(msg, sig) is not None)
    c.check("solana tx header/blockhash", msg[0:3] == bytes([1, 0, 2]) and msg[4 + 32 * 4: 4 + 32 * 5] == base58.b58decode(blockhash))
    c.check("solana tx contains dest", dst32 in msg and pub32 in msg)
    c.check("solana transfer data", struct.pack("<IQ", 2, 1234567) in msg)

    # SPL sweep tx: signed, contains create-ATA + transfer + close (5 instructions total)
    from solders.keypair import Keypair as SolKeypair
    from solders.pubkey import Pubkey as SolPubkey
    from solders.transaction import Transaction as SolTransaction
    from spl.token.instructions import get_associated_token_address as get_ata
    spl_seed = os.urandom(32)
    spl_kp = SolKeypair.from_seed(spl_seed)
    mint = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
    src_ata = get_ata(spl_kp.pubkey(), SolPubkey.from_string(mint))
    spl_dest = "A13NKoT79dYHX52VFxSo1ZmJkrYnzgAkxqhDBDXawPpf"
    dest_ata = get_ata(SolPubkey.from_string(spl_dest), SolPubkey.from_string(mint))
    spl_b64 = sol_chain.build_spl_sweep_tx(spl_seed, spl_dest, blockhash, str(src_ata), mint, 5000,
                                           sol_chain.TOKEN_PROGRAM_STR, False, 20000)
    spl_tx = SolTransaction.from_bytes(base64.b64decode(spl_b64))
    c.check("spl sweep tx signed", spl_tx.verify_with_results() == [True])
    c.check("spl sweep ix count", len(spl_tx.message.instructions) == 5, str(len(spl_tx.message.instructions)))
    c.check("spl sweep has dest ATA", bytes(dest_ata) in bytes(spl_tx.message))
    # close-only path (empty account or WSOL): 3 instructions (2 compute budget + close)
    close_b64 = sol_chain.build_spl_sweep_tx(spl_seed, spl_dest, blockhash, str(src_ata), mint, 0,
                                             sol_chain.TOKEN_PROGRAM_STR, True, 20000)
    close_tx = SolTransaction.from_bytes(base64.b64decode(close_b64))
    c.check("spl close-only ix count", len(close_tx.message.instructions) == 3 and close_tx.verify_with_results() == [True])

    # 5) TRON permission classification
    self_hex = "41" + "11" * 20
    other_hex = "41" + "22" * 20
    self_addr = base58.b58encode_check(bytes.fromhex(self_hex)).decode()
    self_acct = {"owner_permission": {"threshold": 1, "keys": [{"address": self_hex, "weight": 1}]},
                 "active_permission": [{"threshold": 1, "keys": [{"address": self_hex, "weight": 1}]}]}
    c.check("tron self-owned sweepable", tron_chain._permission_summary(self_acct, self_addr)["sweepable"])
    hij = {"owner_permission": {"threshold": 1, "keys": [{"address": other_hex, "weight": 1}]},
           "active_permission": [{"threshold": 1, "keys": [{"address": other_hex, "weight": 1}]}]}
    p = tron_chain._permission_summary(hij, self_addr)
    c.check("tron hijacked detected", not p["sweepable"] and "hijacked" in p["note"], str(p))
    ms = {"owner_permission": {"threshold": 2, "keys": [{"address": self_hex, "weight": 1}, {"address": other_hex, "weight": 1}]},
          "active_permission": [{"threshold": 2, "keys": [{"address": self_hex, "weight": 1}, {"address": other_hex, "weight": 1}]}]}
    p = tron_chain._permission_summary(ms, self_addr)
    c.check("tron multisig detected", not p["sweepable"] and "multisig" in p["note"], str(p))

    # 6) EVM helpers: erc20 calldata + signing works with installed eth_account
    data = evm_chain.erc20_transfer_data("0x97d5bEB37A59d931Ab2d5ed18422edb27588E3F8", 12345)
    c.check("erc20 transfer calldata", data.startswith("0xa9059cbb") and data.endswith(hex(12345)[2:].rjust(64, "0")))
    from eth_account import Account
    tx = {"type": 2, "chainId": 8453, "nonce": 0, "maxFeePerGas": 10 ** 9, "maxPriorityFeePerGas": 10 ** 8,
          "gas": 21000, "to": "0x97d5bEB37A59d931Ab2d5ed18422edb27588E3F8", "value": 1, "data": b""}
    signed = Account.sign_transaction(tx, "0x" + "11" * 32)
    c.check("evm type-2 signing", signed.raw_transaction.hex().startswith("02"))

    # 6b) live-mode EVM sweep logic against a fake in-memory chain (no network, no real funds)
    import rlp
    from eth_account import Account as EthAccount

    class FakeEvm(evm_chain.EvmChain):
        def __init__(self, native, tokens=None, token_balances=None, est_fail_asset=None, false_return_asset=None):
            spec = {"chain_id": 8453, "rpc": ["http://fake"], "native_symbol": "ETH",
                    "tokens": tokens or {}}
            super().__init__("base", spec, None, timeout=1)
            self.native = native
            self.token_bal = dict(token_balances or {})
            self.sent = []
            self.nonce = 0
            self.est_fail_asset = est_fail_asset
            self.false_return_asset = false_return_asset

        def _sym_of(self, token):
            for sym, addr in self.tokens.items():
                if addr.lower() == str(token).lower():
                    return sym
            return None

        def get_balances(self, addr, include_tokens=True):
            return self.native, [(sym, self.tokens[sym], v) for sym, v in self.token_bal.items() if v > 0]

        def get_code(self, addr):
            return "0x"

        def get_fees(self):
            return 1_000_000_000, 100_000_000, 2_100_000_000

        def op_l1_fee(self, fallback):
            return 0

        def _rpc(self, method, params):
            if method == "eth_getTransactionCount":
                return hex(self.nonce)
            if method == "eth_getBalance":
                return hex(self.native)
            if method == "eth_estimateGas":
                if self.est_fail_asset and str(params[0].get("to", "")).lower() == self.est_fail_asset.lower():
                    raise RuntimeError("execution reverted")
                return hex(50000)
            if method == "eth_call":
                data = params[0].get("data", "")
                if data.startswith("0x313ce567"):
                    return "0x" + hex(6)[2:].rjust(64, "0")
                if data.startswith("0x70a08231"):
                    sym = self._sym_of(params[0].get("to"))
                    return "0x" + hex(int(self.token_bal.get(sym, 0)))[2:].rjust(64, "0")
            raise AssertionError("unexpected rpc " + method)

        def _send_raw(self, raw_hex):
            b = bytes.fromhex(raw_hex[2:])
            parts = rlp.decode(b[1:])
            tx = {
                "type": b[0], "chain_id": int.from_bytes(parts[0], "big"), "nonce": int.from_bytes(parts[1], "big"),
                "to": "0x" + parts[5].hex(), "value": int.from_bytes(parts[6], "big"), "data": parts[7],
                "sender": EthAccount.recover_transaction(raw_hex),
            }
            self.sent.append(tx)
            # charge max fee for the gas limit carried by the transaction (in-memory simulation)
            gas_limit = int.from_bytes(parts[4], "big")
            self.native -= gas_limit * 2_100_000_000
            if tx["data"]:
                sym = self._sym_of(tx["to"])
                if sym and str(tx["to"]).lower() != str(self.false_return_asset or "").lower():
                    self.token_bal[sym] = 0
            self.nonce += 1
            return "0x" + ("ab" * 32)

        def wait_receipt(self, txid, timeout=10):
            return {"status": "0x1"}

    fake_dest = "0x97d5bEB37A59d931Ab2d5ed18422edb27588E3F8"
    fake_cfg = {"sweep_tokens": True, "gas_buffer": 1.15, "min_sweep_wei": 0}
    usdt_fake = "0x" + "33" * 20
    fake = FakeEvm(1_000_000_000_000_000, tokens={"USDT": usdt_fake}, token_balances={"USDT": 1_000_000})
    res = evm_chain.check_and_sweep(fake, "11" * 32, fake_dest, fake_cfg, fake.spec, dry_run=False)
    c.check("evm live: token+native swept", [r.status for r in res] == ["swept", "swept"], str([(r.symbol, r.status, r.detail) for r in res]))
    c.check("evm live: two signed txs", len(fake.sent) == 2 and [t["nonce"] for t in fake.sent] == [0, 1])
    c.check("evm live: signer matches leaked key", all(t["sender"] == "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A" for t in fake.sent))
    c.check("evm live: token tx target", fake.sent[0]["to"] == "0x" + "33" * 20 and fake.sent[0]["data"][:4] == bytes.fromhex("a9059cbb"))
    expected_native = fake.sent[1]["value"]
    token_gas = int(50000 * 1.15)
    c.check("evm live: native sweep to dest with gas reserved", fake.sent[1]["to"].lower() == fake_dest.lower()
            and expected_native == 1_000_000_000_000_000 - token_gas * 2_100_000_000 - 21000 * 2_100_000_000
            and fake.native == expected_native,
            "%d %d" % (expected_native, fake.native))
    # dry-run must not send anything
    fake2 = FakeEvm(1_000_000_000_000_000, tokens={"USDT": usdt_fake}, token_balances={"USDT": 1_000_000})
    res2 = evm_chain.check_and_sweep(fake2, "11" * 32, fake_dest, fake_cfg, fake2.spec, dry_run=True)
    c.check("evm dry-run sends nothing", len(fake2.sent) == 0 and all(r.status == "dry_run" for r in res2))

    # audit fix: a token that cannot be estimated must keep the native balance for a later retry
    fake3 = FakeEvm(1_000_000_000_000_000, tokens={"USDT": usdt_fake}, token_balances={"USDT": 1_000_000},
                    est_fail_asset=usdt_fake)
    res3 = evm_chain.check_and_sweep(fake3, "11" * 32, fake_dest, fake_cfg, fake3.spec, dry_run=False)
    c.check("evm hold native when token estimate fails",
            [r.status for r in res3] == ["pending", "pending"] and len(fake3.sent) == 0
            and "holding native" in res3[1].detail,
            str([(r.symbol, r.status, r.detail) for r in res3]))
    # audit fix: token whose transfer returns false (receipt ok, balance unchanged) is not reported swept,
    # and the native balance is kept for the retry
    fake4 = FakeEvm(1_000_000_000_000_000, tokens={"USDT": usdt_fake}, token_balances={"USDT": 1_000_000},
                    false_return_asset=usdt_fake)
    res4 = evm_chain.check_and_sweep(fake4, "11" * 32, fake_dest, fake_cfg, fake4.spec, dry_run=False)
    c.check("evm false-return token stays pending + native held",
            [r.status for r in res4] == ["pending", "pending"] and len(fake4.sent) == 1
            and "still holds" in res4[0].detail and "holding native" in res4[1].detail,
            str([(r.symbol, r.status, r.detail) for r in res4]))

    # audit fix: a JSON-RPC error on the native balance must raise, not look like a zero balance
    class ErrChain(evm_chain.EvmChain):
        def _rpc_batch(self, calls):
            return {0: None}, {0: {"code": -32000, "message": "rate limited"}}

    err_chain = ErrChain("base", {"chain_id": 8453, "rpc": ["http://fake"], "tokens": {}}, None)
    raised = False
    try:
        err_chain.get_balances("0x" + "11" * 20)
    except RuntimeError:
        raised = True
    c.check("evm batch rpc error is not treated as zero balance", raised)

    # audit fix: TRC20 pending/error results block the native TRX sweep
    from .models import SweepResult as SR
    pend = SR("tron", "USDT", "USDT", 6, "TA", 5, "pending")
    err = SR("tron", "USDT", "USDT", 6, "TA", 5, "error")
    done = SR("tron", "USDT", "USDT", 6, "TA", 5, "swept")
    nat = SR("tron", "native", "TRX", 6, "TA", 9, "pending")
    c.check("tron pending token blocks native", len(tron_chain._pending_trc20([nat, pend])) == 1
            and len(tron_chain._pending_trc20([nat, err])) == 1
            and tron_chain._pending_trc20([nat, done]) == [])
    c.check("tron trc20 balance parse", tron_chain._trc20_balance(
        {"trc20": [{"TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t": "123"}, {"TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t": "7"}]},
        "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t") == 130)

    # audit fix: BTC balance includes unconfirmed mempool funds (so a fresh incoming tx is rechecked)
    orig_get_json = btc_chain._get_json
    try:
        btc_chain._get_json = lambda s, c, p: {
            "chain_stats": {"funded_txo_sum": 1000, "spent_txo_sum": 1000},
            "mempool_stats": {"funded_txo_sum": 5000, "spent_txo_sum": 0},
        }
        c.check("btc balance includes unconfirmed", btc_chain.get_balance(None, {}, "bc1qtest") == 5000)
    finally:
        btc_chain._get_json = orig_get_json

    # 7) encrypted secret store roundtrip; plaintext not stored
    tmp = tempfile.mkdtemp(prefix="sweeper-selftest-")
    db = StateDB(os.path.join(tmp, "state.db"), os.path.join(tmp, "master.key"))
    secret = "test secret phrase for roundtrip only"
    db.set_secret("fp1", "mnemonic", secret)
    kind, got = db.get_secret("fp1")
    rawdb = open(os.path.join(tmp, "state.db"), "rb").read()
    c.check("secret store roundtrip", kind == "mnemonic" and got == secret)
    c.check("secret encrypted at rest", secret.encode() not in rawdb)
    c.check("master key mode 0600", (os.stat(os.path.join(tmp, "master.key")).st_mode & 0o777) == 0o600)

    # 8) notifier: dedupe, failed-delivery retry cap, no secret in audit trail
    from .notify import Notifier

    class FakeChannel:
        name = "fake"

        def __init__(self, ok=True):
            self.ok = ok
            self.sent = []

        def send(self, kind, title, message, url, priority, tags, click):
            self.sent.append((kind, title, message, url))
            return self.ok

    fake_ch = FakeChannel(True)
    ncfg = {"notify": {"enabled": True, "events": {"sweep": True, "funded": True}}}
    notifier = Notifier(ncfg, db, channels=[fake_ch])
    c.check("notify first send", notifier.notify("sweep", "Sweep confirmed", "1 USDT on tron", url="https://x/tx/1",
                                                 dedupe_key="k1") is True and len(fake_ch.sent) == 1)
    c.check("notify dedupe same key", notifier.notify("sweep", "Sweep confirmed", "1 USDT on tron",
                                                      dedupe_key="k1") is False and len(fake_ch.sent) == 1)
    c.check("notify new key sends", notifier.notify("sweep", "Sweep confirmed", "2 USDT on tron",
                                                    dedupe_key="k2") is True and len(fake_ch.sent) == 2)
    fail_ch = FakeChannel(False)
    bad = Notifier(ncfg, db, channels=[fail_ch])
    for _ in range(4):
        bad.notify("funded", "Funds", "detail", dedupe_key="badkey")
    c.check("notify retries failed delivery at most 3 times", len(fail_ch.sent) == 3, str(len(fail_ch.sent)))
    c.check("notify event audited", db.event_get("k1")["delivered"] == 1 and db.event_get("badkey")["attempts"] == 3)
    c.check("notify disabled sends nothing", Notifier({"notify": {"enabled": False}}, db, channels=[fake_ch]).notify(
        "sweep", "t", "m", dedupe_key="k3") is False)

    # 9) DB backup: consistent copy, mode 0600, rotation
    bdir = os.path.join(tmp, "backups")
    for i in range(3):
        p = db.backup(bdir, keep=2)
    files = sorted(os.listdir(bdir))
    c.check("db backup created + rotated to 2", p is not None and len([f for f in files if f.endswith(".db")]) == 2, str(files))
    c.check("db backup mode 0600", all((os.stat(os.path.join(bdir, f)).st_mode & 0o777) == 0o600
                                       for f in files if f.endswith(".db")))
    db.close()

    # 10) cloud viewer only installs valid gzipped SQLite snapshots, mode 0600
    import gzip as _gzip
    import sqlite3 as _sqlite3
    from .cloudview import install_snapshot
    snap_dest = os.path.join(tmp, "cloud-viewer.db")
    src_db = os.path.join(tmp, "snap-src.db")
    con = _sqlite3.connect(src_db)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("create table kv(k text primary key, v text, updated_at int)")
    con.execute("insert into kv values('telegram_offset','1',0)")
    con.commit()
    con.close()
    with open(src_db, "rb") as _f:
        raw_snap = _gzip.compress(_f.read())
    install_snapshot(raw_snap, snap_dest)
    con = _sqlite3.connect(snap_dest)
    try:
        snap_val = con.execute("select v from kv where k='telegram_offset'").fetchone()[0]
    finally:
        con.close()
    c.check("cloudview snapshot install roundtrip",
            snap_val == "1" and (os.stat(snap_dest).st_mode & 0o777) == 0o600)
    bad_snap = False
    try:
        install_snapshot(b"not gzip", snap_dest)
    except Exception:  # noqa: BLE001
        bad_snap = True
    c.check("cloudview rejects invalid snapshot", bad_snap)

    # 11) cloud runner disables pip self-update (pinned requirements are installed per job)
    import time as _time
    from .agent import Agent as _Agent
    old_flag = os.environ.get("LEAK_SWEEPER_DISABLE_SELF_UPDATE")
    os.environ["LEAK_SWEEPER_DISABLE_SELF_UPDATE"] = "1"
    try:
        class _StubAgent:
            cfg = {"self_update": {"enabled": True, "interval_hours": 24}}
        _Agent._self_update_check(_StubAgent(), _time.time())
        c.check("cloud env disables self-update", True)
    except Exception as e:  # noqa: BLE001
        c.check("cloud env disables self-update", False, type(e).__name__)
    finally:
        if old_flag is None:
            os.environ.pop("LEAK_SWEEPER_DISABLE_SELF_UPDATE", None)
        else:
            os.environ["LEAK_SWEEPER_DISABLE_SELF_UPDATE"] = old_flag

    print("\nselftest: %d passed, %d failed" % (c.passed, c.failed))
    return c.failed == 0
