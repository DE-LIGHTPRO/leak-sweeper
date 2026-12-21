import base64
import hashlib
from dataclasses import dataclass
from typing import List

import base58
from bip_utils import (
    Bip39SeedGenerator,
    Bip44,
    Bip44Changes,
    Bip44Coins,
    Bip84,
    Bip84Coins,
)
from coincurve import PrivateKey
from eth_utils import keccak, to_checksum_address
from embit import ec as embit_ec
from embit import script as embit_script
from mnemonic import Mnemonic
from nacl.signing import SigningKey

SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_MNEMONIC = Mnemonic("english")


@dataclass
class Account:
    family: str        # evm | tron | btc | solana
    address: str
    key: str           # hex private key (evm/tron), hex key (btc), base58 secret (solana)
    subkind: str = ""  # btc: p2wpkh | p2pkh
    path: str = ""


def _norm_priv(secret):
    if isinstance(secret, (bytes, bytearray)):
        b = bytes(secret)
    else:
        h = secret[2:] if secret.startswith(("0x", "0X")) else secret
        b = bytes.fromhex(h)
    if len(b) != 32:
        raise ValueError("private key must be 32 bytes")
    k = int.from_bytes(b, "big")
    if not (0 < k < SECP256K1_N):
        raise ValueError("private key out of range")
    return b


def evm_address_from_priv(priv_bytes):
    pub = PrivateKey(priv_bytes).public_key.format(compressed=False)[1:]
    return to_checksum_address(keccak(pub)[-20:])


def tron_address_from_priv(priv_bytes):
    pub = PrivateKey(priv_bytes).public_key.format(compressed=False)[1:]
    payload = keccak(pub)[-20:]
    return base58.b58encode_check(b"\x41" + payload).decode()


def _embit_pub(priv_bytes):
    raw_pub = PrivateKey(priv_bytes).public_key.format(compressed=True)
    return embit_ec.PublicKey.parse(raw_pub)


def btc_p2wpkh(priv_bytes):
    pub = _embit_pub(priv_bytes)
    return embit_script.p2wpkh(pub).address()


def btc_p2pkh(priv_bytes):
    pub = _embit_pub(priv_bytes)
    return embit_script.p2pkh(pub).address()


def _btc_accounts(priv_bytes, path=""):
    h = priv_bytes.hex()
    return [
        Account("btc", btc_p2wpkh(priv_bytes), h, subkind="p2wpkh", path=path),
        Account("btc", btc_p2pkh(priv_bytes), h, subkind="p2pkh", path=path),
    ]


def _solana_account_from_seed(seed32, path=""):
    sk = SigningKey(seed32)
    pub = bytes(sk.verify_key)
    secret64 = seed32 + pub
    return Account(
        "solana",
        base58.b58encode(pub).decode(),
        base58.b58encode(secret64).decode(),
        path=path,
    )


def _from_mnemonic(phrase):
    phrase = " ".join(phrase.lower().split())
    if not _MNEMONIC.check(phrase):
        return []
    seed = Bip39SeedGenerator(phrase).Generate("")
    accounts = []
    # EVM: m/44'/60'/0'/0/0..2
    for i in range(3):
        node = (
            Bip44.FromSeed(seed, Bip44Coins.ETHEREUM)
            .Purpose().Coin().Account(0).Change(Bip44Changes.CHAIN_EXT).AddressIndex(i)
        )
        k = bytes(node.PrivateKey().Raw().ToBytes())
        accounts.append(Account("evm", evm_address_from_priv(k), k.hex(), path="m/44'/60'/0'/0/%d" % i))
    # TRON: m/44'/195'/0'/0/0..2
    for i in range(3):
        node = (
            Bip44.FromSeed(seed, Bip44Coins.TRON)
            .Purpose().Coin().Account(0).Change(Bip44Changes.CHAIN_EXT).AddressIndex(i)
        )
        k = bytes(node.PrivateKey().Raw().ToBytes())
        accounts.append(Account("tron", tron_address_from_priv(k), k.hex(), path="m/44'/195'/0'/0/%d" % i))
    # BTC BIP84 (native segwit) m/84'/0'/0'/0/0..2
    for i in range(3):
        node = (
            Bip84.FromSeed(seed, Bip84Coins.BITCOIN)
            .Purpose().Coin().Account(0).Change(Bip44Changes.CHAIN_EXT).AddressIndex(i)
        )
        k = bytes(node.PrivateKey().Raw().ToBytes())
        accounts.append(Account("btc", btc_p2wpkh(k), k.hex(), subkind="p2wpkh", path="m/84'/0'/0'/0/%d" % i))
    # BTC BIP44 legacy m/44'/0'/0'/0/0
    node = Bip44.FromSeed(seed, Bip44Coins.BITCOIN).DeriveDefaultPath()
    k = bytes(node.PrivateKey().Raw().ToBytes())
    accounts.append(Account("btc", btc_p2pkh(k), k.hex(), subkind="p2pkh", path="m/44'/0'/0'/0/0"))
    # Solana: m/44'/501'/0'/0' (Phantom / standard)
    node = Bip44.FromSeed(seed, Bip44Coins.SOLANA).DeriveDefaultPath()
    s = bytes(node.PrivateKey().Raw().ToBytes())
    accounts.append(_solana_account_from_seed(s, path="m/44'/501'/0'/0'"))
    return accounts


def _from_wif(wif):
    raw = base58.b58decode_check(wif)
    if raw[0] != 0x80 or len(raw) not in (33, 34):
        raise ValueError("bad WIF")
    compressed = (len(raw) == 34)
    k = _norm_priv(raw[1:33])
    accounts = [Account("evm", evm_address_from_priv(k), k.hex(), path="wif")]
    accounts.append(Account("tron", tron_address_from_priv(k), k.hex(), path="wif"))
    if compressed:
        accounts.extend(_btc_accounts(k, path="wif"))
    else:
        unc_pub = embit_ec.PublicKey.parse(PrivateKey(k).public_key.format(compressed=False))
        accounts.append(Account("btc", embit_script.p2pkh(unc_pub).address(), k.hex(),
                                subkind="p2pkh_unc", path="wif"))
    return accounts


def derive(kind, secret) -> List[Account]:
    """Return all chain accounts controlled by a secret. Raises ValueError if invalid."""
    if kind == "privkey":
        k = _norm_priv(secret)
        accounts = [Account("evm", evm_address_from_priv(k), k.hex())]
        accounts.append(Account("tron", tron_address_from_priv(k), k.hex()))
        accounts.extend(_btc_accounts(k))
        return accounts
    if kind == "mnemonic":
        return _from_mnemonic(secret)
    if kind == "solana_secret":
        raw = base58.b58decode(secret)
        if len(raw) != 64:
            raise ValueError("solana secret must be 64 bytes")
        seed, pub = raw[:32], raw[32:]
        if bytes(SigningKey(seed).verify_key) != pub:
            raise ValueError("solana secret seed/pubkey mismatch")
        return [Account("solana", base58.b58encode(pub).decode(), secret)]
    if kind == "wif":
        return _from_wif(secret)
    raise ValueError("unknown secret kind: %s" % kind)


def verify_addresses(accounts):
    """Sanity check helpers for tests / CLI (no network)."""
    out = []
    for a in accounts:
        out.append({"family": a.family, "address": a.address, "subkind": a.subkind, "path": a.path})
    return out
