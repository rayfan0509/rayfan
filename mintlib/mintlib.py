#!/usr/bin/env python3
"""Shared mint-execution primitives for custodial-wallet (baw) minting.

One copy of the shared logic, imported by every project script. A project
script holds only its own config (addresses, function, params) and flow;
it never re-implements anything in this module.

Bug classes this module owns:
  1. Preview risks: baw returns `risks` as a dict of EMPTY collections
     when there is NO risk. Truthiness of the dict is True, so `if risks:`
     blocks a clean preview. Only non-empty entries count.
  2. Balance reserve: a hardcoded or multiplied reserve false-blocks
     affordable mints when gas rises. Reserve = observed single-tx gas
     x LIVE gas price, no multiplier. The preview simulation (real
     balance) is the final affordability check.
  3. Price-derived params: a minTokensOut / price computed from a
     pre-open constant breaks once the pool opens. Such parameters are
     re-derived live at execution time, never hardcoded.

Pure helpers are unit-testable; run `python3 mintlib.py` for the
self-test. The second half holds shared I/O wrappers: the baw CLI call,
BSC RPC calls, and receipt polling.

Environment:
  BAW_BIN        path to the baw CLI (default: ~/.local/bin/baw or PATH)
  BSC_RPC        path to a bsc-rpc.py-style helper (optional)
  FOURBYTE_CACHE path to the 4byte.directory selector cache
  MINTLIB_TZ_OFFSET_HOURS  log timestamp UTC offset (default: local time)
"""
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from datetime import datetime, timedelta, timezone

GAS_PER_TX = 200000  # observed mint tx ~160k gas; 200k is the rounded-up cap

_TZ_OFF = os.environ.get("MINTLIB_TZ_OFFSET_HOURS")
LOG_TZ = (timezone(timedelta(hours=float(_TZ_OFF))) if _TZ_OFF
          else datetime.now().astimezone().tzinfo)


def ts_now():
    """Timestamp for one log line: 'MM-DD HH:MM:SS.mmm' (log timezone)."""
    now = datetime.now(LOG_TZ)
    return now.strftime("%m-%d %H:%M:%S.") + "%03d" % (now.microsecond // 1000)


def _nonempty(v):
    """True only if a value actually contains something."""
    if v is None:
        return False
    if isinstance(v, bool):
        return v
    if isinstance(v, (list, tuple, set, dict)):
        return len(v) > 0 and any(_nonempty(x) for x in (
            v.values() if isinstance(v, dict) else v))
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return len(v) > 0
    return True


def real_risks(risks):
    """Return the list of actual risk entries in a baw `risks` field.

    `risks` may be a dict {"addresses": {...}, "riskDetails": [...],
    "riskBehaviors": [...]} or a plain list. An empty structure --
    every collection empty -- means NO risk, even though the dict
    itself is truthy. Only non-empty entries are returned.
    """
    if risks is None:
        return []
    if isinstance(risks, list):
        return [x for x in risks if _nonempty(x)]
    if isinstance(risks, dict):
        out = []
        for key in ("riskDetails", "riskBehaviors"):
            v = risks.get(key)
            if isinstance(v, list):
                out.extend(x for x in v if _nonempty(x))
            elif _nonempty(v):
                out.append(v)
        addr = risks.get("addresses")
        if isinstance(addr, dict):
            out.extend(k for k, v in addr.items() if _nonempty(v))
        elif _nonempty(addr):
            out.append(addr)
        return out
    return [risks] if _nonempty(risks) else []


def has_real_risks(risks):
    return len(real_risks(risks)) > 0


def preview_argv(chain, wallet_addr, to, value, data, gas_limit=None):
    """Build the `baw contract-call preview` argv -- the ONE place that
    knows the preview command shape (claim tools
    both use it).

    gas_limit is an explicit simulation ceiling (baw --gasLimit,
    21000-15000000): the transaction is still simulated with it as the
    ceiling and the same value goes on chain verbatim if executed.
    Added after a post-mortem: previews were
    clean but every execute failed with the backend's 953401
    SERVICE_ERROR "simulation error";
    CLI version (baw 1.12.0 / skill 1.15.0, both latest), contract
    verification (a Sourcify-verified contract still failed)
    and our own code were all ruled out. The execute step re-simulates
    server-side and that simulation is the thing failing, so the only
    exposed knob that reaches it is the preview's gas ceiling. Unproven
    -- use it on a live fire (e.g. AGX402 21:00) with a fallback to an
    uncapped preview if the capped preview fails. None (default) keeps
    the old behavior exactly (backend estimates)."""
    argv = [
        "contract-call", "preview",
        "--binanceChainId", str(chain),
        "--from", wallet_addr,
        "--to", to,
        "--value", str(value),
        "--inputData", data]
    if gas_limit is not None:
        argv += ["--gasLimit", str(int(gas_limit))]
    argv += ["--json"]
    return argv


def parse_preview(raw):
    """Normalize a baw contract-call preview into one shape.

    baw previews come in two shapes: the BSC scripts read
    data.simulationResult.simulationCode, one script read
    data.simulationCode directly. Both are handled. Returns a dict
    with exactly these keys (missing pieces become defaults):
      ok, requestId, simulationCode, simulationError,
      balanceChanges, allowanceChanges, authorityChanges,
      riskDetails, riskBehaviors, riskAddresses, requireConfirmation
    `ok` is False when the preview call itself failed.
    """
    if not isinstance(raw, dict) or not raw.get("success"):
        err = ""
        if isinstance(raw, dict):
            err = raw.get("message") or raw.get("error") or ""
        return {"ok": False, "error": str(err)[:300]}
    d = raw.get("data") or raw
    sim = d.get("simulationResult") or {}
    risks = d.get("risks") or {}
    rd = real_risks(risks)
    return {
        "ok": True,
        "requestId": d.get("requestId"),
        "simulationCode": sim.get("simulationCode")
            or d.get("simulationCode") or d.get("simulation_code"),
        "simulationError": sim.get("simulationErrorDetail")
            or d.get("simulationErrorDetail"),
        "balanceChanges": sim.get("balanceChanges")
            or d.get("balanceChanges") or [],
        "allowanceChanges": sim.get("allowanceChanges")
            or d.get("allowanceChanges") or [],
        "authorityChanges": sim.get("authorityChanges")
            or d.get("authorityChanges") or [],
        "riskDetails": [x for x in rd],
        "riskBehaviors": (risks.get("riskBehaviors") or [])
            if isinstance(risks, dict) else [],
        "riskAddresses": (risks.get("addresses") or {})
            if isinstance(risks, dict) else {},
        "requireConfirmation": d.get("requireConfirmation",
                                      d.get("require_confirmation")),
    }


def gate_common(pv):
    """The preview checks shared by EVERY project gate.

    Returns (ok, reason). Checks: preview call ok, simulation clean
    (code "000000000"), no real risks, no allowance/authority changes,
    no App confirmation required. Project-specific balance-change
    rules stay in the project script's own gate -- they differ per
    project and are not shared logic.
    """
    if not pv.get("ok"):
        return False, "preview failed: %s" % pv.get("error", "")
    sim = pv.get("simulationCode")
    # Fail closed on a MISSING code (None) or any code other than exactly
    # "000000000": a success with no simulation result is absence of
    # evidence, not evidence of clean -- and every real baw preview
    # carries "000000000" (past logs, /13). The
    # pre- version also passed None and "0", which no live
    # preview ever returned; the project gates (free-claim,
    # mint-onepass) already require exactly "000000000".
    if sim != "000000000":
        return False, "simulation not clean: code=%s detail=%s" % (
            sim, pv.get("simulationError"))
    if pv.get("riskDetails"):
        return False, "risks present: %s" % (pv["riskDetails"],)[:300]
    if pv.get("allowanceChanges"):
        return False, "allowance changes present"
    if pv.get("authorityChanges"):
        return False, "authority changes present"
    if pv.get("requireConfirmation"):
        return False, "preview requires confirmation, stopping"
    return True, "simulation clean (code %s), no confirmation, no risks" % sim


def amount_close(delta, expected, rel_num=1, rel_den=10**9):
    """True when a previewed balance change equals the expected amount
    within float64 serialization error.

    baw delivers large amounts in exponent notation (e.g. 7.5e25) and
    JSON parses them as float64, which cannot represent them exactly:
    a true +75,000,000 TOKEN (7.5e25 wei) arrived as
    74999999999999999278579712 -- off by 7.2e8 wei (~1e-17 relative).
    Exact == on such amounts is therefore WRONG and blocks clean
    previews (a dry-run proved it;
    the .com project scripts exact check had the same latent bug).
    Use integer math: |delta - expected| / |expected| <= 1e-9 -- far
    above float error (~2e-16), far below any real discrepancy (a
    wrong share count differs by a whole share, a tax by percent).
    Non-integral / non-int deltas fail closed. expected 0 needs exact 0.
    A negative expected (e.g. a native spend -value) compares against
    |expected|: the pre- version compared against the signed
    expected, so ANY negative expected -- even an exact match -- returned
    False. No live caller passed a negative expected yet, but the shared
    helper must not be a landmine for the next gate that does.
    """
    if not isinstance(delta, int) or not isinstance(expected, int):
        return False
    if expected == 0:
        return delta == 0
    return abs(delta - expected) * rel_den <= abs(expected) * rel_num


def gas_reserve_wei(gas_price_wei, tx_count=1, gas_per_tx=GAS_PER_TX):
    """Gas reserve for `tx_count` transactions, grounded in observed
    cost: one mint tx is ~160k gas, so 200k x live gas price, NO
    multiplier. An inflated reserve only causes false blocks."""
    return tx_count * gas_per_tx * int(gas_price_wei)


def affordability(balance_wei, cost_wei, gas_price_wei, tx_count=1):
    """(affordable, reserve_wei, shortfall_wei).

    affordable when balance >= cost + reserve. shortfall is how much
    is missing (0 when affordable). The preview simulation is the
    final affordability check; this guard only stops obviously
    unaffordable attempts early.
    """
    reserve = gas_reserve_wei(gas_price_wei, tx_count)
    need = int(cost_wei) + reserve
    bal = int(balance_wei)
    return (bal >= need, reserve, max(0, need - bal))


def uniswap_v2_amount_out(amount_in_wei, reserve_in_wei, reserve_out_wei):
    """Uniswap V2 getAmountOut: (in * 997 * reserveOut) /
    (reserveIn * 1000 + in * 997). 0.3% fee, integer math."""
    amount_in = int(amount_in_wei)
    reserve_in = int(reserve_in_wei)
    reserve_out = int(reserve_out_wei)
    if amount_in <= 0 or reserve_in <= 0 or reserve_out <= 0:
        return 0
    return (amount_in * 997 * reserve_out) // (
        reserve_in * 1000 + amount_in * 997)


