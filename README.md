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
