# leak-sweeper

A supervised 24/7 watcher that looks for newly leaked crypto secrets, derives the
controlled addresses, checks balances across chains, and (in live mode) sweeps
sweepable funds to the configured destination wallet.

> **The destination wallet is a hot wallet on this Mac.** It was rotated to a
> fresh 24-word vault mnemonic (EVM `0xbaf7BE3FAb772e941405db71eB9Eaf5d06c55A62`,
> BTC `bc1qraxap0mqqmd6am4r4gemrwekazc8uaex25ls95`, TRON
> `TJRuC3s758Ty3YGGHs6naCJCfWx3dmT35F`, Solana
> `G4HGvk8yNvMDBZJgkLnig8YrTFbD3LmcEJ6F5VvQDYN6`). The vault mnemonic lives only
> in `data/vault-mnemonic.txt` (mode 0600): **back it up offline** and treat
> funds arriving there as temporary - move surplus to cold storage.

## What it watches

| Source | Method | Default interval |
|---|---|---|
| GitHub code search | 13 queries for private-key/mnemonic/.env patterns, newest indexed files first (REST search + git blobs API; runs authenticated via `gh auth token` with code-search rate-limit waits) | 90 s |
| Gists | newest public GitHub Gists matching key/seed patterns, plus gists containing a bare valid mnemonic | 180 s |
| Hacker News | Algolia comment search for key/seed/WIF/hex leak phrases, plus any comment containing a bare valid mnemonic/private key | 180 s |
| 4chan | `/biz/` and `/g/` catalog + thread scan, including bare mnemonic posts | 240 s |
| X / Twitter | leak-phrase search via the official X API v2 `tweets/search/recent` when a bearer token is configured, otherwise public Nitter-compatible RSS search mirrors. Every fetched post is checked with the real secret extractor, so a bare 12/24-word phrase is recognized even with no label or keyword. 7-day max age | 150 s |
| Farcaster | Warpcast public search API (`client.warpcast.com/v2/search-casts`) over 11 leak/bare-phrase queries; every cast is scanned for actual key material, 7-day max age | 180 s |
| Lens | Lens v3 public GraphQL `posts` search (`api.lens.xyz/graphql`) over 11 queries; every post is scanned for actual key material, 30-day max age | 180 s |
| Bluesky | AT Protocol public `app.bsky.feed.searchPosts` (`api.bsky.app`) over 11 queries; every post is scanned for actual key material, 7-day max age | 180 s |
| Mastodon | public hashtag timelines on mastodon.social + c.im for crypto/bitcoin/ethereum/web3/solana/defi; every post is scanned for actual key material | 240 s |
| Stack Exchange | newest questions + answers on ethereum / solana / bitcoin / stackoverflow | 120 s |
| Local inbox | any new text file dropped into `inbox/` (pasted key, dump, README, etc.) - urgent, evaluated immediately on a dedicated priority pool | 2 s |

All network sources except the inbox poll in background worker threads and hand
their documents to a separate document-evaluation thread (bounded per main-loop
cycle by `max_bg_docs_per_cycle`, default 10), so a slow/rate-limited API never
delays inbox polling, destination monitoring or sweeps. The GitHub source waits
for the code-search reset window (up to ~90 s) and retries instead of hammering
the API; Twitter mirrors are paced and back off on HTTP 429.

Extracted secrets: 64-hex private keys (`0x` optional, context-filtered so tx
hashes are ignored), BIP39 mnemonics (12/15/18/21/24 words, checksum verified),
Solana keypairs (base58 64-byte, seed/pubkey verified), Bitcoin WIF keys.

**Bare phrases are first-class.** A mnemonic does not need a label, context, or
the words "seed phrase": the extractor scans every document/post for runs of
12/15/18/21/24 BIP39 words and validates the BIP39 checksum. It tolerates
commas, newlines, markdown, bullets and numbered lists (e.g. `1. word ... 12. word`),
plus emoji between words, so a tweet that is just 12 words is caught. All social
sources run fetched posts through the real extractor, not just a keyword regex,
so posts with unlabeled key material are queued and evaluated.

## What it checks and sweeps