def min_tokens_out(amount_out_wei, slippage_bps=500):
    """minTokensOut from a live-computed output: 100% - slippage.
    Default 500 bps = 5% slippage (95% of expected output)."""
    return int(amount_out_wei) * (10000 - int(slippage_bps)) // 10000


def min_tokens_out_fixed(per_share_wei, shares, slippage_bps=100):
    """minTokensOut for a FIXED-rate (pre-open) mint: shares x
    per-share x (100% - slippage). Default 100 bps = 1% (99%)."""
    return int(per_share_wei) * int(shares) * (10000 - int(slippage_bps)) // 10000


# ---------------------------------------------------------------- baw ---

BAW_BIN = os.environ.get("BAW_BIN") or os.path.expanduser("~/.local/bin/baw")
if not os.path.exists(BAW_BIN):
    BAW_BIN = shutil.which("baw") or "baw"


def run_baw(args, baw_dir=None, timeout=120):
    """Run the baw CLI. Returns (returncode, stdout, stderr).

    baw_dir selects the wallet session (BINANCE_BAW_DIR); None means
    the default session. ~/.local/bin is prepended to PATH so the
    binary is found the same way in every script. A timeout returns
    (1, "", "timeout").
    """
    env = dict(os.environ)
    if baw_dir:
        env["BINANCE_BAW_DIR"] = os.path.expanduser(baw_dir)
    env["PATH"] = os.path.expanduser("~/.local/bin") + ":" + env.get("PATH", "")
    try:
        p = subprocess.run([BAW_BIN] + args, capture_output=True,
                           text=True, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 1, "", "timeout"
    return p.returncode, p.stdout, p.stderr


def parse_baw_json(stdout):
    """Parse baw JSON output. Falls back to extracting the first {...}
    block when the output has leading/trailing junk; None when there
    is no JSON at all."""
    try:
        return json.loads(stdout)
    except ValueError:
        m = re.search(r"\{.*\}", stdout, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except ValueError:
                return None
        return None


def baw_json(args, baw_dir=None, timeout=180):
    """baw call returning the parsed JSON dict. Unparseable output
    becomes {"_raw_stdout": ..., "_raw_stderr": ..., "success": False}
    so callers can still report what happened."""
    _rc, out, err = run_baw(args, baw_dir, timeout)
    try:
        return json.loads(out)
    except Exception:
        return {"_raw_stdout": out[-2000:], "_raw_stderr": err[-2000:],
                "success": False}


# ------------------------------------------- execute retry policy (bug 4) ---
# Bug class 4: a CLEAN preview does not
# guarantee the execute lands. `baw contract-call execute` re-simulates
# on the service side, and the service can refuse with
#   {"success": false, "error": {"code": 953401, "name": "SERVICE_ERROR",
#    "message": "simulation error"}}
# even while the preview keeps passing with the exact amount. The 22:00
# run fired on time (22:00:02), previews clean 3x, executes blocked 3x
# (22:00:02/05/08), zero on-chain; the free 500 were gone by 22:00:55.
# There is NO alternate execution route (execute takes only a requestId,
# and raw signing is impossible through the custodial wallet) -- the only
# levers are (a) telling a transient service failure from a final chain
# failure, and (b) how long the retry window stays open. The policy:
# retry a transient execute failure with a FRESH preview (new requestId)
# while the window lasts; the fresh preview is the stop sensor -- once
# the sale is over it reverts, the gate blocks, and the loop stops, so a
# long window costs nothing but time and can never spend gas on a dead
# sale. A 'final' error stops that wallet at once. Classification errors
# are harmless here: at most one extra free preview, because the next
# preview -- not the classification -- decides whether the loop goes on.
EXECUTE_RETRY_WINDOW_S = 60.0   # keep retrying transient execute failures this long after first fire
EXECUTE_RETRY_INTERVAL_S = 1.0  # pause between retry rounds (a round already costs ~3s of preview+execute)
EXECUTE_MAX_ATTEMPTS = 25       # safety cap on retry rounds

TRANSIENT_EXECUTE_CODES = {953401}  # baw SERVICE_ERROR "simulation error"

_TRANSIENT_EXECUTE_WORDS = (
    "simulation error", "service error", "service unavailable",
    "temporarily", "try again", "timeout", "timed out", "connection",
    "network", "rate limit", "too many requests", "internal error",
    "bad gateway", "overloaded",
)
_FINAL_EXECUTE_WORDS = (
    "revert", "already claimed", "already minted", "sold out",
    "insufficient", "invalid identity", "not started", "mint ended",
    "mint closed", "execution reverted", "allowance", "out of gas",
)


def parse_execute_error(error):
    """Normalize a baw execute failure into (code, name, message).
    Accepts the parsed error dict, the raw output string (execute_preview
    returns the raw output when success is false, and outputs are
    truncated), or anything else (unknown -> (None, "", ""))."""
    if isinstance(error, dict):
        inner = error.get("error")
        if isinstance(inner, dict):
            return (inner.get("code"), inner.get("name") or "",
                    inner.get("message") or "")
        return (error.get("code"), error.get("name") or "",
                error.get("message") or "")
    if isinstance(error, str):
        s = error.strip()
        if s:
            try:
                return parse_execute_error(json.loads(s))
            except ValueError:
                return (None, "", s)
    return (None, "", "")


def classify_execute_error(error):
    """Classify a baw contract-call execute failure.
    Returns (kind, detail) with kind 'transient' | 'final' | 'unknown'.
    - 'transient': service-side failure, worth retrying with a fresh
      preview (new requestId). Includes code 953401 and transport/
      overload wording. A stale requestId is transient too: a fresh
      preview fixes it.
    - 'final': the call itself cannot succeed on-chain (revert wording,
      already claimed / sold out). Retrying is pointless -- stop.
    - 'unknown': anything else. Treated as transient, bounded by the
      retry window; the fresh-preview gate is the real stop sensor."""
    code, name, message = parse_execute_error(error)
    if code in TRANSIENT_EXECUTE_CODES:
        return ("transient", f"{code} {name}: {message}".strip())
    text = f"{name} {message}".lower()
    if any(w in text for w in _FINAL_EXECUTE_WORDS):
        return ("final", f"{code} {name}: {message}".strip())
    if (name or "").upper() == "SERVICE_ERROR" or any(
            w in text for w in _TRANSIENT_EXECUTE_WORDS):
        return ("transient", f"{code} {name}: {message}".strip())
    if "requestid" in text and ("expir" in text or "invalid" in text):
        return ("transient", f"{code} {name}: {message}".strip())
    return ("unknown", f"{code} {name}: {message}".strip() or "unknown execute error")


def classify_execute_result(res):
    """Classify ONE execute_preview result for the retry loop.

    Returns (kind, detail) with kind:
      'broadcasted' -- ok + status BROADCASTED: done, poll the receipt.
      'ok-not-broadcast' -- ok but another status (e.g.
        PENDING_CONFIRMATION, waiting on a Binance App tap): the request
        is LIVE in the backend. Re-firing it with a fresh preview would
        risk a DOUBLE execution once the first one is confirmed, so it
        must never be retried; the wallet is reported as blocked, never
        as success. (project scripts  already handles this
        correctly: wait + verify on-chain, never re-fire. the claim tool
        and the mint tool classified it 'unknown' -- classify_execute_
        error saw no error field -- and the loop re-executed it.)
      otherwise the classify_execute_error kind ('transient' | 'final' |
      'unknown') for a failed execute.
    """
    if isinstance(res, dict) and res.get("ok"):
        if res.get("status") == "BROADCASTED":
            return ("broadcasted",
                    "broadcasted tx=%s" % (res.get("txHash"),))
        return ("ok-not-broadcast",
                "ok but status %s (not BROADCASTED)" % (res.get("status"),))
    kind, detail = classify_execute_error(
        res.get("error_obj") or res.get("error")
        if isinstance(res, dict) else res)
    return kind, detail


def should_retry_execute(kind, preview_ok, elapsed_s, attempts):
    """Shared execute-retry policy for the claim tool and project scripts.
    kind is classify_execute_error's kind; preview_ok is whether the
    fresh preview before the next attempt is clean; elapsed_s is seconds
    since the first execute attempt; attempts is rounds already run.
    Never retry a 'final' error, never retry on a blocked preview (the
    sale is over or the wallet is ineligible), never past the window or
    the attempt cap. Everything else retries."""
    if kind == "final":
        return False
    if not preview_ok:
        return False
    if elapsed_s >= EXECUTE_RETRY_WINDOW_S:
        return False
    if attempts >= EXECUTE_MAX_ATTEMPTS:
        return False
    return True


# Timeout for one baw preview/execute call. Normal latency is ~1.3-2.6s;
# 30s is >10x that. The old default (120s) let a hung service call eat
# a whole seconds-scale claim window in a single attempt.
BAW_CALL_TIMEOUT_S = 30


def execute_preview(request_id, baw_dir):
    """The ONE shared `baw contract-call execute` wrapper (the claim tool,
    the mint tool, project scripts, project scripts all call this;
    the per-script copies were removed  so the error shape and
    the timeout are fixed once, here). Returns {"ok", "status", "txHash",
    "orderId"} on success; on failure {"ok": False, "error": one-line
    "code name: message", "error_obj": {"code", "name", "message"}}.
    The old copies returned only a 300-char truncated raw string, which
    buried the code (953401) that decides retry vs stop."""
    _rc, out, err = run_baw(["contract-call", "execute",
                             "--requestId", request_id, "--json"],
                            baw_dir, timeout=BAW_CALL_TIMEOUT_S)
    d = parse_baw_json(out)
    if not isinstance(d, dict) or not d.get("success"):
        code, name, message = parse_execute_error(
            d if isinstance(d, dict) else (out or err))
        if code or name or message:
            short = " ".join(p for p in
                             (str(code) if code else "", name, message) if p)
        else:
            short = err or out[:300]
        return {"ok": False, "error": short,
                "error_obj": {"code": code, "name": name, "message": message}}
    dd = d.get("data", {})
    return {"ok": True, "status": dd.get("status"),
            "txHash": dd.get("txHash"), "orderId": dd.get("orderId")}


# ------------------------------------------------- preview retry policy ---
# Bug class 5 (proved by direct
# eth_call): a valid call's preview can transiently revert -- 3 of 4 baw
# previews reverted while the same calldata passed a direct eth_call.
# claim tools previewed ONCE and aborted the whole
# run on a flake (exit 2), leaving the retry to the outer cron. The fix:
# retry a preview up to 5 times, 1.2s apart, but ONLY for simulation
# flakes ("preview failed" / "simulation not clean"). A real gate block
# (risks, allowance, authority, App confirmation) returns at once --
# retrying it cannot help.
PREVIEW_RETRY_ATTEMPTS = 5
PREVIEW_RETRY_INTERVAL_S = 1.2


def _is_preview_flake(reason):
    return isinstance(reason, str) and (
        reason.startswith("preview failed")
        or reason.startswith("simulation not clean"))


def preview_with_retries(preview_fn, gate_fn, attempts=PREVIEW_RETRY_ATTEMPTS,
                         interval=PREVIEW_RETRY_INTERVAL_S, log=None,
                         final_check=None):
    """Run preview_fn() until gate_fn(pv) passes, retrying only
    simulation flakes. Returns (pv, ok, reason) of the last attempt.
    preview_fn takes no args (bind the wallet/params in a closure);
    gate_fn(pv) returns (ok, reason) like gate_preview.
    final_check (optional): a no-arg callable returning the final-error
    name (truthy) when the failure is a definitive on-chain rejection,
    else None. When it fires, retries stop at once -- a MINT_CLOSED /
    SoldOut / AlreadyClaimed revert will never pass on retry, and the
    old behaviour burned all 5 attempts on it (5x
    MINT_CLOSED per wallet, 24.4s of previews, while the sale was
    already gone)."""
    pv = ok = reason = None
    for attempt in range(1, attempts + 1):
        pv = preview_fn()
        ok, reason = gate_fn(pv)
        if log:
            log(f"preview attempt {attempt}: ok={ok} reason={reason}")
        if ok or not _is_preview_flake(reason):
            break
        if final_check is not None and attempt < attempts:
            try:
                final_reason = final_check()
            except Exception:  # noqa: BLE001 - diagnosis is best-effort
                final_reason = None
            if final_reason:
                if log:
                    log(f"preview final failure ({final_reason}) "
                        f"-- not retrying")
                break
        if attempt < attempts:
            time.sleep(interval)
    return pv, ok, reason


# ------------------------------------------------------------- BSC RPC ---

BSC_RPC_WRAPPER = os.environ.get("BSC_RPC", "")
BSC_RPC_URLS = ["https://bsc-dataseed.binance.org",
                "https://bsc.publicnode.com"]
BSC_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 "
          "Safari/537.36")

# 4byte.directory cache, shared with contract-funcs.py (same file,
# same format {selector: {"texts": [...], "ts": ...}}, 7-day TTL).
# Lookup failures are never cached, so a rate limit or outage is
# never mistaken for "no known signature".
FOURBYTE_CACHE_PATH = os.environ.get(
    "FOURBYTE_CACHE",
    os.path.join(os.path.expanduser("~"), ".cache", "fourbyte.json"))
FOURBYTE_CACHE_TTL = 7 * 24 * 3600
FOURBYTE_API = ("https://www.4byte.directory/api/v1/signatures/"
                "?hex_signature=0x")


def rpc_call(method, params, timeout=8, rounds=2):
    """Single BSC JSON-RPC call with RPC fallback and retries.
    Returns the result, or None. Private-first: the local failover
    wrapper (private helpers -> public, see tools/bsc-rpc.py); any
    failure falls through
    to the public loop unchanged.

    Timeouts are tight on purpose: healthy legs answer in 0.3-1.0s,
    and a generous budget let a single hung leg stall a 1s wait loop
    for minutes -- seconds-scale free windows do not wait. Worst case
    per call now: wrapper 8s + 2
    rounds x 2 URLs x 8s + 4 x 0.5s sleeps = ~42s. `timeout` is the
    per-leg budget (wrapper subprocess and each public URL); `rounds`
    is how many passes over the public URLs are tried."""
    try:
        if not BSC_RPC_WRAPPER:
            raise RuntimeError("no BSC_RPC wrapper configured")
        out = subprocess.run(
            ["python3", BSC_RPC_WRAPPER, method, json.dumps(params)],
            capture_output=True, text=True, timeout=timeout)
        d = json.loads(out.stdout)
        if isinstance(d, dict) and d.get("result") is not None:
            return d["result"]
    except Exception:  # noqa: BLE001 - fall through to public RPCs
        pass
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                          "params": params}).encode()
    for attempt in range(rounds):
        for url in BSC_RPC_URLS:
            req = urllib.request.Request(url, data=payload, headers={
                "Content-Type": "application/json", "User-Agent": BSC_UA})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    d = json.load(r)
                if "error" in d:
                    time.sleep(0.5)
                    continue
                return d.get("result")
            except Exception:  # noqa: BLE001 - try next RPC / round
                time.sleep(0.5)
    return None


