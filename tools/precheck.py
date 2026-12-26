#!/usr/bin/env python3
"""BSC mint precheck: URL or contract address -> execution packet. READ-ONLY.

Takes a project URL or a contract address and produces the execution packet
the mint scripts need (contract, function + selector, price, quota, risks),
by matching the contract against an optional local registry
(PRECHECK_REGISTRY, a JSON file with a "projects" list; see README)
instead of re-researching every project from scratch. Without a registry
it still reports the function table, proxy type and Sourcify status.

It NEVER guesses a mint contract and NEVER signs, approves, or pays:
- --url with several addresses and no registry match -> lists candidates and
  stops (pass --ca explicitly, or paste the official Agent prompt).
- --url on a JS-only site (text fetch returns a shell) -> reports JS_SITE and
  stops. It does not pretend a shell page has no mint.
- A contract with no registry match -> reports its function table + proxy
  type and stops at "needs manual analysis". No price or function is invented.
- A registry entry marked declined/closed/stopped -> warns DO NOT MINT.

Only read operations are used: HTTP GET (page, Sourcify), eth_getCode,
eth_call (via bsc-rpc.py batch), and the read-only helpers contract-funcs.py
and proxy-impl.py. No baw, no eth_send, no previews, no execution.

Exit codes: 0 = exact registry match, packet ready. 2 = partial (JS site, multiple candidates, or no match --
needs a human / explicit CA). 1 = input or RPC error.

Usage:
  precheck.py --ca 0x...            # analyze one contract
  precheck.py --url https://...     # find the mint contract from a page
  precheck.py --ca 0x... --json     # packet JSON only (for scripts)
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REGISTRY = os.environ.get("PRECHECK_REGISTRY", os.path.join(HERE, "projects-registry.json"))
BSC_RPC = os.path.join(HERE, "bsc-rpc.py")
CONTRACT_FUNCS = os.path.join(HERE, "contract-funcs.py")
PROXY_IMPL = os.path.join(HERE, "proxy-impl.py")

ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}")
TIMINGS = {}


def load_registry():
    """Registry is optional; a missing/unreadable file means no entries."""
    try:
        with open(REGISTRY) as f:
            reg = json.load(f)
        return reg if isinstance(reg.get("projects"), list) else {"projects": []}
    except Exception:
        return {"projects": []}


def timed(name, fn):
    t0 = time.monotonic()
    try:
        return fn()
    finally:
        TIMINGS[name] = round(time.monotonic() - t0, 2)


def is_address(s):
    return bool(re.fullmatch(r"0x[0-9a-fA-F]{40}", s or ""))


def fetch_url(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"})
    with urllib.request.urlopen(req, timeout=15) as r:
        raw = r.read().decode("utf-8", "ignore")
    return raw


def sourcify_match(addr):
    url = "https://sourcify.dev/server/v2/contract/56/%s" % addr
    req = urllib.request.Request(url, headers={"User-Agent": "precheck/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
        return d.get("match")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None  # unverified, not an error
        raise


def run_tool(cmd, timeout=120):
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return out.stdout, out.returncode


def func_selectors(addr):
    """Return (selectors, labels) from contract-funcs.py output."""
    out, rc = run_tool(["python3", CONTRACT_FUNCS, addr], timeout=180)
    selectors, labels = [], {}
    for line in out.splitlines():
        m = re.match(r"^([0-9a-f]{8})\s*->\s*(.*)$", line.strip())
        if m:
            selectors.append(m.group(1))
            labels[m.group(1)] = m.group(2).strip()[:120]
    return selectors, labels, rc


def proxy_info(addr):
    """Try EIP-1167, then EIP-1967 beacon. Returns (kind, impl) or (None, None)."""
    out, rc = run_tool(["python3", PROXY_IMPL, addr], timeout=60)
    if rc == 0:
        impl = out.strip().splitlines()[-1].strip()
        if is_address(impl):
            return "eip1167", impl
    out, rc = run_tool(["python3", PROXY_IMPL, "--beacon", addr], timeout=60)
    if rc == 0:
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        # proxy-impl.py --beacon prints the BEACON address first and the
        # implementation second -- but if implementation() reverts it
        # prints ONLY the beacon (1 line). lines[-1] would then return
        # the beacon itself as the "implementation" and every later
        # function-table read would query the beacon contract, not the
        # real implementation. Require 2 lines; a 1-line result means
        # the implementation could not be read.
        if len(lines) >= 2 and is_address(lines[-1]):
            return "beacon", lines[-1]
    return None, None


def rpc_batch(calls):
    """calls: [{to, data}] -> list of response dicts (or [] on failure)."""
    payload = json.dumps([{"method": "eth_call",
                           "params": [{"to": c["to"], "data": c["data"]}, "latest"]}
                          for c in calls])
    out = subprocess.run(["python3", BSC_RPC, "batch", payload],
                         capture_output=True, text=True, timeout=120)
    try:
        d = json.loads(out.stdout)
    except ValueError:
        return []
    return d if isinstance(d, list) else []


def decode_word(raw):
    if not raw or raw == "0x" or "error" in raw:
        return None
    h = raw[2:] if raw.startswith("0x") else raw
    try:
        return int(h, 16)
    except ValueError:
        return None


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--ca")
    g.add_argument("--url")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    packet = {"input": args.ca or args.url, "timings": TIMINGS,
              "match": None, "candidates": [], "views": {},
              "warnings": [], "suggested_command": None}

    # ---- 1. Resolve the candidate contract ---------------------------------
    def resolve():
        if args.ca:
            if not is_address(args.ca):
                print("bad --ca (not a 0x 40-hex address)", file=sys.stderr)
                sys.exit(1)
            return args.ca, None
        page = fetch_url(args.url)
        addrs = []
        for a in ADDR_RE.findall(page):
            if a not in addrs:
                addrs.append(a)
        # A short static page is NOT a JS shell; only real app markers count.
        is_shell = any(m in page for m in (
            'id="root"', "__NEXT_DATA__", 'id="app"', "data-reactroot",
            "ng-app", "__NUXT__"))
        if not addrs:
            packet["warnings"].append("no 0x address found in page text")
            if is_shell:
                packet["warnings"].append("JS_SITE: page fetch returned a JS shell only; "
                    "use a browser, or pass --ca / the official prompt explicitly")
            return None, packet
        if len(addrs) == 1:
            return addrs[0], None
        # Several addresses: only proceed if exactly one matches the registry.
        reg = load_registry()
        hits = [p for p in reg["projects"]
                if p.get("mint_contract") and p["mint_contract"].lower() in
                [a.lower() for a in addrs]]
        if len(hits) == 1:
            return hits[0]["mint_contract"], None
        packet["candidates"] = addrs
        packet["warnings"].append(
            "multiple addresses on page and no unique registry match; "
            "pass --ca explicitly (or paste the official Agent prompt)")
        return None, packet

    try:
        ca, _ = timed("resolve", resolve)
    except Exception as e:
        print("resolve failed: %r" % (e,), file=sys.stderr)
        sys.exit(1)
    if not ca:
        packet["timings"] = TIMINGS
        print(json.dumps(packet, indent=2, ensure_ascii=False) if args.json
              else "PARTIAL (exit 2)\n" + json.dumps(packet, indent=2, ensure_ascii=False))
        sys.exit(2)
    ca = ca.lower()
    packet["contract"] = ca

    # ---- 2. Sourcify ---------------------------------------------------------
    try:
        packet["sourcify"] = timed("sourcify", lambda: sourcify_match(ca))
    except Exception as e:
        packet["sourcify"] = None
        packet["warnings"].append("sourcify lookup failed: %r" % (e,)[:120])

    # ---- 3. Function table + proxy -------------------------------------------
    def funcs_and_proxy():
        selectors, labels, _ = func_selectors(ca)
        kind, impl = proxy_info(ca)
        if impl:
            # The dispatcher lives on the implementation, not the proxy.
            isel, ilabels, _ = func_selectors(impl)
            return selectors, labels, kind, impl, isel, ilabels
        return selectors, labels, kind, impl, selectors, labels
    (sel, labels, pkind, pimpl, esel, elabels) = timed("funcs_proxy", funcs_and_proxy)
    packet["proxy"] = {"kind": pkind, "implementation": pimpl}
    packet["selectors"] = esel
    packet["selector_labels"] = {s: elabels[s] for s in esel[:40]}

    # ---- 4. Registry match ----------------------------------------------------
    def match():
        reg = load_registry()
        for p in reg["projects"]:
            mc = (p.get("mint_contract") or "").lower()
            if mc and mc in (ca, (pimpl or "").lower()):
                return {"confidence": "exact", "project": p["name"],
                        "status": p.get("status"), "entry": p}
        best, best_shared = None, []
        for p in reg["projects"]:
            known = set(p.get("known_selectors") or [])
            shared = sorted(set(esel) & known)
            if len(shared) >= 2 and len(shared) > len(best_shared):
                best, best_shared = p, shared
        if best:
            return {"confidence": "selector-overlap", "project": best["name"],
                    "status": best.get("status"), "shared_selectors": best_shared,
                    "entry": best}
        return None
    packet["match"] = timed("match", match)
    entry = packet["match"]["entry"] if packet["match"] else None
    if entry and entry.get("status") in ("declined", "closed", "stopped"):
        packet["warnings"].append("DO NOT MINT: registry status is %s (%s)"
                                  % (entry["status"], entry["name"]))
    if entry and entry.get("status") == "unsellable":
        packet["warnings"].append("sell path known-broken for this project (%s)"
                                  % entry["name"])

    # ---- 5. Batch reads: code + project views ----------------------------------
    def reads():
        views = {}
        out = subprocess.run(["python3", BSC_RPC, "eth_getCode",
                              json.dumps([ca, "latest"])],
                             capture_output=True, text=True, timeout=60)
        code = json.loads(out.stdout).get("result", "")
        packet["has_code"] = bool(code and code != "0x")
        if not packet["has_code"]:
            packet["warnings"].append("address has no code (EOA, not a contract)")
            return views
        if entry:
            vcalls, vmeta = [], []
            for v in entry.get("views") or []:
                vcalls.append({"to": ca, "data": v["data"]})
                vmeta.append(v)
            if vcalls:
                res = rpc_batch(vcalls)
                if len(res) != len(vcalls):
                    sys.exit("incomplete RPC batch; cannot determine project views")
                for v, r in zip(vmeta, res):
                    raw = r.get("result") if isinstance(r, dict) else None
                    if v["kind"] == "int":
                        views[v["label"]] = decode_word(raw)
                    elif v["kind"] == "tuple2" and raw and len(raw) >= 130:
                        views[v["label"]] = [decode_word("0x" + raw[2:66]),
                                             decode_word("0x" + raw[66:130])]
                    else:
                        views[v["label"]] = raw
        return views
    packet["views"] = timed("reads", reads)

    # ---- 6. Suggested next command ---------------------------------------------
    if entry and packet["match"]["confidence"] == "exact" and packet["has_code"]:
        ms = entry.get("mint_selector")
        blocked = entry.get("status") in ("declined", "closed", "stopped")
        if ms and not blocked:
            if entry.get("price_bnb") == 0:
                fn = entry.get("mint_function") or "<fn>"
                packet["suggested_command"] = (
                    "<your-claim-tool> --to %s --function %s --params <...>"
                    % (ca, fn))
            else:
                # Live price first (views), then registry price, else placeholder.
                live = None
                cp = packet["views"].get("currentPriceWei")
                q1 = packet["views"].get("quote1")
                if isinstance(cp, int):
                    live = cp / 1e18
                elif isinstance(q1, list) and isinstance(q1[0], int):
                    live = q1[0] / 1e18
                elif entry.get("price_bnb") is not None:
                    live = entry["price_bnb"]
                price_arg = (format(live, ".6f").rstrip("0").rstrip(".")
                             if live else "<live>")
                packet["suggested_command"] = (
                    "<your-mint-tool> --to %s --selector %s --qty <n> "
                    "--price-bnb %s" % (ca, ms, price_arg))
    packet["timings"] = TIMINGS

    if args.json:
        print(json.dumps(packet, indent=2, ensure_ascii=False))
    else:
        m = packet["match"]
        print("Precheck result (read-only; nothing signed, approved or paid)")
        print("Contract: %s  %s" % (ca, "has code" if packet["has_code"] else "NO CODE"))
        print("Sourcify: %s" % (packet.get("sourcify"),))
        print("Proxy: %s %s" % (pkind or "none/unknown", pimpl or ""))
        print("Function table: %d selectors (implementation)" % len(esel))
        for s in esel[:12]:
            print("  %s  %s" % (s, elabels.get(s, "")))
        if m:
            print("Registry match: %s (%s, status %s)"
                  % (m["project"], m["confidence"], m.get("status")))
            if m["confidence"] == "selector-overlap":
                print("  shared selectors: %s" % ", ".join(m["shared_selectors"]))
            if entry:
                print("  price rule: %s" % (entry.get("price_rule") or "unknown"))
                print("  eligibility: %s" % (entry.get("eligibility") or "unknown"))
                print("  quota: %s" % (entry.get("quota") or "unknown"))
                if entry.get("sell_method"):
                    print("  sell method: %s" % (entry["sell_method"].get("note") or
                                         entry["sell_method"].get("function") or ""))
                if entry.get("notes"):
                    print("  notes: %s" % entry["notes"][:300])
        else:
            print("Registry match: none (manual analysis needed; no price/function guessed)")
        if packet["views"]:
            print("On-chain reads: %s" % json.dumps(packet["views"], ensure_ascii=False))
        for w in packet["warnings"]:
            print("Warning: %s" % w)
        if packet["suggested_command"]:
            print("Suggested next step: %s" % packet["suggested_command"])
        print("Timings: %s (total %.2fs)"
              % (json.dumps(TIMINGS, ensure_ascii=False), sum(TIMINGS.values())))

    if packet["match"] and packet["match"]["confidence"] == "exact" and packet["has_code"]:
        sys.exit(0)
    sys.exit(2)


if __name__ == "__main__":
    main()
