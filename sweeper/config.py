import base64
import copy
import json
import os
from pathlib import Path

import base58
from eth_utils import is_address

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Chain settings. Tokens are well-known ERC20s; add/remove as needed.
EVM_CHAINS = {
    "ethereum": {
        "chain_id": 1,
        "native_symbol": "ETH",
        "rpc": ["https://ethereum-rpc.publicnode.com"],
        "private_rpc": ["https://rpc.flashbots.net"],
        "explorer_tx": "https://etherscan.io/tx/{txid}",
        "tokens": {
            "USDT": "0xdAC17F958D2ee523a2206206994597C13D831ec7",
            "USDC": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
            "DAI": "0x6B175474E89094C44Da98b954EedeAC495271d0F",
            "WETH": "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
            "WBTC": "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599",
        },
    },
    "bsc": {
        "chain_id": 56,
        "native_symbol": "BNB",
        "rpc": ["https://bsc-rpc.publicnode.com"],
        "explorer_tx": "https://bscscan.com/tx/{txid}",
        "tokens": {
            "USDT": "0x55d398326f99059fF775485246999027B3197955",
            "USDC": "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d",
            "WBNB": "0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c",
            "BTCB": "0x7130d2A12B9BCbFAe4f2634d864A1Ee1Ce3Ead9c",
            "FDUSD": "0xc5f0f7b66764F6ec8C8Dff7BA683102295E16409",
        },
    },
    "polygon": {
        "chain_id": 137,
        "native_symbol": "POL",
        "rpc": ["https://polygon-bor-rpc.publicnode.com"],
        "explorer_tx": "https://polygonscan.com/tx/{txid}",
        "tokens": {
            "USDT": "0xc2132D05D31c914a87C6611C10748AEb04B58e8F",
            "USDC": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
            "USDC.e": "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174",
            "WMATIC": "0x0d500B1d8E8eF31E21C99d1Db9A6444d3ADf1270",
            "WETH": "0x7ceB23fD6bC0adD59E62ac25578270cFf1b9f619",
        },
    },
    "arbitrum": {
        "chain_id": 42161,
        "native_symbol": "ETH",
        "rpc": ["https://arbitrum-one-rpc.publicnode.com"],
        "explorer_tx": "https://arbiscan.io/tx/{txid}",
        "tokens": {
            "USDT": "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9",
            "USDC": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
            "USDC.e": "0xFF970A61A04b1cA14834A43f5dE4533eBDDB5CC8",
            "WETH": "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1",
            "ARB": "0x912CE59144191C1204E64559FE8253a0e49E6548",
        },
    },
    "optimism": {
        "chain_id": 10,
        "native_symbol": "ETH",
        "rpc": ["https://optimism-rpc.publicnode.com"],
        "explorer_tx": "https://optimistic.etherscan.io/tx/{txid}",
        "op_stack": True,
        "tokens": {
            "USDT": "0x94b008aA00579c1307B0EF2c499aD98a8ce58e58",
            "USDC": "0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85",
            "USDC.e": "0x7F5c764cBc14f9669B88837ca1490cCa17c31607",
            "WETH": "0x4200000000000000000000000000000000000006",
            "OP": "0x4200000000000000000000000000000000000042",
        },
    },
    "base": {
        "chain_id": 8453,
        "native_symbol": "ETH",
        "rpc": ["https://base-rpc.publicnode.com"],
        "explorer_tx": "https://basescan.org/tx/{txid}",
        "op_stack": True,
        "tokens": {
            "USDC": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
            "WETH": "0x4200000000000000000000000000000000000006",
            "DAI": "0x50c5725949A6F0c72E6C4a641F24049A917DB0Cb",
            "cbBTC": "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf",
        },
    },
    "avalanche": {
        "chain_id": 43114,
        "native_symbol": "AVAX",
        "rpc": ["https://avalanche-c-chain-rpc.publicnode.com"],
        "explorer_tx": "https://snowtrace.io/tx/{txid}",
        "tokens": {
            "USDT": "0x9702230A8Ea53601f5cD2dc00fDBc13d4dF4A8c7",
            "USDC": "0xB97EF9Ef8734C71904D8002F8b6Bc66Dd9c48a6E",
            "WAVAX": "0xB31f66AA3C1e785363F0875A1B74E27b85FD66c7",
            "BTC.b": "0x152b9d0FdC40C096757F570A51E494bd4b943E50",
        },
    },
    "linea": {
        "chain_id": 59144,
        "native_symbol": "ETH",
        "rpc": ["https://linea-rpc.publicnode.com"],
        "explorer_tx": "https://lineascan.build/tx/{txid}",
        "tokens": {
            "USDC": "0x176211869cA2b568f2A7D4EE941E073a821EE1ff",
            "USDT": "0xA219439258ca9da29E9Cc4cE5596924745e12B93",
        },
    },
    "scroll": {
        "chain_id": 534352,
        "native_symbol": "ETH",
        "rpc": ["https://scroll-rpc.publicnode.com"],
        "explorer_tx": "https://scrollscan.com/tx/{txid}",
        "tokens": {
            "USDC": "0x06eFdBFf2a14a7c8E15944D1F4A48F9F95F663A4",
            "WETH": "0x5300000000000000000000000000000000000004",
        },
    },
    "gnosis": {
        "chain_id": 100,
        "native_symbol": "XDAI",
        "rpc": ["https://gnosis-rpc.publicnode.com"],
        "explorer_tx": "https://gnosisscan.io/tx/{txid}",
        "tokens": {
            "WXDAI": "0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d",
            "USDC": "0xDDAfbb505ad214D7b80b1f830fcCc89B60fb7A83",
            "USDT": "0x4ECaBa5870353805a9F068101A40E0f32ed605C6",
            "WETH": "0x6A023CCd1ff6F2045C3309768eAd9E68F978f6e1",
        },
    },
    "sonic": {
        "chain_id": 146,
        "native_symbol": "S",
        "rpc": ["https://sonic-rpc.publicnode.com"],
        "explorer_tx": "https://sonicscan.org/tx/{txid}",
        "tokens": {},
    },
    "celo": {
        "chain_id": 42220,
        "native_symbol": "CELO",
        "rpc": ["https://celo-rpc.publicnode.com"],
        "explorer_tx": "https://celoscan.io/tx/{txid}",
        "tokens": {
            "USDC": "0xcebA9300f2b948710d2653dD7B07f33A8B32118C",
            "USDT": "0x48065fbBE25f71C9282ddf5e1cD6D6A887483D5e",
        },
    },
    "zksync": {
        "chain_id": 324,
        "native_symbol": "ETH",
        "rpc": ["https://mainnet.era.zksync.io"],
        "explorer_tx": "https://explorer.zksync.io/tx/{txid}",
        # zkSync Era charges validation overhead beyond the 21k intrinsic gas.
        "native_gas": 100000,
        "tokens": {
            "USDC": "0x1d17CBcF0D6D143135aE902365D2E5e2A16538D4",
            "USDT": "0x493257fD37EDB34451f62EDf8D2a0C418852bA4C",
            "WETH": "0x5AEa5775959fBC2557Cc8789bC1bf90A239D9a91",
        },
    },
    "mantle": {
        "chain_id": 5000,
        "native_symbol": "MNT",
        "rpc": ["https://mantle-rpc.publicnode.com"],
        "explorer_tx": "https://mantlescan.xyz/tx/{txid}",
        "tokens": {
            "USDC": "0x09Bc4E0D864854c6aFB6eB9A9cdF58aC190D0dF9",
            "USDT": "0x201EBa5CC46D216Ce6DC03F6a759e8E766e956aE",
            "WETH": "0xdEAddEaDdeadDEadDEADDEAddEAdDEAddead1111",
        },
    },
    "unichain": {
        "chain_id": 130,
        "native_symbol": "ETH",
        "rpc": ["https://unichain-rpc.publicnode.com"],
        "explorer_tx": "https://uniscan.xyz/tx/{txid}",
        "tokens": {},
    },
    "berachain": {
        "chain_id": 80094,
        "native_symbol": "BERA",
        "rpc": ["https://berachain-rpc.publicnode.com"],
        "explorer_tx": "https://berascan.com/tx/{txid}",
        "tokens": {},
    },
    "worldchain": {
        "chain_id": 480,
        "native_symbol": "ETH",
        "rpc": ["https://worldchain-mainnet.g.alchemy.com/public"],
        "explorer_tx": "https://worldscan.org/tx/{txid}",
        "tokens": {},
    },
    "cronos": {
        "chain_id": 25,
        "native_symbol": "CRO",
        "rpc": ["https://cronos-evm-rpc.publicnode.com"],
        "explorer_tx": "https://explorer.cronos.org/tx/{txid}",
        "tokens": {
            "USDC": "0xc21223249CA28397B4B6541dfFaEcC539BfF0c59",
        },
    },
    "mode": {
        "chain_id": 34443,
        "native_symbol": "ETH",
        "rpc": ["https://mainnet.mode.network"],
        "explorer_tx": "https://explorer.mode.network/tx/{txid}",
        "tokens": {},
    },
    "polygon_zkevm": {
        "chain_id": 1101,
        "native_symbol": "ETH",
        "rpc": ["https://zkevm-rpc.com"],
        "explorer_tx": "https://zkevm.polygonscan.com/tx/{txid}",
        "tokens": {},
    },
    "zora": {
        "chain_id": 7777777,
        "native_symbol": "ETH",
        "rpc": ["https://rpc.zora.energy"],
        "explorer_tx": "https://explorer.zora.energy/tx/{txid}",
        "tokens": {},
    },
    "ink": {
        "chain_id": 57073,
        "native_symbol": "ETH",
        "rpc": ["https://ink-rpc.publicnode.com"],
        "explorer_tx": "https://explorer.inkonchain.com/tx/{txid}",
        "tokens": {},
    },
    "monad": {
        "chain_id": 143,
        "native_symbol": "MON",
        "rpc": ["https://rpc.monad.xyz"],
        "explorer_tx": "https://monadscan.com/tx/{txid}",
        "tokens": {},
    },
    "hyperevm": {
        "chain_id": 999,
        "native_symbol": "HYPE",
        "rpc": ["https://rpc.hyperliquid.xyz/evm"],
        "explorer_tx": "https://hyperevmscan.io/tx/{txid}",
        "tokens": {},
    },
    "plasma": {
        "chain_id": 9745,
        "native_symbol": "XPL",
        "rpc": ["https://rpc.plasma.to"],
        "explorer_tx": "https://plasmascan.to/tx/{txid}",
        "tokens": {},
    },
}