def rpc_batch(calls):
    """One batch BSC RPC request via the bsc-rpc wrapper. Returns the
    list of response dicts, or None when the wrapper itself failed.
    A list with no successful result at all is also treated as
    failure: it carries only errors, and mapping those to None
    silently would hide a node outage as empty reads."""
    try:
        if not BSC_RPC_WRAPPER:
            return None
        out = subprocess.run(
            ["python3", BSC_RPC_WRAPPER, "batch", json.dumps(calls)],
            capture_output=True, text=True, timeout=40)
        d = json.loads(out.stdout)
        if isinstance(d, list) and any(
                isinstance(r, dict) and "result" in r for r in d):
            return d
    except Exception:  # noqa: BLE001 - caller falls back
        pass
    return None


def eth_call(to, data):
    return rpc_call("eth_call", [{"to": to, "data": data}, "latest"])


# ------------------------------------------- preview-failure diagnosis ---
# Lesson: a baw preview failure only ever says
# 351805 "execution reverted" -- it never says WHY. Ten identical
# generic failures filled the log (5 per wallet) and the root cause had
# to be hand-diagnosed afterwards (deadline variants, custom error
# selectors 0x398d4d32 / 0x04e22101) and was still never located. The
# script must diagnose at the moment of failure, with the same calldata
# from the same wallet, via a direct eth_call -- the revert data is the
# reason. (The complementary case also occurs:
# eth_call OK while previews revert = preview-layer flake, not a
# contract problem.)
ERROR_SELECTOR = "08c379a0"  # Error(string)


