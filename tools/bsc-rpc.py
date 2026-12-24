#!/usr/bin/env python3
"""BSC JSON-RPC with tiered failover: private helpers first, public last.

Optional private tiers are helper commands configured via the
BSC_RPC_HELPERS environment variable (semicolon-separated shell-like
command lines, each invoked as `<cmd> <method> <params-json>` or
`<cmd> batch <calls-json>` and expected to print the JSON-RPC response).
Without it, only the public endpoints below are used.

Usage:
  bsc-rpc.py <method> [params-json]
  bsc-rpc.py batch '<calls-json>'
Stdout carries the JSON-RPC response JSON. The serving tier goes to stderr.
calls-json is an array of {method, params} objects sent as ONE request.
Testing only: BSC_RPC_SKIP_TIERS="helper1,public" (comma list of tier
names) skips tiers so each leg can be proven separately.
"""
import json
import os
import subprocess
import sys
import urllib.request

import shlex

HELPERS = [
    ("helper%d" % (i + 1), shlex.split(cmd))
    for i, cmd in enumerate(os.environ.get("BSC_RPC_HELPERS", "").split(";"))
    if cmd.strip()
]
PUBLIC_URLS = [
    "https://bsc-dataseed.bnbchain.org",
    "https://bsc-dataseed1.bnbchain.org",
    "https://bsc.publicnode.com",
    "https://rpc.ankr.com/bsc",
]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def call_public(url, method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(
        url, data=body, headers={"content-type": "application/json", "User-Agent": "Mozilla/5.0"}
    )
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def main_batch(calls_json):
    try:
        calls = json.loads(calls_json)
    except Exception:
        print("batch needs a JSON array of {method, params}", file=sys.stderr)
        return 2
    if not calls:
        # An empty batch is vacuously successful, not a tier failure.
        print("[]")
        return 0
    skip = {t.strip() for t in os.environ.get("BSC_RPC_SKIP_TIERS", "").split(",") if t.strip()}
    errors = {}
    for name, cmd in HELPERS:
        if name in skip:
            continue
        try:
            out = subprocess.run(
                cmd + ["batch", json.dumps(calls)], capture_output=True, text=True, timeout=30
            )
            data = json.loads(out.stdout)
            if isinstance(data, list):
                # A list with NO successful result at all is a tier failure,
                # not a usable answer: the node errored every call. Returning
                # it as success disguises node errors as contract reverts.
                # Fail over to the next tier instead; only a list with at
                # least one real result counts as success (a mixed list is
                # legitimate: some calls may genuinely revert).
                if any(isinstance(r, dict) and "result" in r for r in data):
                    print(json.dumps(data))
                    print("tier=%s" % name, file=sys.stderr)
                    return 0
                errors[name] = data
                continue
            errors[name] = data
        except Exception as exc:
            errors[name] = str(exc)[:200]
    if "public" not in skip:
        body = json.dumps([
            {"jsonrpc": "2.0", "id": i + 1, "method": c["method"], "params": c.get("params", [])}
            for i, c in enumerate(calls)
        ]).encode()
        for url in PUBLIC_URLS:
            try:
                req = urllib.request.Request(
                    url, data=body, headers={"content-type": "application/json", "User-Agent": "Mozilla/5.0"}
                )
                with urllib.request.build_opener(NoRedirect()).open(req, timeout=20) as resp:
                    data = json.loads(resp.read().decode())
                if isinstance(data, list) and any(
                        isinstance(r, dict) and "result" in r for r in data):
                    print(json.dumps(data))
                    print("tier=public", file=sys.stderr)
                    return 0
                errors["public:" + url] = data
            except Exception as exc:
                errors["public:" + url] = str(exc)[:200]
    print("all tiers failed: " + json.dumps(errors), file=sys.stderr)
    return 1


def main():
    if len(sys.argv) < 2:
        print("usage: bsc-rpc.py <method> [params-json] | batch <calls-json>", file=sys.stderr)
        return 2
    if sys.argv[1] == "batch":
        return main_batch(sys.argv[2] if len(sys.argv) > 2 else "[]")
    method = sys.argv[1]
    params = json.loads(sys.argv[2]) if len(sys.argv) > 2 else []
    skip = {t.strip() for t in os.environ.get("BSC_RPC_SKIP_TIERS", "").split(",") if t.strip()}
    errors = {}
    for name, cmd in HELPERS:
        if name in skip:
            continue
        try:
            out = subprocess.run(
                cmd + [method, json.dumps(params)], capture_output=True, text=True, timeout=30
            )
            data = json.loads(out.stdout)
            if "result" in data:
                print(json.dumps(data))
                print("tier=%s" % name, file=sys.stderr)
                return 0
            errors[name] = data.get("error", "no result")
        except Exception as exc:
            errors[name] = str(exc)[:200]
    if "public" not in skip:
        for url in PUBLIC_URLS:
            try:
                data = call_public(url, method, params)
                if "result" in data:
                    print(json.dumps(data))
                    print("tier=public", file=sys.stderr)
                    return 0
                errors["public:" + url] = data.get("error", "no result")
            except Exception as exc:
                errors["public:" + url] = str(exc)[:200]
    print("all tiers failed: " + json.dumps(errors), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