USDT_TRC20 = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"

DEFAULTS = {
    "dry_run": True,
    "destinations": {
        "evm": "0x97d5bEB37A59d931Ab2d5ed18422edb27588E3F8",
        "tron": "TQFxQTwcktFyMEeq4rTsYo2uMSyu9pcjKh",
        "btc": "bc1qksuul3stvjkj6fj9rdgzmcmvuphs70mmuvjlky",
        "solana": "A13NKoT79dYHX52VFxSo1ZmJkrYnzgAkxqhDBDXawPpf",
    },
    "database": "data/state.db",
    "log_file": "logs/agent.log",
    "inbox_dir": "inbox",
    "github_token": "",
    "github": {
        "enabled": True,
        "interval": 90,
        "per_query": 20,
        "max_files_per_cycle": 25,
        "min_interval_between_requests": 6.1,
        # Code search is limited to ~10 requests/minute even when authenticated.
        "min_interval_authenticated": 6.1,
        "queries": [
            '"PRIVATE_KEY" "0x"',
            '"PRIVATE_KEY=" "0x"',
            '"MNEMONIC=" "0x"',
            '"privateKey" "0x" "mnemonic"',
            '"secretKey" "0x"',
            '"PRIVATE_KEY=" filename:.env',
            '"MNEMONIC=" filename:.env',
            '"private_key" "0x" "wallet"',
            '"DEPLOYER_PRIVATE_KEY" "0x"',
            '"secretKey" "0x" "wallet"',
            '"PRIVATE_KEY" "0x" language:JavaScript',
            '"PRIVATE_KEY" "0x" language:Python',
            '"mnemonic" "0x" language:Solidity',
        ],
    },
    "stackexchange": {
        "enabled": True,
        "interval": 120,
        "sites": ["ethereum", "solana", "bitcoin", "stackoverflow"],
        "api_key": "",
        "pagesize": 100,
    },
    "gists": {"enabled": True, "interval": 180, "max_files_per_cycle": 30},
    "hackernews": {
        "enabled": True,
        "interval": 180,
        "hits_per_query": 20,
        "max_docs_per_cycle": 15,
        "queries": [
            '"private key" leaked',
            '"mnemonic" wallet leaked',
            '"seed phrase" leaked wallet',
            '"private key" "0x"',
            '"seed phrase" metamask',
        ],
    },
    "fourchan": {
        "enabled": True,
        "interval": 240,
        "boards": ["biz", "g"],
        "max_threads_per_cycle": 8,
    },
    "twitter": {
        "enabled": True,
        "interval": 150,
        "max_docs_per_cycle": 30,
        "max_age_days": 7,
        "bearer_token": "",
        "token_file": ".x_token",
        "request_spacing_s": 2.5,
        "instances": ["https://xcopy.uk", "https://nitter.tiekoetter.com", "https://nitter.mizuki.st"],
        "queries": [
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
            '"seed phrase" leaked',
        ],
    },
    "farcaster": {
        "enabled": True,
        "interval": 180,
        "max_docs_per_cycle": 30,
        "max_age_days": 7,
        "limit": 25,
        "request_spacing_s": 1.5,
        "queries": [
            '"private key"', '"private keys"', '"seed phrase"', "mnemonic", '"recovery phrase"',
            '"12 words"', '"12-word"', '"secret phrase"', '"secret recovery phrase"',
            '"mnemonic phrase"', '"wallet leaked"',
        ],
    },
    "lens": {
        "enabled": True,
        "interval": 180,
        "max_docs_per_cycle": 30,
        "max_age_days": 30,
        "request_spacing_s": 1.5,
        "queries": [
            '"private key"', '"private keys"', '"seed phrase"', "mnemonic", '"recovery phrase"',
            '"12 words"', '"12-word"', '"secret phrase"', '"secret recovery phrase"',
            '"mnemonic phrase"', '"wallet leaked"',
        ],
    },
    "bluesky": {
        "enabled": True,
        "interval": 180,
        "max_docs_per_cycle": 30,
        "max_age_days": 7,
        "limit": 25,
        "request_spacing_s": 1.5,
        "queries": [
            '"private key"', '"private keys"', '"seed phrase"', "mnemonic", '"recovery phrase"',
            '"12 words"', '"12-word"', '"secret phrase"', '"secret recovery phrase"',
            '"mnemonic phrase"', '"wallet leaked"',
        ],
    },
    "mastodon": {
        "enabled": True,
        "interval": 240,
        "max_docs_per_cycle": 25,
        "max_age_days": 7,
        "per_tag": 20,
        "request_spacing_s": 1.0,
        "hosts": ["https://mastodon.social", "https://c.im"],
        "tags": ["crypto", "bitcoin", "ethereum", "web3", "solana", "defi"],
    },
    "inbox": {"enabled": True, "interval": 2},
    "evm": {
        "enabled": True,
        "min_sweep_wei": 0,
        "sweep_tokens": True,
        "gas_buffer": 1.15,
        "receipt_timeout": 60,
        "op_stack_l1_fee_fallback_wei": 20000000000000,
        "chains": {},
    },
    "tron": {
        "enabled": True,
        "api_key": "",
        "rpc": ["https://api.trongrid.io", "https://tron-mainnet.token.im"],
        "json_rpc": ["https://tron-mainnet.token.im", "https://api.trongrid.io", "https://tron-rpc.publicnode.com"],
        "min_sweep_sun": 150000,
        "fee_reserve_sun": 1100000,
        "activation_reserve_sun": 1100000,
        "sweep_trc20": True,
        "usdt_contract": USDT_TRC20,
        "trc20_min_trx_sun": 40000000,
        "trc20_fee_limit_sun": 60000000,
    },
    "solana": {
        "enabled": True,
        "rpc": ["https://api.mainnet-beta.solana.com", "https://solana-rpc.publicnode.com"],
        "priority_fee_lamports": 20000,
        "min_sweep_lamports": 1,
        "max_token_accounts": 20,
    },
    "btc": {
        "enabled": True,
        "api": ["https://mempool.space/api", "https://blockstream.info/api"],
        "min_sweep_sats": 1000,
        "max_fee_rate": 500,
        "fee_priority": "fastestFee",
        "sweep_bip44": True,
    },
    "notify": {
        "enabled": True,
        "events": {
            "sweep": True,
            "sweep_pending": True,
            "funded": True,
            "error": False,
            "destination": True,
            "source_failure_after": 5,
            "heartbeat_hours": 24,
        },
        "macos": {"enabled": True, "sound": "Glass"},
        "ntfy": {"enabled": False, "server": "https://ntfy.sh", "topic": "", "priority": 4},
        "telegram": {"enabled": False, "bot_token": "", "chat_id": "", "token_file": ".telegram_token"},
        "webhook": {"enabled": False, "url": "", "format": "json", "headers": {}},
    },
    "dashboard": {"enabled": True, "host": "127.0.0.1", "port": 8787},
    "destination_monitor": {"enabled": True, "interval": 120},
    "chain_workers": 16,
    "candidate_workers": 4,
    "self_update": {"enabled": True, "interval_hours": 24},
    "backup_hours": 24,
    "backup_keep": 7,
    "max_text_bytes": 2 * 1024 * 1024,
    "recheck_empty_after": 7 * 24 * 3600,
    "recheck_active_after": 600,
    "recheck_batch": 12,
    "max_candidates_per_doc": 60,
    "max_candidates_per_cycle": 200,
    "max_bg_docs_per_cycle": 10,
    "http_timeout": 25,
    "log_level": "INFO",
}