def parse_revert_data(data):
    """Decode an eth_call error payload. Returns a dict:
    {"kind": "custom_error", "selector": "0x........"} for a 4-byte
    custom error, {"kind": "error_string", "message": ...} for
    Error(string), {"kind": "empty"} for 0x/None, {"kind": "unknown",
    "data": ...} otherwise."""
    if not data or data in ("0x", ""):
        return {"kind": "empty"}
    d = data[2:] if data.startswith("0x") else data
    if len(d) >= 8 and d[:8] == ERROR_SELECTOR:
        try:
            body = bytes.fromhex(d[8:])
            if len(body) >= 64:
                n = int.from_bytes(body[32:64], "big")
                return {"kind": "error_string",
                        "message": body[64:64 + n].decode("utf-8", "replace")}
        except Exception:  # noqa: BLE001 - undecodable string
            pass
        return {"kind": "error_string", "message": "<undecodable>"}
    if len(d) >= 8:
        return {"kind": "custom_error", "selector": "0x" + d[:8]}
    return {"kind": "unknown", "data": data}


def _fourbyte_lookup(sel):
    """Resolve a 4-byte error selector to its text signatures via
    4byte.directory. Returns the list (possibly empty = the directory
    knows no signature), or None when the lookup itself failed."""
    sel = sel.lower().lstrip("0x")
    cache = {}
    try:
        with open(FOURBYTE_CACHE_PATH) as f:
            d = json.load(f)
        now = time.time()
        cache = {k: v for k, v in d.items()
                 if isinstance(v, dict)
                 and now - v.get("ts", 0) < FOURBYTE_CACHE_TTL}
    except Exception:  # noqa: BLE001 - cache read is best-effort
        cache = {}
    if sel in cache:
        return cache[sel].get("texts") or []
    try:
        req = urllib.request.Request(
            FOURBYTE_API + sel, headers={"User-Agent": BSC_UA})
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.load(r)
        texts = [x["text_signature"] for x in d.get("results", [])]
    except Exception:  # noqa: BLE001 - lookup failure is not a no-match
        return None
    cache[sel] = {"texts": texts, "ts": time.time()}
    try:
        os.makedirs(os.path.dirname(FOURBYTE_CACHE_PATH), exist_ok=True)
        with open(FOURBYTE_CACHE_PATH, "w") as f:
            json.dump(cache, f)
    except Exception:  # noqa: BLE001 - cache write is best-effort
        pass
    return texts


def eth_call_raw(to, data, from_addr=None):
    """eth_call that returns the raw JSON-RPC response dict (with
    'result' on success or 'error' on revert), so a revert's data stays
    visible instead of collapsing to None like eth_call does. Returns
    None only when no RPC answered at all."""
    tx = {"to": to, "data": data}
    if from_addr:
        tx["from"] = from_addr
    try:
        out = subprocess.run(
            ["python3", BSC_RPC_WRAPPER, "eth_call",
             json.dumps([tx, "latest"])],
            capture_output=True, text=True, timeout=20)
        d = json.loads(out.stdout)
        if isinstance(d, dict) and ("result" in d or "error" in d):
            return d
    except Exception:  # noqa: BLE001 - fall through to public RPCs
        pass
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                          "params": [tx, "latest"]}).encode()
    for url in BSC_RPC_URLS:
        req = urllib.request.Request(url, data=payload, headers={
            "Content-Type": "application/json", "User-Agent": BSC_UA})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.load(r)
            if isinstance(d, dict) and ("result" in d or "error" in d):
                return d
        except Exception:  # noqa: BLE001 - try next RPC
            continue
    return None


def diagnose_preview_failure(to, data, from_addr=None):
    """Explain a baw preview failure with a direct eth_call of the same
    calldata from the same wallet (from matters: the revert can depend
    on the caller's state, e.g. already-claimed checks). Returns a
    one-line diagnosis string for the log:
    - eth_call succeeds  -> the preview was a flake, not a contract
      revert.
    - eth_call reverts with a custom error -> the selector (+ 4byte name
      when known) is the reason; the failure is real, not a flake.
    - eth_call returns nothing -> the node path failed; inconclusive."""
    resp = eth_call_raw(to, data, from_addr)
    if resp is None:
        return ("diag: eth_call unreachable (no RPC answered) "
                "-- inconclusive")
    if "result" in resp and resp.get("result") is not None:
        return ("diag: eth_call OK (returndata %s) -- preview was a "
                "flake, not a contract revert" % (resp["result"][:66],))
    err = resp.get("error") or {}
    # Node error shapes vary: data may sit in error.data (hex string)
    # or inside the message ("execution reverted: 0x...").
    raw = err.get("data")
    if not raw:
        m = err.get("message") or ""
        mm = re.search(r"0x[0-9a-fA-F]{8,}", m)
        raw = mm.group(0) if mm else None
    parsed = parse_revert_data(raw)
    if parsed["kind"] == "custom_error":
        texts = _fourbyte_lookup(parsed["selector"][2:])
        if texts:
            return ("diag: eth_call reverted, custom error %s = %s "
                    "(4byte)" % (parsed["selector"], texts[0]))
        if texts is not None:
            return ("diag: eth_call reverted, custom error %s "
                    "(no 4byte match)" % parsed["selector"])
        return ("diag: eth_call reverted, custom error %s "
                "(4byte lookup failed)" % parsed["selector"])
    if parsed["kind"] == "error_string":
        return "diag: eth_call reverted, Error(%s)" % parsed["message"]
    if parsed["kind"] == "empty":
        return ("diag: eth_call reverted with no data "
                "(code %s)" % (err.get("code"),))
    return "diag: eth_call reverted, unparsed error %r" % (err,)[:200]


