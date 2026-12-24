#!/usr/bin/env python3
"""Extract the implementation address from an EIP-1167 minimal proxy.

Never hand-slice proxy bytecode: the implementation is EXACTLY the 40 hex
chars after the 363d3d373d3d3d363d73 prefix, and a one-char slip (e.g.
swallowing the 5a of the 5af4... suffix) yields a wrong address that looks
plausible. This tool enforces prefix, length, suffix, and that the
implementation actually has code on chain.

Usage:
  proxy-impl.py <proxy-address>            # fetch bytecode via bsc-rpc.py
  proxy-impl.py --bytecode <hex>           # parse supplied bytecode
  proxy-impl.py --beacon <proxy-address>   # EIP-1967 beacon proxy: print
                                           # the beacon, then its
                                           # implementation() address
Prints the implementation address, or exits non-zero with an error.
Read-only: no transactions, no signing.
"""
import json
import os
import subprocess
import sys

PREFIX = "363d3d373d3d3d363d73"
SUFFIX = "5af43d82803e903d91602b57fd5bf3"
BEACON_SLOT = "0xa3f0ad74e5423aebfd80d3ef4346578335a9a72aeaee59ff6cb3582b35133d50"
IMPL_SELECTOR = "5c60da1b"  # implementation()
# RPC helper defaults to bsc-rpc.py next to this file; override with BSC_RPC.
BSC_RPC = os.environ.get(
    "BSC_RPC",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "bsc-rpc.py"))


def extract(code):
    c = code[2:] if code.startswith("0x") else code
    if not c.startswith(PREFIX):
        raise ValueError("not a standard EIP-1167 minimal proxy (bad prefix)")
    impl = c[len(PREFIX):len(PREFIX) + 40]
    if len(impl) != 40 or any(ch not in "0123456789abcdef" for ch in impl):
        raise ValueError("implementation field is not exactly 40 hex chars")
    rest = c[len(PREFIX) + 40:]
    if not rest.startswith(SUFFIX):
        raise ValueError("suffix mismatch after implementation field")
    return "0x" + impl


def rpc(method, params):
    out = subprocess.run(["python3", BSC_RPC, method, json.dumps(params)],
                         capture_output=True, text=True, timeout=60)
    d = json.loads(out.stdout)
    if "result" not in d:
        raise RuntimeError("RPC failed: %r" % (d,)[:200])
    return d["result"]


def beacon_of(proxy):
    """EIP-1967 beacon address from the proxy's beacon storage slot."""
    raw = rpc("eth_getStorageAt", [proxy, BEACON_SLOT, "latest"])
    if not raw or len(raw) < 42:
        raise RuntimeError("no beacon slot value at %s" % proxy)
    beacon = "0x" + raw[-40:]
    if beacon == "0x" + "0" * 40:
        raise RuntimeError("beacon slot is zero (not a beacon proxy?)")
    return beacon


def main():
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == "--bytecode":
        code = args[1]
    elif len(args) == 2 and args[0] == "--beacon":
        try:
            beacon = beacon_of(args[1])
        except Exception as e:  # noqa: BLE001 - report, caller decides
            print("error:", e, file=sys.stderr)
            return 1
        print(beacon)
        try:
            raw = rpc("eth_call", [{"to": beacon,
                                    "data": "0x" + IMPL_SELECTOR}, "latest"])
            if raw and len(raw) >= 42:
                impl = "0x" + raw[-40:]
                if impl != "0x" + "0" * 40:
                    print(impl)
        except Exception as e:  # noqa: BLE001 - beacon alone is still useful
            print("warning: implementation() call failed: %s" % e,
                  file=sys.stderr)
        return 0
    elif len(args) == 1:
        code = rpc("eth_getCode", [args[0], "latest"])
    else:
        print("usage: proxy-impl.py <proxy-address> | --bytecode <hex> | "
              "--beacon <proxy-address>", file=sys.stderr)
        return 2
    if code in ("0x", "", None):
        print("no code at address", file=sys.stderr)
        return 1
    try:
        impl = extract(code)
    except ValueError as e:
        print("error:", e, file=sys.stderr)
        return 1
    impl_code = rpc("eth_getCode", [impl, "latest"])
    if impl_code in ("0x", "", None):
        print("warning: implementation %s has no code on chain" % impl,
              file=sys.stderr)
        return 1
    print(impl)
    return 0


if __name__ == "__main__":
    sys.exit(main())