| Family | Chains / assets | Sweep behaviour |
|---|---|---|
| EVM (25 chains) | Ethereum, BSC, Polygon, Arbitrum, Optimism, Base, Avalanche C-Chain, Linea, Scroll, Gnosis, Sonic, Celo, zkSync Era, Mantle, Unichain, Berachain, World Chain, Cronos, Mode, Polygon zkEVM, Zora, Ink, Monad, HyperEVM, Plasma; native + per-chain listed ERC-20s (USDT, USDC, DAI, WETH, WBTC, WBNB, BTCB, FDUSD, WMATIC, ARB, OP, cbBTC, WAVAX, BTC.b, and chain-native stables/staking tokens where configured) | Sends ERC-20s first (gas estimated; unestimable transfers are left pending, never blindly sent), then native balance minus gas. Sends via `private_rpc` first (Ethereum default: Flashbots Protect `https://rpc.flashbots.net`) and only then public RPCs. Skips accounts with code (contracts / EIP-7702 delegations). Chain-specific `native_gas` overrides (e.g. 100,000 on zkSync Era) are honoured in the native sweep cost. |
| TRON | TRX, USDT-TRC20 | Checks `owner_permission` / `active_permission`: skips hijacked accounts (original key missing/zero weight) and multisig accounts (self weight below threshold) - **never sends gas to them**. Self-owned single-sig accounts sweep USDT first (only if >= 40 TRX for energy, fee limit capped) then TRX minus reserve (destination activation reserve included if needed). Multiple REST + wallet endpoints, local TRC20 ABI (no `/wallet/getcontract` call). |
| Solana | SOL, legacy SPL + Token-2022 token accounts, empty-token-account rent | SPL accounts owned by the wallet are swept first (one tx per account: optional idempotent destination-ATA creation + transfer + close source ATA). WSOL and zero-balance token accounts are closed so rent/wrapped SOL goes to the destination as SOL. Native SOL is swept only from plain system accounts (owner = System Program, 0 data) - nonce accounts are reported `unsweepable`. Priority fee default: 20,000 lamports. |
| Bitcoin | Native BTC | Spends all confirmed UTXOs to the destination minus fee (mempool.space fee estimate capped at `max_fee_rate`). Supports compressed BIP84/BIP44 keys, raw private keys, and WIF (compressed + uncompressed P2PKH). Skips unconfirmed-only balances; below `min_sweep_sats` stays pending. |

For mnemonics the bot checks `m/44'/60'/0'/0/0..2` (EVM), `m/44'/195'/0'/0/0..2`
(TRON), `m/84'/0'/0'/0/0..2` (BTC native segwit), `m/44'/0'/0'/0/0` (BTC legacy)
and `m/44'/501'/0'/0'` (Solana). A raw private key yields its EVM, TRON,
BIP84, BIP44 and (for WIF) corresponding Bitcoin addresses.

## Safety properties

- `dry_run` mode only reports what would be swept; live mode is `dry_run: false`.
- Never sweeps to itself if a leaked key happens to be the destination wallet.
- No gas top-ups / donations from the destination: only the leaked key's own
  balance pays fees. Honeypot-style wallets with tokens but no gas stay pending.
- Tokens are only moved when gas estimation succeeds; otherwise left pending.
- **Native gas is held until tokens are settled** on EVM, TRON and Solana: the
  native sweep (ETH/AVAX/TRX/SOL) is deferred (status `pending`, "holding ...")
  while any token transfer is pending or failed, so the account keeps the only
  gas it has for the next token retry.
- **Post-transfer verification**: after a token tx confirms, the bot re-reads
  the source token balance (ERC-20 `balanceOf`, TRON account `trc20`). Tokens
  that return `false`/partial instead of reverting stay `pending`, never
  reported as swept (they still have a tx record/receipt in `txs`).
- **RPC errors are not mistaken for zero balances**: a JSON-RPC error on an EVM
  native balance raises instead of marking a wallet empty; TRON account
  responses must contain a `data` list; Solana RPC fails over and retries
  429/5xx with backoff; Bitcoin APIs fail over (mempool.space -> blockstream)
  and include unconfirmed (mempool) funds in balance checks so freshly funded
  addresses are rechecked (sweeps still spend confirmed UTXOs only).
- EVM broadcast ambiguity: if a send raises after signing, the bot checks the
  pending nonce; when unresolved it does not immediately send the native sweep
  (avoids replacing a possibly in-flight tx).