# Revert reasons that mean the SALE/CLAIM STATE itself rejects the call.
# Retrying them cannot help -- the state only changes when someone else's
# transaction changes it (and for a sold-out / closed sale, never).
# Names come from Error(string) messages and 4byte-resolved custom errors;
# selectors are the same errors when 4byte has no name for them.
# NotStarted is final here on purpose: previews only run after a
# --wait-until has fired, so the chain clock already says "open" -- a
# NotStarted then means the contract disagrees with the clock (manual
# start() not flipped), and the 5x retry window (~6s) is not a wait
# strategy; manual flips belong to --wait-open resident waiting.
FINAL_PREVIEW_ERROR_NAMES = {
    "MINT_CLOSED", "MintClosed", "SaleClosed", "SOLD_OUT", "SoldOut",
    "FreeSoldOut", "AlreadyClaimed", "FreeAlreadyClaimed", "AlreadyMinted",
    "QuotaExceeded", "NotStarted", "MintNotStarted", "SaleNotStarted",
    "NOT_STARTED",
    "NotOpen", "InvalidOperation", "NoAgentId", "FreeGone", "PaidGone",
    "NoShares", "SaleNotOpen", "ClaimClosed", "AlreadyOpen",
    "AlreadyCheckedInToday", "CLOSED",
    # CLOSED: a closed-state revert string seen live; the word alone
    # is the whole reason.
}
FINAL_PREVIEW_ERROR_SELECTORS = {
    "0x04e22101",  # QuotaExceeded
    "0x398d4d32",  # InvalidOperation
    "0x6f312cbd",  # NotStarted
    "0xf947691f",  # NoAgentId
    # Session/check-in errors (source-read, Sourcify exact_match --
    # 4byte knows none of these, so the selectors are the only key):
    "0xa6d51943",  # AlreadyCheckedInToday(uint256,uint256)
    "0xdb2e1063",  # NothingToClaim(uint256,uint256)
    "0x1be5cb2f",  # NonceUsed(uint256)
    "0x07185d51",  # VoucherExpired(uint256)
    "0xe89f8179",  # NotAgentIdHolder(address)
    "0xd3d0f659",  # InvalidSessionKey(address)
    "0x026ad24b",  # SessionKeyTaken(address,address)
    # Sale-state errors (source-read, Sourcify exact_match;
    # 4byte knows none of these either):
    "0x49084b94",  # MintEnded()
    "0x589ed34b",  # MintClosed()
    "0x06290e4e",  # MintNotStarted()
    "0x236394f4",  # FreeSoldOut()
    "0xdddca41c",  # FreeAlreadyClaimed()
    "0x7e255f80",  # PaidNotStarted()
    "0x569e8c11",  # IncorrectPayment()
    "0xf58f733a",  # SupplyCapExceeded()
    "0x178423dd",  # InvalidIdentity()
    "0x545df3e4",  # NOT_STARTED()
    # NOTE: StaleQuote() is deliberately NOT here -- it is a transient
    # race that callers retry on purpose (fresh read each attempt).
}


def diagnose_final_failure(to, data, from_addr=None):
    """Run diagnose_preview_failure and say whether the revert is a
    definitive state rejection. Returns the error name/selector (truthy)
    when final, else None (flake / inconclusive -- keep retrying).
    Cost is one eth_call (~1s) plus a cached 4byte lookup; only called
    on an already-failed preview, where it saves up to 4 futile
    retries (~10s+ of previews)."""
    diag = diagnose_preview_failure(to, data, from_addr)
    if "eth_call OK" in diag:
        return None
    m = re.search(r"Error\(([^)]+)\)", diag)
    if m and m.group(1).strip() in FINAL_PREVIEW_ERROR_NAMES:
        return m.group(1).strip()
    m = re.search(r"custom error (0x[0-9a-fA-F]{8})", diag)
    if m:
        sel = m.group(1).lower()
        if sel in FINAL_PREVIEW_ERROR_SELECTORS:
            return sel
        nm = re.search(r"custom error 0x[0-9a-fA-F]{8} = ([A-Za-z0-9_]+)",
                       diag)
        if nm and nm.group(1) in FINAL_PREVIEW_ERROR_NAMES:
            return nm.group(1)
        # A named custom error outside the set, or an unknown selector,
        # stays inconclusive (keep retrying -- it may be a preview-layer
        # artifact, not a state rejection).
    return None


def eth_balance(addr):
    v = rpc_call("eth_getBalance", [addr, "latest"])
    if v is None:
        return None
    try:
        return int(v, 16)
    except ValueError:
        return None


_HEX8 = re.compile(r"[0-9a-fA-F]{8}")


def norm_selector(selector):
    """Normalize a 4-byte function selector to BARE lowercase hex (8 chars,
    no 0x prefix). Accepts either form -- "ab50f1d8" or "0xab50f1d8" --
    and RAISES ValueError on anything else ("0x0x..." double prefix,
    wrong length, non-hex).

    Why this exists ( a past paid mint): the codebase carried TWO
    opposite conventions at once -- mintlib.verify_read wanted selectors
    WITH 0x, while claim-bnb / transfer-erc20 / btc-paid-fire built
    "0x" + bare selectors. btc-paid-fire.py defined SEL with 0x AND
    prepended "0x" again, so every read built "0x0x..." calldata and
    silently returned None for two runs (~5 min lost; the paid round
    sold out meanwhile). Neither side validated at the boundary, and
    the failure was silent None from both directions. Every calldata
    builder in the shared layer goes through here; a bad selector fails
    LOUD at build time, never as a silent None at read time.
    """
    if not isinstance(selector, str):
        raise ValueError("selector must be str, got %r" % (selector,))
    s = selector.strip()
    if s[:2].lower() == "0x":
        s = s[2:]
    if not _HEX8.fullmatch(s or ""):
        raise ValueError("bad selector (need 8 hex chars, got %r)"
                         % (selector,))
    return s.lower()


def build_calldata(selector, *words):
    """Program-built calldata: "0x" + 8-hex selector + ABI words.
    `words` are already-encoded 64-hex-char strings ("" for none).
    Accepts the selector bare or 0x-prefixed; raises on bad input.
    The result always has exactly one 0x prefix and even hex length --
    a "0x0x" can never be produced here.
    """
    sel = norm_selector(selector)
    body = "".join(words)
    if body and (len(body) % 64 != 0
                 or not re.fullmatch(r"[0-9a-fA-F]*", body)):
        raise ValueError("bad calldata words (need 64-hex chunks): %r"
                         % (body[:80],))
    out = "0x" + sel + body.lower()
    if len(out) % 2 != 0:
        raise ValueError("odd-length calldata: %r" % (out[:80],))
    return out


def verify_read(to, selector, wallet_addr):
    """View call selector(address). Returns int or None. Accepts the
    selector bare or 0x-prefixed (norm_selector); a malformed selector
    still returns None -- this is a read helper, not a builder."""
    try:
        sel = norm_selector(selector)
    except ValueError:
        return None
    data = "0x" + sel + wallet_addr.lower()[2:].rjust(64, "0")
    v = eth_call(to, data)
    if v is None:
        return None
    try:
        return int(v, 16)
    except ValueError:
        return None


def wait_condition_met(value, op, expected):
    """Pure comparison for a polled integer. op: eq/ne/lt/gt/le/ge."""
    if op == "eq":
        return value == expected
    if op == "ne":
        return value != expected
    if op == "lt":
        return value < expected
    if op == "gt":
        return value > expected
    if op == "le":
        return value <= expected
    if op == "ge":
        return value >= expected
    raise ValueError(f"unknown wait op: {op}")


