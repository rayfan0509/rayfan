#!/usr/bin/env python3
"""Universal calldata builder. THE ONLY path for building calldata.

Every project, every function goes through build_calldata() here. No
per-project encoder, no inline one-liner, no hand-typed hex, no exceptions.

Supported types: uintN (uint, uint8..uint256 -- all encode as one
32-byte word, range-checked to 2**bits), address, bool, uint256[],
address[]. uintN uses the same word layout as uint256; only the
range check differs.
Selector comes from keccak256.py in this directory.

Example:
    from abi import build_calldata
    data = build_calldata("fill(uint256[],uint256[],uint256)", [
        ("uint256[]", [59]),
        ("uint256[]", [11580605603962547214]),
        ("uint256", 1000000000000000),
    ])
"""
import re
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from keccak256 import selector as keccak_selector


def enc_uint(x, bits=256):
    x = int(x)
    if x < 0 or x >= 1 << bits:
        raise ValueError("uint%d out of range: %r" % (bits, x))
    return format(x, "064x")


def _uint_bits(t):
    """uintN bit width, or None. 'uint' == uint256."""
    if t == "uint":
        return 256
    if t.startswith("uint") and t[4:].isdigit():
        bits = int(t[4:])
        if 8 <= bits <= 256 and bits % 8 == 0:
            return bits
    return None


def enc_addr(a):
    s = a[2:] if a.startswith("0x") else a
    if len(s) != 40:
        raise ValueError("address must be 40 hex chars: %r" % (a,))
    int(s, 16)  # raises unless hex
    return "0" * 24 + s.lower()


def enc_bool(b):
    return enc_uint(1 if b else 0)


def _enc_value(t, v):
    bits = _uint_bits(t)
    if bits is not None:
        return enc_uint(v, bits)
    if t == "address":
        return enc_addr(v)
    if t == "bool":
        return enc_bool(v)
    raise ValueError("not a static type: %r" % (t,))


def encode(params):
    """params: list of (type, value). Returns hex body (no 0x, no selector)."""
    n = len(params)
    head_size = 32 * n
    head = []
    tail = []
    tail_offset = head_size
    for t, v in params:
        if _uint_bits(t) is not None or t in ("address", "bool"):
            head.append(_enc_value(t, v))
        elif t in ("uint256[]", "address[]"):
            head.append(enc_uint(tail_offset))
            elem = "uint256" if t == "uint256[]" else "address"
            body = enc_uint(len(v)) + "".join(_enc_value(elem, x) for x in v)
            tail.append(body)
            tail_offset += 32 * (1 + len(v))
        else:
            raise ValueError("unsupported type: %r" % (t,))
    return "".join(head) + "".join(tail)


def build_calldata(sig, params):
    # Expand type aliases only inside the argument list, preserving the name.
    name, opening, types = sig.partition("(")
    canonical = name + opening + re.sub(r"\buint\b", "uint256", types)
    sel = keccak_selector(canonical)
    if len(sel) != 8:
        raise ValueError("bad selector for %r: %r" % (sig, sel))
    return "0x" + sel + encode(params)
