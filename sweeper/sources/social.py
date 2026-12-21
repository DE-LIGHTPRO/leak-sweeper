"""Shared helpers for short-form social sources (X, Farcaster, Lens, Bluesky, Mastodon).

People rarely label leaked key material: on social platforms a leak is often just
12 bare BIP39 words, a raw private key, or a WIF/base58 key. Every fetched post is
therefore passed through the real secret extractor (which validates the BIP39
checksum and key formats) in addition to the keyword heuristic.
"""

import re

from ..extract import extract

MAX_SEEN = 30000

INTEREST = re.compile(
    r"(?i)(private[\s_\-]?key|priv[\s_\-]?key|privkey|mnemonic|seed[\s_\-]?phrase|seed[\s_\-]?words|"
    r"secret[\s_\-]?(key|phrase)|secret\s+recovery|keypair|0x[a-fA-F0-9]{64}|"
    r"\b[5KL][1-9A-HJ-NP-Za-km-z]{50,51}\b|\b(12|24)\s*words?\b|"
    r"wallet\s+(leak|dump|seed|recovery|mnemonic)|leaked\s+(key|wallet|seed|mnemonic))")

# Queries used on every social platform. They deliberately include wording people use
# when posting a wallet without calling it a "seed phrase".
DEFAULT_QUERIES = [
    '"private key"',
    '"private keys"',
    '"seed phrase"',
    "mnemonic",
    '"recovery phrase"',
    '"12 words"',
    '"12-word"',
    '"secret phrase"',
    '"secret recovery phrase"',
    '"mnemonic phrase"',
    '"wallet leaked"',
    '"private key" leaked',
]


def looks_relevant(text):
    """True if a post mentions key material OR actually contains an extractable secret."""
    if not text:
        return False
    if INTEREST.search(text):
        return True
    return bool(extract(text))


def trim_seen(seen, max_seen=MAX_SEEN):
    if len(seen) > max_seen:
        keep = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:max_seen]
        return dict(keep)
    return seen