def wait_for_read(to, data, word=0, expected=1, op="eq", interval=1.0,
                  timeout=300, log=None):
    """Poll eth_call(to, data) until the word at `word` satisfies `op`
    against `expected`, then return so the caller can fire immediately.
    Built for timed free rushes (a past timed launch : the free round
    lasted 13s; the claim script started 30s after open and never had
    a chance -- the fix is to start minutes early and poll, not to
    start at open and hope the scheduler is on time).

    Interval is the sleep between polls; a poll itself takes ~0.3-1s,
    so the real cadence is interval + poll time. Returns {"met",
    "polls", "elapsed", "error", "last_value"}. met is False on
    timeout, or after 15 consecutive unreadable polls (a bad selector
    reverts instead of returning a word, and a dead node can't win a
    rush -- fail loudly, never spin forever). log(msg) gets progress
    lines; a heartbeat is logged every 10 polls."""
    def _log(msg):
        if log is not None:
            log(msg)

    start = time.monotonic()
    deadline = start + float(timeout)
    polls = 0
    errors = 0
    last_value = None
    _log(f"wait-open: polling {data} word {word} {op} {expected} "
         f"every {interval}s (timeout {timeout}s)")
    while True:
        if time.monotonic() >= deadline:
            _log(f"wait-open TIMEOUT after {timeout}s ({polls} polls), "
                 f"last value={last_value}")
            return {"met": False, "polls": polls,
                    "elapsed": time.monotonic() - start,
                    "error": "timeout", "last_value": last_value}
        v = rpc_call("eth_call", [{"to": to, "data": data}, "latest"])
        polls += 1
        value = None
        if isinstance(v, str) and v.startswith("0x"):
            h = v[2:]
            try:
                words = [int(h[i:i + 64], 16)
                         for i in range(0, len(h), 64)]
                if 0 <= word < len(words):
                    value = words[word]
            except ValueError:
                value = None
        if value is None:
            errors += 1
            if errors >= 15:
                _log(f"wait-open ABORT: {errors} consecutive unreadable "
                     f"polls (last raw={str(v)[:80]})")
                return {"met": False, "polls": polls,
                        "elapsed": time.monotonic() - start,
                        "error": "unreadable", "last_value": last_value}
            time.sleep(interval)
            continue
        errors = 0
        last_value = value
        if wait_condition_met(value, op, expected):
            el = time.monotonic() - start
            _log(f"wait-open SATISFIED: value={value} after {polls} "
                 f"polls in {el:.1f}s")
            already = polls == 1
            if already:
                _log("wait-open LATE/ALREADY-OPEN: condition already met "
                     "on the FIRST poll -- the script started after open "
                     "(cron jitter ate the start buffer) or the sale "
                     "already opened; next time start 4-5 min early "
                     "so polling is already hot at open")
            return {"met": True, "polls": polls, "elapsed": el,
                    "error": None, "last_value": value,
                    "already_met": already}
        if polls % 10 == 0:
            _log(f"wait-open: still waiting ({polls} polls, "
                 f"{time.monotonic() - start:.0f}s elapsed, "
                 f"last value={last_value})")
        time.sleep(interval)


def wait_for_block_time(target_ts, interval=1.0, timeout=300, log=None,
                        on_near_end=None, near_end_secs=10):
    """Poll the latest block's timestamp until it reaches target_ts.
    For sales whose open is purely time-based (no view flips at open,
    e.g. a past launch : startTime is a constant, nothing on-chain
    changes at 20:00 except block.timestamp itself). The contract
    checks block.timestamp against startTime, so the chain's own clock
    is the exact open signal -- never the VM clock or the scheduler.
    Returns {"met", "polls", "elapsed", "error", "last_ts"}; met is
    False on timeout or after 15 consecutive unreadable block reads.

    on_near_end (optional): a fast read-only callable, invoked ONCE
    when the latest block timestamp comes within near_end_secs of
    target_ts and the open has not yet arrived (0 < target_ts - ts
    <= near_end_secs). It runs synchronously inside the poll loop --
    no thread, no shared state -- so keep it to one batched read
    (~1-2s). The loop resumes polling right after, so the wait still
    fires on the next poll; worst case the fire is delayed by exactly
    what the same read would have cost after the wait, and typically
    by nothing. a past launch : the claim tool passes its per-wallet
    pre-state read here, so the fire path is previews+executes only
    (~2s faster) with the same audit baseline -- the value is the
    wallet's own state, only its own tx changes it, so a read <10s
    before open is as fresh as one at fire time. The hook never runs
    when the wait starts already at/past open; the caller then falls
    back to reading after the wait, exactly as before. A hook
    exception is logged and ignored (best-effort); the wait itself
    is never aborted by it."""
    def _log(msg):
        if log is not None:
            log(msg)

    start = time.monotonic()
    deadline = start + float(timeout)
    polls = 0
    errors = 0
    last_ts = None
    _near_end_fired = False
    _log(f"wait-until: polling latest block timestamp until "
         f">={target_ts} every {interval}s (timeout {timeout}s)")
    while True:
        if time.monotonic() >= deadline:
            _log(f"wait-until TIMEOUT after {timeout}s ({polls} polls), "
                 f"last block ts={last_ts}")
            return {"met": False, "polls": polls,
                    "elapsed": time.monotonic() - start,
                    "error": "timeout", "last_ts": last_ts}
        blk = rpc_call("eth_getBlockByNumber", ["latest", False])
        polls += 1
        ts = None
        if isinstance(blk, dict):
            try:
                ts = int(blk.get("timestamp"), 16)
            except (TypeError, ValueError):
                ts = None
        if ts is None:
            errors += 1
            if errors >= 15:
                _log("wait-until ABORT: 15 consecutive unreadable "
                     "block reads")
                return {"met": False, "polls": polls,
                        "elapsed": time.monotonic() - start,
                        "error": "unreadable", "last_ts": last_ts}
            time.sleep(interval)
            continue
        errors = 0
        last_ts = ts
        if ts >= target_ts:
            el = time.monotonic() - start
            _log(f"wait-until SATISFIED: block ts={ts} after {polls} "
                 f"polls in {el:.1f}s")
            late_by = ts - target_ts
            if late_by >= 5:
                _log(f"wait-until LATE: first satisfied block ts is "
                     f"{late_by}s PAST open (target {target_ts}) -- the "
                     f"script started after open, cron jitter ate the "
                     f"start buffer; a 6-13s free window would already "
                     f"be gone. Next time start the claim job 4-5 min "
                     f"before open so polling is already hot at open "
                     f"(a past launch : started 19:00:28, block ts "
                     f"already +29s, on-chain 19:00:33 -- still made "
                     f"it only because that free pool lasted longer)")
            return {"met": True, "polls": polls, "elapsed": el,
                    "error": None, "last_ts": ts, "late_by": late_by}
        if (on_near_end is not None and not _near_end_fired
                and 0 < target_ts - ts <= near_end_secs):
            _near_end_fired = True
            _log(f"wait-until: near end ({target_ts - ts}s to open) -- "
                 f"running on_near_end hook")
            try:
                on_near_end()
            except Exception as exc:  # noqa: BLE001 -- hook is best-effort
                _log(f"wait-until: on_near_end hook failed ({exc}); "
                     f"caller falls back to reading after the wait")
        if polls % 10 == 0:
            _log(f"wait-until: still waiting ({polls} polls, "
                 f"{time.monotonic() - start:.0f}s elapsed, "
                 f"last block ts={last_ts})")
        time.sleep(interval)


# ------------------------------------------------------ receipt polling ---

