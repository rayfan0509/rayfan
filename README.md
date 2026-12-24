# rayfan scripts

Small utilities written while running an AI assistant setup. No personal
data, no credentials — bring your own.

## tg-brief/

Telegram group digest collector built on [Telethon](https://github.com/LonamiWebs/Telethon).

- `login.py` — one-time interactive login. Asks for your own
  `api_id` / `api_hash` (from https://my.telegram.org) and phone number
  in the terminal, stores config with `600` permissions, then lists your
  groups/channels so you can pick which ones to monitor.
- `collect.py` — incremental, read-only collection of new messages from
  the monitored groups. A per-group cursor (`state.json`) guarantees no
  duplicates and no gaps; each run writes one JSON file under `briefs/`.
  It never sends messages.

```bash
python3 -m venv .venv && .venv/bin/pip install telethon
.venv/bin/python login.py     # first time only
.venv/bin/python collect.py   # every run after that
```

Raw chat records stay on your own machine; what you summarize or share
from them is up to you.

## tools/

- `keccak256.py` — zero-dependency pure-Python Keccak-256 (FIPS-202
  padding `0x01`, **not** SHA3's `0x06`), with a self-test against known
  function selectors. Selectors are computed, never hand-typed.
- `abi.py` — minimal ABI calldata builder (`uintN`, `address`, `bool`,
  `uint256[]`, `address[]`) on top of `keccak256.py`.
- `bn-price.sh` — Binance spot/futures price lookup that works from
  networks where `api.binance.com` returns HTTP 451: spot via the
  public `data-api.binance.vision` mirror, futures via `fapi` with
  DNS resolved through 8.8.8.8 and pinned with `--resolve`.
- `bsc-rpc.py` — BSC JSON-RPC with tiered failover: optional private
  helper commands (`BSC_RPC_HELPERS`, semicolon-separated) first, public
  endpoints last. Single calls and one-request batches; a batch with no
  successful result counts as a tier failure, never as reverts.
- `contract-funcs.py` — identify a contract's functions from bytecode
  when no ABI is available: extracts dispatcher selectors and resolves
  them via 4byte.directory (cached, 7-day TTL). Read-only.
- `proxy-impl.py` — extract the implementation address from an
  EIP-1167 minimal proxy (strict prefix/length/suffix checks) or an
  EIP-1967 beacon proxy. Read-only.
- `precheck.py` — read-only mint precheck: URL or contract address in,
  execution packet out (function table, proxy type, Sourcify status,
  optional local registry match via `PRECHECK_REGISTRY`). It never
  guesses a contract, price or function, and never signs or pays.

## free-mint-watch/

Seconds-scale watcher for unannounced free mints. Polls the chain
(read-only) for every project in a watchlist JSON; when a sale flips
open and free shares remain, it fires an external preview-gated claim
tool (`FREE_CLAIM_CMD`) exactly once, lockfile-guarded. Free only:
entries asking for value or paid confirmation are refused. Wallet
addresses and session dirs come from your own watchlist config — see
`watchlist.example.json`. `--dry-run` / `--check-only` never fire.

## mintlib/

Shared mint-execution primitives for Binance Agentic Wallet (`baw`)
minting: preview parsing and risk gating, amount comparison that
survives float64 exponent notation, live-gas balance reserves,
execute/preview retry policies that tell transient service failures
from final chain failures, BSC RPC with failover, revert diagnosis via
direct `eth_call`, and receipt polling. Project scripts import it and
hold only their own config. Self-test: `python3 mintlib.py`.

## eqn-listener/

Equation News WebSocket listener (Node 22, stdlib only). Connects to
the public EqN feed, appends each story to `inbox.jsonl` in
`EQN_WS_DIR` (default: current directory), with optional coin/keyword
filtering via `config.json`, heartbeat watchdog and exponential-backoff
reconnect.

## perler-chart/

`perler_chart.py` — turn any image into a perler-bead chart labeled with
MARD color codes: downsample to a bead grid, quantize to a MARD palette
subset, render coordinates, per-cell codes, and a legend with bead
counts. Requires Pillow.

```bash
python3 perler_chart.py input.png -o chart.png --width 40 --max-colors 8
```