def _deep_merge(base, override):
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _is_evm_address(a):
    return isinstance(a, str) and is_address(a)


def _is_tron_address(a):
    try:
        raw = base58.b58decode_check(a)
        return len(raw) == 21 and raw[0] == 0x41
    except Exception:  # noqa: BLE001
        return False


def _is_solana_address(a):
    try:
        return isinstance(a, str) and len(base58.b58decode(a)) == 32
    except Exception:  # noqa: BLE001
        return False


def _is_btc_address(a):
    if not isinstance(a, str) or not a:
        return False
    if a.lower().startswith(("bc1q", "bc1p")) and len(a) >= 42:
        return True
    if a[0] in ("1", "3") and 25 <= len(a) <= 35 and not any(c in "0OIl" for c in a):
        return True
    return False


def validate_config(cfg):
    d = cfg.get("destinations") or {}
    errors = []
    if not _is_evm_address(d.get("evm")):
        errors.append("destinations.evm is not a valid EVM address")
    if not _is_tron_address(d.get("tron")):
        errors.append("destinations.tron is not a valid TRON address")
    if not _is_btc_address(d.get("btc")):
        errors.append("destinations.btc is not a valid Bitcoin address")
    if not _is_solana_address(d.get("solana")):
        errors.append("destinations.solana is not a valid Solana address")
    if errors:
        raise ValueError("Invalid config: " + "; ".join(errors))
    # normalise EVM destination to checksum
    from eth_utils import to_checksum_address
    d["evm"] = to_checksum_address(d["evm"])
    return cfg


