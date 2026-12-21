import hashlib
import html
import re
from dataclasses import dataclass
from typing import List

import base58
from mnemonic import Mnemonic
from nacl.signing import SigningKey

SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141

_MNEMONIC = Mnemonic("english")
_WORDLIST = set(_MNEMONIC.wordlist)
_WORD_RE = re.compile(r"[A-Za-z]+")
_HEX_0X_RE = re.compile(r"(?<![0-9a-fA-F])0[xX]([0-9a-fA-F]{64})(?![0-9a-fA-F])")
_HEX_RE = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{64})(?![0-9a-fA-F])")
_B58_RE = re.compile(r"(?<![1-9A-HJ-NP-Za-km-z])[1-9A-HJ-NP-Za-km-z]{50,92}(?![1-9A-HJ-NP-Za-km-z])")
_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.S | re.I)
# A random 64-hex string (tx hash, merkle root, SHA-256) is only treated as a
# private key when nearby wording suggests key material, or the whole document
# is tiny (e.g. someone dropped a bare key in the inbox).
_KEY_CTX_RE = re.compile(
    r"(?i)(priv(?:ate)?[\s_\-]?key|privkey|secret[\s_\-]?key|secretkey|signing[\s_\-]?key|"
    r"wallet[\s_\-]?key|deployer[\s_\-]?key|owner[\s_\-]?key|signer|seed[\s_\-]?phrase|mnemonic|"
    r"\"key\"\s*:|\bkey\b\s*[:=])"
)
_CTX_BEFORE = 140
_CTX_AFTER = 90
_HEX64_ANY_RE = re.compile(r"0[xX][0-9a-fA-F]{64}|(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_WORD_ANY_RE = re.compile(r"[A-Za-z]+")


def _is_bare_key_text(text):
    """True when a short document is essentially just a hex key (e.g. pasted into inbox)."""
    stripped = text.strip()
    if len(stripped) > 120:
        return False
    remainder = _HEX64_ANY_RE.sub(" ", stripped)
    return len(_WORD_ANY_RE.findall(remainder)) <= 3


@dataclass(frozen=True)
class Secret:
    kind: str          # privkey | mnemonic | solana_secret | wif
    secret: str        # normalised secret material (in memory only)

    def fingerprint(self) -> str:
        return fingerprint(self.kind, self.secret)


def fingerprint(kind, secret):
    return hashlib.sha256((kind + "\x00" + secret).encode()).hexdigest()


def html_to_text(body):
    if not body:
        return ""
    s = _SCRIPT_RE.sub(" ", body)
    s = _TAG_RE.sub(" ", s)
    s = html.unescape(s)
    return re.sub(r"[ \t]+", " ", s)


def _valid_privkey(h):
    try:
        k = int(h, 16)
    except ValueError:
        return False
    return 0 < k < SECP256K1_N


def _extract_mnemonics(text, limit=40):
    out = []
    run, run_end = [], None
    max_gap = 24

    def flush():
        nonlocal run, run_end
        run_end = None
        if len(run) >= 12:
            n = len(run)
            found = []
            for L in (24, 21, 18, 15, 12):
                if n < L:
                    continue
                for i in range(0, n - L + 1):
                    phrase = " ".join(run[i:i + L])
                    if _MNEMONIC.check(phrase):
                        found.append((L, phrase))
                if found:
                    # Prefer longer phrases; still evaluate shorter windows for other phrases.
                    pass
            for _, p in found:
                out.append(p)
                if len(out) >= limit:
                    break
        run = []

    for m in _WORD_RE.finditer(text):
        w = m.group(0).lower()
        if w not in _WORDLIST:
            flush()
            continue
        if run_end is not None:
            gap = text[run_end:m.start()]
            # Any non-letter gap (whitespace, newlines, commas, quotes, markdown,
            # list numbers like "3.", bullets, emoji) is tolerated so people can post
            # a bare 12-word phrase as a numbered/bulleted list; a real word in the
            # gap means the BIP39 run ended and starts a new one.
            if len(gap) > max_gap or _WORD_RE.search(gap):
                flush()
        if len(run) >= 64:  # don't let a giant run grow unbounded
            flush()
        run.append(w)
        run_end = m.end()
    flush()
    # dedupe preserving order
    seen, ded = set(), []
    for p in out:
        if p not in seen:
            seen.add(p)
            ded.append(p)
    return ded[:limit]


def _extract_b58(text):
    sol, wif = [], []
    for m in _B58_RE.finditer(text):
        tok = m.group(0)
        # Solana keypair: 64 bytes = seed(32) || pubkey(32)
        try:
            raw = base58.b58decode(tok)
        except Exception:  # noqa: BLE001
            raw = None
        if raw is not None and len(raw) == 64:
            try:
                if bytes(SigningKey(raw[:32]).verify_key) == raw[32:]:
                    sol.append(tok)
                    continue
            except Exception:  # noqa: BLE001
                pass
        # Bitcoin WIF (compressed or uncompressed)
        try:
            rawc = base58.b58decode_check(tok)
        except Exception:  # noqa: BLE001
            rawc = None
        if rawc is not None and rawc[0] == 0x80 and len(rawc) in (33, 34):
            if len(rawc) == 34 and rawc[-1] != 0x01:
                continue
            wif.append(tok)
    return sol, wif


def extract(text, max_candidates=200):
    """Extract candidate secrets from arbitrary text. Never logs the secrets."""
    if not text:
        return []
    if len(text) > 2_000_000:
        text = text[:2_000_000]
    found = {}
    order = []
    bare = _is_bare_key_text(text)

    def add(kind, secret):
        if len(found) >= max_candidates:
            return
        key = (kind, secret)
        if key in found:
            return
        found[key] = Secret(kind, secret)
        order.append(key)

    def has_key_context(start, end):
        if bare:
            return True
        ctx = text[max(0, start - _CTX_BEFORE): min(len(text), end + _CTX_AFTER)]
        return _KEY_CTX_RE.search(ctx) is not None

    for rx in (_HEX_0X_RE, _HEX_RE):
        for m in rx.finditer(text):
            h = m.group(1).lower()
            if _valid_privkey(h) and has_key_context(m.start(), m.end()):
                add("privkey", h)
                if len(found) >= max_candidates:
                    break
        if len(found) >= max_candidates:
            break

    if len(found) < max_candidates:
        for p in _extract_mnemonics(text):
            add("mnemonic", p)
            if len(found) >= max_candidates:
                break

    if len(found) < max_candidates:
        sol, wif = _extract_b58(text)
        for s in sol:
            add("solana_secret", s)
            if len(found) >= max_candidates:
                break
        for w in wif:
            add("wif", w)
            if len(found) >= max_candidates:
                break

    return [found[k] for k in order]