- TRON permission hijack/multisig check before any sweep.
- Solana native transfer is skipped for accounts with data (nonce/Program-owned
  accounts - the "nonce brick" trap); SPL accounts are handled separately.
- Inbox files are moved to `inbox/processed/` (mode 0600) once scanned so they
  do not linger in the drop folder (delete them when no longer needed).
- Secrets are **never logged** and never returned by `status`/`scan`. Candidate
  secrets persisted for rechecks are stored encrypted (XSalsa20-Poly1305 via
  `nacl.secret.SecretBox`) in `data/state.db`; the 32-byte master key lives in
  `data/master.key` (mode 0600). Both files and the DB are 0600.
- SQLite audit trail: `candidates`, encrypted `secrets`, `runs`, `txs`, `events`
  (notification audit), `kv`. `status` / dashboard only print addresses, tx ids,
  amounts and candidate metadata - never secret material.

## Notifications and access

**Notifications** (configured under `notify` in `config.json`; secrets stay in
the 0600 config):

```bash
python3 -m sweeper notify          # show configured channels/events
python3 -m sweeper notify test     # send a test to every enabled channel
```

- `macos` (enabled): Notification Center banner via `osascript` on this Mac.
- `ntfy` (enabled, default server `https://ntfy.sh`, random 32-char topic):
  phone/desktop push. Install the ntfy app (iOS/Android) or open
  `https://ntfy.sh/<topic>` in a browser and subscribe to the topic shown in
  `config.json` (`notify.ntfy.topic`). The topic acts as a shared secret - keep
  it private; use a self-hosted `server` if desired.
- `telegram` (two-way): create a bot with @BotFather, then
  `python3 -m sweeper notify token '<token>'` (or pipe it on stdin),
  open the bot chat and press Start / send `/start`, then
  `python3 -m sweeper notify pair` to save your chat id and enable it
  (`notify pair --chat <id>` if several chats are seen; extra allowed ids:
  `notify.telegram.allowed_chat_ids`). Run `notify test`. The bot answers only
  the configured chat(s): `/status`, `/sweeps`, `/dest`, `/events`, `/pause`,
  `/resume`, `/help`. The token is stored in the 0600 `config.json` (or in
  `notify.telegram.token_file`, default `.telegram_token`, mode 0600).
- `webhook` (disabled): `url` (https), `format` `json`/`discord`/`slack`,
  optional `headers`.

Events (all deduped and audited in `events`): `sweep` (confirmed transfer:
chain, symbol, amount, from, to, txid, explorer link), `sweep_pending`
(broadcast, awaiting confirmation), `funded` (candidate newly has unswept
funds), `destination` (destination balance increased), `error` (optional),
source failure after N consecutive failed polls, and a 24 h heartbeat summary.

**Live status dashboard** (localhost only):
<http://127.0.0.1:8787/> - premium "Mission Control" console with tabs
(Overview, Sweeps, Candidates, Alerts, System), live status polling every 5 s,
24 h discovery/alert/sweep chart and candidate-mix chart (Chart.js), copyable
destination addresses, searchable/filterable tables and pause/resume. Fonts
(Inter, JetBrains Mono) and Chart.js are vendored under `sweeper/static/`, so
the page works offline with no external requests. JSON at `/api/status`, health
at `/healthz`. It binds to `127.0.0.1` (`dashboard.host`/`port`); do not expose
it publicly without a reverse proxy + auth. For remote access use
`ssh -L 8787:127.0.0.1:8787 user@this-mac` or rely on ntfy/Telegram alerts.

When the agent is running in **GitHub Actions cloud mode**, start the local
read-only mirror with `python3 -m sweeper cloudview` (or the launchd agent in
`launchd/com.delight.leak-sweeper-viewer.plist`). It downloads the latest
encrypted state snapshot from the private `leak-sweeper-state` repo every 30 s
and serves the same dashboard at <http://127.0.0.1:8787/> without starting the
agent, polling Telegram, or touching wallets. Its pause/resume button is
disabled (controls stay with the cloud bot: `/pause`, `/resume`).

**Control commands:**