def poll_receipt(get_receipt, tx, log=None, interval=3, first_polls=10,
                 speed_up=None, second_polls=30, timeout=None):
    """Poll for a transaction receipt; returns the receipt dict or None.

    get_receipt(tx) -> receipt dict or None (chain-specific read).
    If no receipt after first_polls * interval seconds the tx is
    genuinely stuck (rule of thumb: ~30s is 2-3 ETH blocks), so
    speed_up(tx) is called once when given, then polling continues
    for second_polls more rounds. log(msg) is optional; when given it
    records the receipt and the speed-up the same way every script
    used to.

    Wall-clock deadline ( fix): `timeout` is a real
    wall-clock budget in seconds from entry. Default None derives it
    from the old nominal value, (first_polls + second_polls) *
    interval -- e.g. free-claim's 150 polls x 1s is now a true 150s
    cap, instead of 150 polls x (1s sleep + an unbounded RPC read),
    which ran to several hundred seconds when the node was slow. A
    non-positive derived nominal disables the cap (interval=0 in
    tests); an explicit timeout of 0 means "don't wait". The deadline
    is checked before every sleep and poll, and each sleep is capped
    at the remaining time, so the loop stops on time; a single slow
    get_receipt can still overrun by one poll, so the bound is
    timeout + one poll -- rpc_call's own tightened timeouts keep that
    overrun bounded (~42s worst case). On timeout the function
    returns None, exactly as before.

    Speed-up trigger: count-based as before (after first_polls
    completed polls) OR time-based (elapsed >= first_polls *
    interval), whichever first -- the ~30s intent survives slow RPCs
    that stretch the poll count. It still fires at most once, and
    never on the timeout path (the deadline wins when the node is
    unreadable and time is up).
    """
    def _log(msg):
        if log is not None:
            log(msg)

    start = time.monotonic()
    if timeout is None:
        nominal = (first_polls + second_polls) * interval
        timeout = nominal if nominal > 0 else None
    deadline = (start + float(timeout)) if timeout is not None else None
    polls_done = 0
    sped_up = False
    for round_no, polls in ((1, first_polls), (2, second_polls)):
        for _ in range(polls):
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _log("receipt not seen after %.1fs wall-clock "
                         "(timeout %ss)"
                         % (time.monotonic() - start, timeout))
                    return None
                time.sleep(min(interval, remaining))
            else:
                time.sleep(interval)
            rec = get_receipt(tx)
            polls_done += 1
            if rec:
                _log("receipt status=%s block=%s"
                     % (rec.get("status"), rec.get("blockNumber")))
                return rec
            if (round_no == 1 and not sped_up and speed_up is not None
                    and (polls_done >= first_polls
                         or time.monotonic() - start
                         >= first_polls * interval)):
                sped_up = True
                _log("no receipt after ~%ds, speeding up gas (HIGH)"
                     % (first_polls * interval))
                up = speed_up(tx)
                _log("speed-up returned: %s" % json.dumps(up)[:400])
    _log("receipt not seen after %.1fs wall-clock"
         % (time.monotonic() - start))
    return None


