#!/usr/bin/env python3
"""Identify a contract's functions from its bytecode when no ABI is available.

Fetches runtime bytecode via bsc-rpc.py, extracts dispatcher selectors
(PUSH4 <selector> EQ), and looks each up on 4byte.directory in parallel.
Prints "selector -> [text signatures]" plus selectors with no known match.
Read-only: no transactions, no signing.

Speed: selector -> signatures is static, so results are cached in
~/.cache/fourbyte.json (7-day TTL; --no-cache forces a fresh lookup;
override with FOURBYTE_CACHE). The RPC helper defaults to bsc-rpc.py
next to this file; override with BSC_RPC.
A repeat run on a known contract drops from ~10s to ~1-2s (just eth_getCode
plus cache reads). Lookup errors are never cached.

Usage: contract-funcs.py <contract-address> [--no-cache]
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
BSC_RPC = os.environ.get("BSC_RPC", os.path.join(HERE, "bsc-rpc.py"))
CACHE_PATH = os.environ.get(
    "FOURBYTE_CACHE",
    os.path.join(os.path.expanduser("~"), ".cache", "fourbyte.json"))
CACHE_TTL = 7 * 24 * 3600


def load_cache():
    try:
        with open(CACHE_PATH) as f:
            d = json.load(f)
        now = time.time()
        return {sel: ent["texts"] for sel, ent in d.items()
                if isinstance(ent, dict) and now - ent.get("ts", 0) < CACHE_TTL}
    except Exception:
        return {}


def save_cache(cache):
    try:
        os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
        now = time.time()
        d = {sel: {"texts": texts, "ts": now} for sel, texts in cache.items()}
        with open(CACHE_PATH, "w") as f:
            json.dump(d, f)
    except Exception:
        pass


def rpc(method, params):
    out = subprocess.run(["python3", BSC_RPC, method, json.dumps(params)],
                         capture_output=True, text=True, timeout=60)
    d = json.loads(out.stdout)
    if "result" not in d:
        raise RuntimeError("RPC failed: %r" % (d,)[:200])
    return d["result"]


def lookup(sel):
    """Returns (sel, texts) with texts=None when the lookup itself failed,
    so a rate limit or outage is never mistaken for 'no known signature'."""
    try:
        req = urllib.request.Request(
            "https://www.4byte.directory/api/v1/signatures/?hex_signature=0x" + sel,
            headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.load(r)
        return sel, [x["text_signature"] for x in d.get("results", [])]
    except Exception:
        return sel, None


def main():
    args = [a for a in sys.argv[1:] if a != "--no-cache"]
    use_cache = len(args) == len(sys.argv[1:])
    if len(args) != 1:
        print("usage: contract-funcs.py <contract-address> [--no-cache]",
              file=sys.stderr)
        return 2
    code = rpc("eth_getCode", [args[0], "latest"])
    if code in ("0x", "", None):
        print("no code at address", file=sys.stderr)
        return 1
    sels = sorted(set(re.findall(r"63([0-9a-f]{8})14", code)))
    print("code bytes: %d, dispatcher selectors: %d"
          % ((len(code) - 2) // 2, len(sels)))
    cache = load_cache() if use_cache else {}
    todo = [s for s in sels if s not in cache]
    results = {s: cache[s] for s in sels if s in cache}
    if todo:
        with ThreadPoolExecutor(max_workers=10) as ex:
            for sel, texts in ex.map(lookup, todo):
                if texts is not None:
                    results[sel] = texts
                    cache[sel] = texts
        if use_cache:
            save_cache(cache)
    for sel in sels:
        texts = results.get(sel)
        if texts is None:
            print("%s -> (lookup error)" % sel)
        elif texts:
            print("%s -> %s" % (sel, texts[:4]))
        else:
            print("%s -> (no 4byte match)" % sel)
    print("cache: %d hits, %d lookups" % (len(sels) - len(todo), len(todo)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