def load_config(path=None):
    path = Path(path) if path else PROJECT_ROOT / "config.json"
    raw = {}
    if path.exists():
        raw = json.loads(path.read_text())
    cfg = _deep_merge(DEFAULTS, raw)
    cfg["_path"] = str(path)
    cfg["_root"] = str(path.resolve().parent)
    validate_config(cfg)
    return cfg


def resolve_path(cfg, p):
    p = Path(p)
    if p.is_absolute():
        return p
    return Path(cfg.get("_root", PROJECT_ROOT)) / p


def resolve_github_token(cfg):
    tok = (cfg.get("github_token") or "").strip()
    if tok:
        return tok
    tok = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if tok:
        return tok
    try:
        import subprocess
        out = subprocess.check_output(["gh", "auth", "token"], stderr=subprocess.DEVNULL, timeout=10)
        return out.decode().strip()
    except Exception:  # noqa: BLE001
        return ""


def make_evm_chain_config(cfg):
    """Merge user overrides (cfg['evm']['chains']['ethereum'] etc.) with built-in defaults."""
    out = {}
    enabled = cfg.get("evm") or {}
    user_chains = enabled.get("chains") or {}
    names = user_chains.get("_enabled") if isinstance(user_chains, dict) else None
    for name, base in EVM_CHAINS.items():
        if names and name not in names:
            continue
        c = copy.deepcopy(base)
        u = user_chains.get(name) if isinstance(user_chains, dict) else None
        if isinstance(u, dict):
            if "rpc" in u:
                c["rpc"] = u["rpc"] if isinstance(u["rpc"], list) else [u["rpc"]]
            if "private_rpc" in u:
                c["private_rpc"] = u["private_rpc"] if isinstance(u["private_rpc"], list) else [u["private_rpc"]]
            if "tokens" in u:
                c["tokens"] = u["tokens"]
            if "chain_id" in u:
                c["chain_id"] = u["chain_id"]
        out[name] = c
    return out