if __name__ == "__main__":
    # Self-test against numbers verified live on .
    # 1. Empty risks structure = NO risk (the a past launch bug).
    assert real_risks({"addresses": {}, "riskDetails": [],
                       "riskBehaviors": []}) == []
    assert not has_real_risks({"addresses": {}, "riskDetails": [],
                               "riskBehaviors": []})
    assert real_risks({"riskDetails": ["x"]}) == ["x"]
    assert has_real_risks(["phishing"])
    assert real_risks(None) == []
    # 2. parse_preview handles both shapes, and the empty-risks shape.
    flat = {"success": True, "data": {"simulationCode": "000000000",
            "risks": {"addresses": {}, "riskDetails": [],
                      "riskBehaviors": []}}}
    p = parse_preview(flat)
    assert p["ok"] and p["simulationCode"] == "000000000"
    assert p["riskDetails"] == []
    assert gate_common(p)[0] is True
    nested = {"success": True, "data": {"simulationResult": {
        "simulationCode": "000000000"},
        "risks": {"riskDetails": ["a"]}}}
    p2 = parse_preview(nested)
    assert p2["riskDetails"] == ["a"]
    assert gate_common(p2)[0] is False
    # 3. Reserve: 200k gas x live price, no multiplier.
    #    : 11.45 gwei -> 0.002289 ETH.
    assert gas_reserve_wei(11_450_000_000) == 200000 * 11_450_000_000
    ok, reserve, short = affordability(4_718_460_121_810_857,
                                       2_520_643_198_609_300,
                                       11_450_000_000)
    assert reserve == 2_290_000_000_000_000
    assert ok is False and short == 92_183_076_798_443
    # 4. AMM output matches the 23:18 live read: 0.002521 ETH in,
    #    reserves 68,459,283 AGI / 8.4219 WETH -> 20,422 AGI out.
    out = uniswap_v2_amount_out(2_520_643_198_609_300,
                                8_421_900_000_000_000_000,
                                68_459_283_000_000_000_000_000_000)
    assert 20_400 * 10 ** 18 < out < 20_450 * 10 ** 18, out
    assert min_tokens_out(out) == out * 95 // 100
    assert min_tokens_out_fixed(11000 * 10 ** 18, 5) == 54450 * 10 ** 18
    # 5. parse_baw_json: clean JSON, junk-wrapped JSON, no JSON.
    assert parse_baw_json('{"success": true}') == {"success": True}
    assert parse_baw_json('noise\n{"a": 1}\ntail') == {"a": 1}
    assert parse_baw_json('no json here') is None
    # 6. poll_receipt with fakes (interval=0 so the test is instant).
    calls = {"n": 0, "sped": 0}

    def _get_fast(tx):
        calls["n"] += 1
        return {"status": "0x1", "blockNumber": "0x10"} if calls["n"] >= 2 else None
    rec = poll_receipt(_get_fast, "0xabc", interval=0, first_polls=5)
    assert rec and rec["status"] == "0x1" and calls["sped"] == 0

    def _get_slow(tx):
        calls["n"] += 1
        return {"status": "0x1", "blockNumber": "0x11"} if calls["n"] >= 12 else None

    def _up(tx):
        calls["sped"] += 1
        return {"ok": True}
    calls["n"] = 0
    rec = poll_receipt(_get_slow, "0xabc", interval=0, first_polls=10,
                       speed_up=_up, second_polls=30)
    assert rec and calls["sped"] == 1
    calls["n"] = 0
    calls["sped"] = 0
    rec = poll_receipt(lambda tx: None, "0xabc", interval=0, first_polls=3,
                       speed_up=_up, second_polls=2)
    assert rec is None and calls["sped"] == 1
    # 6b. poll_receipt wall-clock deadline ( fix): 200 polls
    # of a 0.05s read would take ~10s; a 0.2s budget must stop it
    # early, while the fast path still returns a receipt at once.
    _t0 = time.monotonic()

    def _never(tx):
        time.sleep(0.05)
        return None
    rec = poll_receipt(_never, "0xabc", interval=0.01,
                       first_polls=100, second_polls=100, timeout=0.2)
    assert rec is None and time.monotonic() - _t0 < 0.6
    calls["n"] = 0
    rec = poll_receipt(_get_fast, "0xabc", interval=0.01,
                       first_polls=100, second_polls=100, timeout=150)
    assert rec and rec["status"] == "0x1" and calls["n"] == 2
    # 7. Timestamp format: MM-DD HH:MM:SS.mmm
    assert re.fullmatch(r"\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}",
                        ts_now()), ts_now()
    # 8. wait_condition_met truth table.
    assert wait_condition_met(1, "eq", 1)
    assert not wait_condition_met(1, "eq", 2)
    assert wait_condition_met(2, "gt", 1) and wait_condition_met(0, "lt", 1)
    assert wait_condition_met(1, "ge", 1) and wait_condition_met(1, "le", 1)
    assert wait_condition_met(1, "ne", 2)
    # 9. wait_for_read with a fake rpc_call: flips true on the 3rd poll,
    #    never flips (timeout), and unreadable polls (abort after 15).
    _orig_rpc = rpc_call
    _n = [0]

    def _fake_flip(method, params, timeout=30, rounds=3):
        _n[0] += 1
        return "0x" + ("%064x" % (1 if _n[0] >= 3 else 0))
    globals()["rpc_call"] = _fake_flip
    try:
        r = wait_for_read("0x" + "00" * 20, "0x1f2698ab",
                          interval=0, timeout=10)
        assert r["met"] and r["polls"] == 3, r
    finally:
        globals()["rpc_call"] = _orig_rpc

    def _fake_never(method, params, timeout=30, rounds=3):
        return "0x" + ("%064x" % 0)
    globals()["rpc_call"] = _fake_never
    try:
        r = wait_for_read("0x" + "00" * 20, "0x1f2698ab",
                          interval=0.01, timeout=0.05)
        assert not r["met"] and r["error"] == "timeout", r
    finally:
        globals()["rpc_call"] = _orig_rpc

    def _fake_none(method, params, timeout=30, rounds=3):
        return None
    globals()["rpc_call"] = _fake_none
    try:
        r = wait_for_read("0x" + "00" * 20, "0x1f2698ab",
                          interval=0, timeout=60)
        assert not r["met"] and r["error"] == "unreadable" \
            and r["polls"] == 15, r
    finally:
        globals()["rpc_call"] = _orig_rpc
    # 10. wait_for_block_time with a fake rpc_call (block ts climbs 2s
    #     per poll; a far target times out).
    _ts = [1794311990]

    def _fake_block(method, params, timeout=30, rounds=3):
        _ts[0] += 2
        return {"timestamp": hex(_ts[0]), "number": "0x1"}
    globals()["rpc_call"] = _fake_block
    try:
        r = wait_for_block_time(1794312000, interval=0, timeout=10)
        assert r["met"] and r["last_ts"] >= 1794312000, r
        r = wait_for_block_time(1794313000, interval=0.01, timeout=0.05)
        assert not r["met"] and r["error"] == "timeout", r
    finally:
        globals()["rpc_call"] = _orig_rpc
    # 11. Execute-error classification (a past launch :
    #     verbatim 953401 SERVICE_ERROR from the claim log) + retry policy.
    err953401 = {"success": False, "error": {"code": 953401,
                 "name": "SERVICE_ERROR", "message": "simulation error"}}
    assert parse_execute_error(err953401) == (
        953401, "SERVICE_ERROR", "simulation error")
    assert classify_execute_error(err953401)[0] == "transient"
    # execute_preview returns the raw output string on failure -- the
    # same JSON as a string must classify identically.
    assert classify_execute_error(
        '{"success": false, "error": {"code": 953401, '
        '"name": "SERVICE_ERROR", "message": "simulation error"}}'
    )[0] == "transient"
    assert classify_execute_error(
        {"error": {"code": 0, "name": "X",
                   "message": "execution reverted: FreeSoldOut"}})[0] == "final"
    assert classify_execute_error(
        {"error": {"code": 0, "name": "X",
                   "message": "already claimed"}})[0] == "final"
    assert classify_execute_error("weird unstructured failure")[0] == "unknown"
    assert parse_execute_error(None) == (None, "", "")
    assert parse_execute_error("") == (None, "", "")
    assert should_retry_execute("transient", True, 5.0, 3) is True
    assert should_retry_execute("unknown", True, 5.0, 3) is True
    assert should_retry_execute("final", True, 5.0, 3) is False
    assert should_retry_execute("transient", False, 5.0, 3) is False
    assert should_retry_execute("transient", True, 60.0, 3) is False
    assert should_retry_execute("transient", True, 5.0, 25) is False
    # 11b. amount_close (a past launch : 7.5e25 arrived as
    # 74999999999999999278579712, off by 7.2e8 wei -- exact == was wrong).
    assert amount_close(75000000000000000000000000,
                        75000000000000000000000000)
    assert amount_close(74999999999999999278579712,
                        75000000000000000000000000)
    assert not amount_close(74000000000000000000000000,
                            75000000000000000000000000)
    assert not amount_close(75000000000000000000000000.0,
                            75000000000000000000000000)
    assert amount_close(0, 0) and not amount_close(1, 0)
    # Negative expected (a native spend -value) compares against
    # |expected|: exact and close matches pass, real gaps fail.
    assert amount_close(-20000000000000000, -20000000000000000)
    assert amount_close(-19999999999999999, -20000000000000000)
    assert not amount_close(-19000000000000000, -20000000000000000)
    # 11c. gate_common fails closed on a missing simulation code (None)
    # or "0": a success with no simulation result is absence of
    # evidence, not evidence of clean.
    _pv_none = {"ok": True, "simulationCode": None, "simulationError": None,
                "riskDetails": [], "allowanceChanges": [],
                "authorityChanges": [], "requireConfirmation": False}
    assert gate_common(_pv_none)[0] is False
    _pv_zero = dict(_pv_none, simulationCode="0")
    assert gate_common(_pv_zero)[0] is False
    _pv_clean = dict(_pv_none, simulationCode="000000000")
    assert gate_common(_pv_clean)[0] is True
    # 11d. classify_execute_result: broadcasted vs ok-but-not-broadcast.
    assert classify_execute_result(
        {"ok": True, "status": "BROADCASTED",
         "txHash": "0xabc"})[0] == "broadcasted"
    assert classify_execute_result(
        {"ok": True, "status": "PENDING_CONFIRMATION",
         "txHash": None})[0] == "ok-not-broadcast"
    assert classify_execute_result(
        {"ok": True, "status": "SOMETHING_ELSE"})[0] == "ok-not-broadcast"
    assert classify_execute_result(err953401)[0] == "transient"
    assert classify_execute_result(
        {"ok": False, "error_obj": {"code": 0, "name": "X",
         "message": "execution reverted: FreeSoldOut"}})[0] == "final"
    # 12. Shared execute_preview (stubbed run_baw) returns the structured
    #     error; a success shape parses the same way.
    _orig_baw = globals()["run_baw"]
    globals()["run_baw"] = lambda args, baw_dir=None, timeout=120: (
        1, '{"success": false, "error": {"code": 953401, '
        '"name": "SERVICE_ERROR", "message": "simulation error"}}', "")
    try:
        r = execute_preview("req-test", None)
        assert r.get("ok") is False and r["error_obj"]["code"] == 953401, r
        assert "953401" in r["error"], r
    finally:
        globals()["run_baw"] = _orig_baw
    # 13. preview_with_retries: flakes retry, a real gate block stops at
    #     once, a clean second attempt wins.
    calls = {"n": 0}

    def _flaky():
        calls["n"] += 1
        return {"ok": False, "error": "boom"} if calls["n"] < 3 else {"ok": True}

    def _gate(pv):
        if not pv.get("ok"):
            return False, "preview failed: boom"
        return True, "clean"

    pv, ok, reason = preview_with_retries(_flaky, _gate, attempts=5,
                                          interval=0)
    assert ok is True and calls["n"] == 3, (ok, calls)

    def _blocked(pv):
        return False, "risks present: ['x']"

    pv, ok, reason = preview_with_retries(lambda: {"ok": True}, _blocked,
                                          attempts=5, interval=0)
    assert ok is False and reason.startswith("risks present"), reason
    # 14. Preview-failure diagnosis (a past launch : verbatim
    #     selectors from the hand diagnosis, 0x398d4d32 / 0x04e22101).
    assert parse_revert_data("0x") == {"kind": "empty"}
    assert parse_revert_data(None) == {"kind": "empty"}
    assert parse_revert_data(
        "0x08c379a0" + (32).to_bytes(32, "big").hex()
        + (5).to_bytes(32, "big").hex()
        + b"hello".hex()) == {"kind": "error_string", "message": "hello"}
    assert parse_revert_data("0x398d4d32") == {
        "kind": "custom_error", "selector": "0x398d4d32"}
    _orig_raw = globals()["eth_call_raw"]
    _orig_4b = globals()["_fourbyte_lookup"]
    globals()["eth_call_raw"] = lambda to, data, from_addr=None: {
        "jsonrpc": "2.0", "id": 1,
        "error": {"code": 3, "message": "execution reverted",
                  "data": "0x04e22101"}}
    globals()["_fourbyte_lookup"] = lambda sel: []
    try:
        s = diagnose_preview_failure("0x" + "00" * 20, "0x1234",
                                     "0x" + "11" * 20)
        assert "0x04e22101" in s and "no 4byte match" in s, s
        globals()["eth_call_raw"] = lambda to, data, from_addr=None: {
            "jsonrpc": "2.0", "id": 1, "result": "0x"}
        s = diagnose_preview_failure("0x" + "00" * 20, "0x1234",
                                     "0x" + "11" * 20)
        assert "flake" in s, s
        globals()["eth_call_raw"] = lambda to, data, from_addr=None: None
        s = diagnose_preview_failure("0x" + "00" * 20, "0x1234",
                                     "0x" + "11" * 20)
        assert "inconclusive" in s, s
    finally:
        globals()["eth_call_raw"] = _orig_raw
        globals()["_fourbyte_lookup"] = _orig_4b
    print("mintlib self-test: all checks passed")