```bash
python3 -m sweeper status            # full JSON status (agent, events, sweeps, destination)
python3 -m sweeper doctor            # connectivity + agent + notification checks
python3 -m sweeper pause             # stop polling/sweeping (process stays alive)
python3 -m sweeper resume            # resume
python3 -m sweeper update            # install missing + upgrade outdated dependencies, then selftest
python3 -m sweeper update --check    # only report install status / available upgrades
```

**Self-updating dependencies:** the agent checks PyPI once a day in a background
thread for the newest versions compatible with the running Python, installs
missing packages, upgrades outdated ones in one pip call, runs the offline
self-test and reports the result (log: `logs/updater.log`). Incompatible newer
releases (for example versions requiring Python >= 3.10 on this Python 3.9
host) are ignored instead of being retried every cycle.

**Speed:** every `(account x chain)` check is its own task on a 16-thread pool;
inbox candidates additionally use a dedicated priority chain pool so background
rechecks/scraped documents can never queue behind an urgent sweep. Candidates
and rechecks run concurrently (4 candidate workers, 12 rechecks per batch),
EVM broadcasts race private/MEV relays in parallel (public RPCs in parallel only
as fallback), fee reads are batched into one JSON-RPC call,
receipt/confirmation polling starts at 0.4-0.6 s, token decimals are cached
process-wide, GitHub blobs are fetched 8-at-a-time, Stack Exchange sites are
polled concurrently with quota-aware pacing, and all slow sources + maintenance
(destination monitor, rechecks, backups) run off the main loop.

**Backups:** the state DB (including encrypted secrets) is copied online to
`data/backups/` every `backup_hours` (default 24 h), mode 0600, keeping
`backup_keep` (default 7) copies. Restoring requires the matching
`data/master.key`.

## Usage

Run from `/Users/delight/leak-sweeper` (Python 3.9, packages installed with
`pip install --user`: `bip_utils`, `mnemonic`, `coincurve`, `eth_account`,
`rlp`, `embit`, `tronpy`, `solders`, `solana` (which provides
`spl.token.instructions`), `pynacl`, `base58`).

```bash
# Offline self-tests: 58 checks, no network, no funds moved
python3 -m sweeper selftest

# Read-only connectivity / config check
python3 -m sweeper doctor

# Scan local file(s) or stdin as a leak document (uses configured dry_run)
python3 -m sweeper scan path/to/file.txt
printf '%s' 'PRIVATE_KEY=0x...' | python3 -m sweeper scan -

# Poll due sources once, then recheck due candidates
python3 -m sweeper once

# Show stats and recent audit/tx records
python3 -m sweeper status

# Foreground 24/7 loop
python3 -m sweeper run
```

### 24/7 service (launchd, macOS)

`launchd/com.delight.leak-sweeper.plist` is installed to
`~/Library/LaunchAgents/com.delight.leak-sweeper.plist`:

```bash
launchctl print gui/$(id -u)/com.delight.leak-sweeper     # state
launchctl kickstart -k gui/$(id -u)/com.delight.leak-sweeper  # restart
launchctl bootout gui/$(id -u)/com.delight.leak-sweeper   # stop/uninstall
tail -f logs/agent.log
```

`KeepAlive` restarts it on crash, and a clean `SIGTERM` now exits in under a
second (the main loop no longer blocks on source polling, rechecks or
destination checks).

**Keeping the Mac awake (true 24/7 on this host):**
`launchd/com.delight.leak-sweeper-awake.plist` is installed as
`~/Library/LaunchAgents/com.delight.leak-sweeper-awake.plist`. It runs
`/usr/bin/caffeinate -i -s -m` with `KeepAlive`, holding idle-system-sleep and
disk-sleep assertions so launchd keeps polling even on battery (the display can
still sleep). Check/toggle it with:

```bash
launchctl print gui/$(id -u)/com.delight.leak-sweeper-awake
pmset -g assertions | grep -iE "caffeinate|PreventUserIdleSystemSleep"
launchctl bootout gui/$(id -u)/com.delight.leak-sweeper-awake   # allow sleep again
```

PC sleep, lid closed (clamshell) and shutdown still pause the agent, and
battery drain is faster while awake - keep the Mac on AC power.

### Free cloud mode: GitHub Actions (no VPS or always-on device)

The agent can also run 24/7 inside GitHub's cloud, so it keeps monitoring and
sweeping even when every device you own is offline. This uses two repositories
under the same GitHub account (created and configured automatically by
`deploy/actions/`):

- **Code repository (public):** contains only the agent source, workflow and
  documentation - no credentials, no state. Standard GitHub-hosted runners are
  free and unmetered for public repositories on GitHub Free.
- **State repository (private):** a single-commit snapshot branch force-pushed
  through an SSH deploy key scoped to that repository only. It holds the
  encrypted SQLite state database and a bounded tail of the agent log.
- **Repository secrets:** `CONFIG_B64` (base64 of `config.json`, which contains
  the Telegram bot token and ntfy topic), `MASTER_KEY_B64` (base64 of
  `data/master.key`) and `STATE_DEPLOY_KEY` (SSH deploy key limited to the
  private state repo). Optional `GH_PAT` is used for GitHub code/gist search so
  the runner is not throttled like the built-in Actions token; if absent it
  falls back to the ephemeral `github.token`. Use a least-privilege token for
  public read (for example a fine-grained token with public read-only access, or
  reduce the classic token's scopes and verify code/gist search still works)
  instead of keeping broad `repo`, `workflow`, `read:org` and `gist` scopes, and
  rotate it if it was ever exposed. Secrets are injected only into the scheduled
  workflow and are never printed. The vault mnemonic stays only on the Mac - the
  cloud runner only needs the public destination addresses already in
  `config.json`.

How the runner stays continuous: `.github/workflows/cloud-runner.yml` runs a job
for ~5h25m (under GitHub's 6-hour job limit). The self-dispatching chain is the
primary continuity mechanism: the orchestrator snapshots state every 120s, exits
cleanly inside its budget and queues its own successor via the Actions API,
which starts within about a minute; a concurrency group allows only one runner
at a time. A clean exit queues its successor immediately; any non-cancelled run
whose watcher fails or never starts waits 5 minutes before queuing a retry, so
transient failures self-heal without a tight crash loop. A manual cancellation
stops the chain. The `*/5` cron trigger is a best-effort extra fallback only:
GitHub often delays or coalesces scheduled public workflows, so the chain never
waits for cron. A tiny heartbeat commit keeps scheduled workflows from being
paused for repository inactivity. The runner clones the private state repo over
SSH with GitHub's published host keys pinned in `known_hosts`
(`StrictHostKeyChecking=yes`, no runtime `ssh-keyscan` trust-on-first-use), and
`actions/checkout` / `actions/setup-python` are pinned to full commit SHAs. Each
job installs the pinned `deploy/requirements.txt` fresh, and the orchestrator
sets `LEAK_SWEEPER_DISABLE_SELF_UPDATE=1` so the agent's daily pip self-update
never drifts from those pins mid-run; local/VPS installs keep auto-update on.

Trade-offs and limits of cloud mode:

- Alerts arrive through **Telegram and ntfy**; macOS Notification Center is not
  available on the Linux runner. The dashboard is bound to `127.0.0.1:8787`
  inside the ephemeral runner and is not publicly reachable; while your Mac is
  online, run the local read-only mirror (`python3 -m sweeper cloudview`, kept
  alive by the `com.delight.leak-sweeper-viewer` launchd agent) at
  <http://127.0.0.1:8787/>. It shows the latest cloud snapshot refreshed every
  30 s; control commands still go to the Telegram bot.
- Each handoff between runs has a short startup gap (about a minute) while the
  successor machine boots, installs dependencies and restores state. The runner
  IP belongs to GitHub's cloud rather than your home connection.
- A public repository's source code is visible to everyone; credentials remain
  in encrypted Actions secrets. Never commit `config.json` (it is gitignored).
Manage runs at `https://github.com/DE-LIGHTPRO/leak-sweeper/actions` or with
the GitHub CLI:

```bash
gh run list -R DE-LIGHTPRO/leak-sweeper
gh workflow disable cloud-runner.yml -R DE-LIGHTPRO/leak-sweeper   # stop future runs
gh run cancel <run-id> -R DE-LIGHTPRO/leak-sweeper                # stop the active run now
gh workflow enable cloud-runner.yml -R DE-LIGHTPRO/leak-sweeper   # resume
```

Disabling the workflow stops future runs; the current run keeps working until
its 5h25m budget ends unless cancelled. Cancelling skips the successor handoff,
so the chain stays paused while disabled. To bring the latest cloud state back
to the Mac, decompress `state.db.gz` from the private `leak-sweeper-state`
repository's `state` branch into `data/state.db` (agent stopped first).

- **Never run the Mac agent and the cloud runner at the same time**: they share
  the Telegram bot token (long-polling conflict) and destination wallet. Retire
  the Mac agent before the first cloud run and prevent launchd from restarting
  it at the next login:

```bash
launchctl bootout gui/$(id -u)/com.delight.leak-sweeper
launchctl bootout gui/$(id -u)/com.delight.leak-sweeper-awake
launchctl disable gui/$(id -u)/com.delight.leak-sweeper
launchctl disable gui/$(id -u)/com.delight.leak-sweeper-awake
mkdir -p ~/Library/LaunchAgents/disabled
mv ~/Library/LaunchAgents/com.delight.leak-sweeper*.plist ~/Library/LaunchAgents/disabled/
```

Do not start the full Mac agent while cloud mode is active. The read-only
`cloudview` dashboard mirror is safe to run alongside cloud mode because it
never polls Telegram or sweeps; install it with:

```bash
cp launchd/com.delight.leak-sweeper-viewer.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.delight.leak-sweeper-viewer.plist
```

### Always-on cloud VPS (independent of your devices)

For true 24/7 operation even when the Mac, phone and home internet are all
offline, run the agent on a small always-on Linux VPS (any Debian/Ubuntu
server, e.g. an Oracle Cloud Always Free / Google Cloud e2-micro instance or a
~$4-6/mo Hetzner/DigitalOcean/Vultr VPS). The VPS has its own internet
connection; your devices only need to be online to receive alerts or view the
dashboard.

Two deployment scripts are included:

- `deploy/push-to-vps.sh root@SERVER_IP` - run from this Mac. It snapshots the
  encrypted SQLite state consistently, rsyncs code + `config.json` + `data/`
  (master key, vault mnemonic, state) to `/opt/leak-sweeper` on the VPS, then
  runs the provisioning script.
- `deploy/provision-vps.sh` - runs on the VPS as root. Installs OS packages,
  creates the unprivileged `leaksweeper` user, builds a virtualenv, installs
  `deploy/requirements.txt`, runs the offline self-test, installs
  `deploy/leak-sweeper.service` (systemd, `Restart=always`, hardened with
  `ProtectSystem=strict` / `ProtectHome` / `NoNewPrivileges`), enables and
  starts it.

Important: **do not run the Mac agent and the VPS agent at the same time** - they
share the same Telegram bot token (long-polling conflict) and destination wallet
(double-sweep race). After the VPS is verified healthy, retire the Mac agent:

```bash
launchctl bootout gui/$(id -u)/com.delight.leak-sweeper
launchctl bootout gui/$(id -u)/com.delight.leak-sweeper-awake
```

Dashboard behind the VPS firewall (bound to 127.0.0.1 on the VPS):

```bash
ssh -L 8787:127.0.0.1:8787 root@SERVER_IP
# then open http://127.0.0.1:8787/
```

Optional: put `GITHUB_TOKEN=...` in `/etc/leak-sweeper.env` (mode 0600, owned
by root) on the VPS. The bot token/passwords are in `config.json` (mode 0600) -
restrict SSH access to keys only and keep the VPS patched. The VPS needs no
inbound ports except SSH; outbound HTTPS is used for sources, RPCs, Telegram
and ntfy.

### Dropping a manual leak

Save any text (key, mnemonic, JSON, CSV, code snippet, ...) with a text suffix
into `inbox/`. It is scanned within ~5 seconds; files are deduplicated by
SHA-256, so re-saving identical content does not re-trigger. Scanned files are
moved to `inbox/processed/` (mode 0600); delete them after use.

## Configuration (`config.json`)

- `dry_run`: `true` = detect/report only, `false` = actually sweep.
- `destinations`: EVM / TRON / BTC / Solana addresses (validated at load).
- `master_key_file`, `database`, `log_file`, `inbox_dir`.
- `recheck_active_after` (default 600 s): recheck candidates that had funds/errors.
- `recheck_empty_after` (default 7 days): periodic recheck of emptied/unsweepable candidates (so funds arriving later to a known leaked key are caught).
- `recheck_batch` (12 per batch), `max_candidates_per_doc` (60), `max_candidates_per_cycle` (200), `max_bg_docs_per_cycle` (10 documents drained from the background-source queue per main-loop cycle).
- `github`: `enabled`, `interval` (90 s), `per_query` (20), `max_files_per_cycle` (25), `min_interval_between_requests` (6.1 s unauthenticated), `min_interval_authenticated` (2.6 s; the source still pauses for the code-search reset window on HTTP 403/429), `queries` (13), optional `github_token` (otherwise `GITHUB_TOKEN`/`GH_TOKEN` env or `gh auth token`; authenticated runs also raise the core API limit for blob fetches).
- `gists`: `enabled`, `interval` (180 s), `max_files_per_cycle` (30).
- `hackernews`: `enabled`, `interval` (180 s), `hits_per_query` (20), `max_docs_per_cycle` (15), `queries`.
- `fourchan`: `enabled`, `interval` (240 s), `boards` (`["biz", "g"]`), `max_threads_per_cycle` (8).
- `twitter`: `enabled`, `interval` (150 s), `max_docs_per_cycle` (30), `max_age_days` (7), `request_spacing_s` (2.5), `queries` (13, including `"12 words"`, `"12-word"`, `"secret phrase"`, `"secret recovery phrase"`, `"mnemonic phrase"`), `instances` (public Nitter-compatible RSS mirrors, `https://xcopy.uk` by default), optional `bearer_token` (or `TWITTER_BEARER_TOKEN` / `X_BEARER_TOKEN` env, or `token_file` default `.x_token`) to use the official X API v2 recent-search endpoint instead of RSS mirrors.
- `farcaster`: `enabled`, `interval` (180 s), `max_docs_per_cycle` (30), `max_age_days` (7), `limit` (25), `request_spacing_s` (1.5), `queries` (11).
- `lens`: `enabled`, `interval` (180 s), `max_docs_per_cycle` (30), `max_age_days` (30), `request_spacing_s` (1.5), `queries` (11).
- `bluesky`: `enabled`, `interval` (180 s), `max_docs_per_cycle` (30), `max_age_days` (7), `limit` (25), `request_spacing_s` (1.5), `queries` (11).
- `mastodon`: `enabled`, `interval` (240 s), `max_docs_per_cycle` (25), `max_age_days` (7), `per_tag` (20), `request_spacing_s` (1.0), `hosts` (`mastodon.social`, `c.im`), `tags` (crypto, bitcoin, ethereum, web3, solana, defi).
- `stackexchange`: `enabled`, `interval` (120 s), `sites`, `pagesize` (100), optional `api_key` (anonymous quota works without one).
- `evm.chains._enabled`: subset of enabled EVM chains (all 25 are enabled; list is in `sweeper/config.py` `EVM_CHAINS`). Per chain you can override `rpc`, `private_rpc`, `native_gas`, `tokens`, `chain_id`. Add any extra ERC-20 by adding `SYMBOL: 0xContract`.
- `tron`: optional `api_key` (TronGrid), `rpc` (REST endpoints), `json_rpc` (wallet endpoints), `trc20_min_trx_sun`, `trc20_fee_limit_sun`, `fee_reserve_sun`, `activation_reserve_sun`, `min_sweep_sun`.
- `solana`: `rpc`, `priority_fee_lamports`, `min_sweep_lamports`, `max_token_accounts`.
- `btc`: `api`, `fee_priority`, `max_fee_rate`, `min_sweep_sats`.
- `notify`: `enabled`, `events` (`sweep`, `sweep_pending`, `funded`, `error`,
  `destination`, `source_failure_after`, `heartbeat_hours`), `macos` (`enabled`,
  `sound`), `ntfy` (`enabled`, `server`, `topic`, `priority`), `telegram`
  (`enabled`, `bot_token`, `chat_id`), `webhook` (`enabled`, `url`, `format`,
  `headers`).
- `dashboard`: `enabled`, `host` (default `127.0.0.1`), `port` (8787).
- `cloud_viewer`: optional `snapshot_file` (default `data/cloud-viewer.db`), `git_cache` (default `data/cloud-viewer-state.git`) and `sync_interval` (seconds, default 30) for the local read-only cloud mirror (fresh shallow git fetch of the private state branch, pruned every sync).
- `destination_monitor`: `enabled`, `interval` (120 s) - read-only monitor of
  the destination wallet on every chain, alerts on increases.
- `chain_workers` (16), `candidate_workers` (4): parallelism for account/chain
  checks (plus a separate 16-thread priority chain pool for inbox candidates)
  and candidate evaluation.
- `evm.receipt_timeout` (60 s) - how long to wait for a sweep receipt before
  marking it pending.
- `self_update`: `enabled`, `interval_hours` (24) - daily dependency self-update for long-lived local/VPS installs. The GitHub Actions runner sets `LEAK_SWEEPER_DISABLE_SELF_UPDATE=1` because it reinstalls the pinned `deploy/requirements.txt` fresh on every job.
- `backup_hours` (24), `backup_keep` (7).
- `http_timeout`, `max_text_bytes`, `log_level`.

## Known limitations

- GitHub source uses code search (newest indexed first + dedupe), not the full
  public commit firehose; GitHub code search is limited to ~10 requests/minute
  even with a token, so the 13-query cycle naturally spans ~1 minute and may
  pause for the reset window. Queries are in `config.json` and can be extended.
- X/Twitter without a bearer token depends on public Nitter-compatible RSS
  mirrors (currently `https://xcopy.uk`; others come and go). Mirror search is
  keyword-based and returns the latest ~20 hits per query; every fetched post is
  then scanned with the full secret extractor, so a bare 12-word post is caught
  with no label. A completely random 12-word post containing none of the query
  keywords can only surface if one of its BIP39 words matches a query (or its
  reply/thread does). Official X API recent search needs an X developer bearer
  token (`twitter.bearer_token`); add one to widen coverage and use the official
  search endpoint instead of mirrors.
- Farcaster, Lens, Bluesky and Mastodon use public unauthenticated search/tag
  APIs. They are keyword/hashtag-driven like X: once a post is fetched, bare
  mnemonics are detected without labels, but posts that match no query/tag are
  not discoverable without a paid firehose/archive API. Lens search results are
  relevance-ordered and can be older than 7 days, so Lens uses a 30-day window.
- Hacker News / 4chan / Gists / social posts are mostly discussion noise; only
  documents whose extracted text contains valid key/mnemonic candidates reach
  the chain checks, so real leaks are rare but detection latency is bounded by
  each source's interval.
- stackexchange `api_key` is optional (anonymous quota can throttle under heavy
  polling).
- Stack Exchange polling covers the newest 100 questions and 100 answers per
  site/type each cycle; bursts larger than that between polls can be missed.
- Only listed ERC-20s are checked per EVM chain; custom tokens/airdrops not in
  the list are not discovered automatically. TRON only sweeps USDT-TRC20.
- Solana Token-2022 transfers with transfer hooks/extensions may fail per-token
  (reported as `error` and retried); native SOL in nonce accounts is not
  recoverable without the authority (consistent with the earlier "SOL bricking"
  finding).
- On non-Ethereum EVM chains, sweeps go through the configured RPC (public by
  default); set `private_rpc` (e.g. a private/MEV RPC you control) if
  front-running of pending sweeps is a concern. Ethereum mainnet defaults to
  Flashbots Protect.
- Rechecks of `funded` candidates happen every 10 min while funds remain
  unsweepable (e.g. dust below gas); this is intentional but can keep such
  candidates `funded` indefinitely.
- Storing encrypted candidate keys with the master key on the same host is a
  pragmatic trade-off for automatic rechecks; a host compromise exposes them.
- ntfy.sh is a public relay: anyone who knows the random topic can read its
  messages (only public chain data is sent, never secrets). Rotate the topic
  in `config.json` if it leaks.
- The dashboard has no authentication and is bound to localhost; keep it that
  way or put it behind an authenticating proxy.
- Notifications are delivered from this Mac; if the Mac sleeps, alerts queue
  until it wakes (ntfy keeps messages briefly on the server).
- Legal/ToS: sweeping funds from leaked keys is a race against other bots and
  the original owner; only use keys you are authorised to act on.
