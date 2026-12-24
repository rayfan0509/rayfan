#!/usr/bin/env python3
"""Free-mint watcher: poll the chain, fire a preview-gated claim at open.

Polls (read-only) every active project in a watchlist JSON file. When a
project's sale flips open and free shares remain, it invokes an external
claim tool (FREE_CLAIM_CMD) that must itself be preview-gated: clean
preview or no execution, 0 value, never a paid mint.

Configuration (watchlist JSON, see watchlist.example.json):
  {
    "wallets": [{"label": "wallet1", "address": "0x...",
                 "baw_dir": "~/.baw"}],
    "projects": [{"id": "...", "contract": "0x...", "mint_fn": "...",
                  "started_sel": "0x........", "free_sel": "0x........",
                  "free_cap": 500, "verify_call": "0x........"}]
  }
Wallet addresses and session dirs come only from this config file --
nothing personal is baked into the script.

Outputs exactly one JSON line on stdout:
  {"decision": "silent"|"wake", "reason": "...", "payload": {...},
   "disable": false}
Progress goes to stderr as FREE_MINT_WATCH_LOG lines.

Safety rules:
  - FREE ONLY. A project entry that asks for value / confirm-paid is refused.
  - The preview gate inside the claim tool is the execution guard; this
    helper never edits calldata, amounts, or wallets.
  - One fire per poll, guarded by a lockfile; a fire in progress makes later
    polls stay silent instead of double-firing.
  - Dry-run / --check-only never fires, never writes state, never locks.
    Dry-run additionally probes whether wallet sessions are reachable and
    rehearses the claim tool with --dry-run (no execution).
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_DEFAULT = os.environ.get(
    "FREE_MINT_WATCHLIST", os.path.join(HERE, "watchlist.json"))
STATE_DEFAULT = os.environ.get(
    "FREE_MINT_WATCH_STATE", os.path.join(HERE, "state.json"))
LOG_DIR = os.environ.get("FREE_MINT_WATCH_LOG_DIR", os.path.join(HERE, "logs"))
BAW = os.environ.get("BAW_BIN", "baw")
# Claim tool invoked on fire; must accept the flags built in fire_cmd()
# and exit 0=fired, 2=gate-blocked, 3=partial.
FREE_CLAIM = os.environ.get("FREE_CLAIM_CMD", "free-claim.py")

PUBLIC_URLS = [
    "https://bsc-dataseed.bnbchain.org",
    "https://bsc.publicnode.com",
]
RPC_TIMEOUT = 10
FIRE_TIMEOUT = 240
LOCK_STALE_SECS = 900
MAX_SETUP_FAILURES = 3

def enc_addr(a):
    """ABI-encode an address as one 32-byte word (hex, no 0x)."""
    return "000000000000000000000000" + a[2:].lower()


# Populated from the watchlist config in main(): [(label, address), ...]
WALLETS = []
WALLET_DIRS = {}  # label -> baw session dir (optional, for the dry-run probe)


def hlog(message, fields=None):
    entry = {"message": message}
    if fields:
        entry.update(fields)
    sys.stderr.write("FREE_MINT_WATCH_LOG:" + json.dumps(entry) + "\n")
    sys.stderr.flush()


def to_int(word):
    try:
        return int(word, 16)
    except Exception:
        return None


def rpc_batch(calls):
    """One JSON-RPC batch against public BSC endpoints. Returns the result
    list, or None when every endpoint fails / returns no usable result."""
    body = json.dumps([
        {"jsonrpc": "2.0", "id": i + 1, "method": c["method"], "params": c["params"]}
        for i, c in enumerate(calls)
    ]).encode()
    for url in PUBLIC_URLS:
        try:
            req = urllib.request.Request(
                url, data=body,
                headers={"content-type": "application/json", "User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.build_opener().open(req, timeout=RPC_TIMEOUT) as resp:
                data = json.loads(resp.read().decode())
            if isinstance(data, list) and any(
                isinstance(r, dict) and "result" in r for r in data
            ):
                return data
        except Exception as exc:
            hlog("rpc endpoint failed", {"url": url, "error": str(exc)[:120]})
    return None


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def save_json_atomic(path, obj):
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def build_reads(project):
    """Returns (calls, labels) for one poll of a project."""
    contract = project["contract"]
    calls, labels = [], []
    for sel, label in [
        (project["started_sel"], "started"),
        (project["free_sel"], "freeMinted"),
    ]:
        calls.append({"method": "eth_call",
                      "params": [{"to": contract, "data": sel}, "latest"]})
        labels.append(label)
    for wlabel, waddr in WALLETS:
        data = project["verify_call"] + enc_addr(waddr)
        calls.append({"method": "eth_call",
                      "params": [{"to": contract, "data": data}, "latest"]})
        labels.append("freeBy_" + wlabel)
    return calls, labels


def fire_cmd(project):
    cmd = [sys.executable, FREE_CLAIM,
           "--to", project["contract"],
           "--function", project["mint_fn"],
           "--label", project.get("label", project["id"]),
           "--verify-call", project["verify_call"],
           "--margin-pack", json.dumps(project.get("margin_pack", [])),
           # A preview gas cap is the only knob that reaches some
           # custodial wallets' execute re-simulation; a claim tool that
           # retries once without the cap never hard-blocks a clean fire.
           "--gas-limit", "500000"]
    if project.get("allow_unverified"):
        cmd.append("--allow-unverified")
    return cmd


def probe_baw():
    """Dry-run only: can this environment reach the wallet sessions?
    Read-only (wallet status), never signs."""
    out = {}
    for wlabel, baw_dir in WALLET_DIRS.items():
        wenv = dict(os.environ)
        wenv["BINANCE_BAW_DIR"] = os.path.expanduser(baw_dir)
        try:
            r = subprocess.run([BAW, "wallet", "status", "--json"],
                               capture_output=True, text=True, timeout=30, env=wenv)
            ok = r.returncode == 0 and ("CONNECTED" in (r.stdout or ""))
            out[wlabel] = {"ok": ok, "rc": r.returncode,
                           "tail": (r.stdout or r.stderr or "")[-200:]}
        except Exception as exc:
            out[wlabel] = {"ok": False, "error": str(exc)[:120]}
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=CONFIG_DEFAULT)
    ap.add_argument("--state", default=STATE_DEFAULT)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check-only", action="store_true")
    args = ap.parse_args()
    dry = args.dry_run or os.environ.get("FREE_MINT_WATCH_DRY_RUN") == "1"
    check_only = args.check_only
    dry_rehearsal = None

    def decide(decision, reason, payload=None, disable=False):
        merged = dict(payload or {})
        if dry_rehearsal:
            merged["dry_rehearsal"] = dry_rehearsal
        print(json.dumps({"decision": decision, "reason": reason,
                          "payload": merged, "disable": disable}))
        return 0

    config = load_json(args.config, {})
    projects = config.get("projects", []) if isinstance(config, dict) else []
    for w in (config.get("wallets", []) if isinstance(config, dict) else []):
        if isinstance(w, dict) and w.get("label") and w.get("address"):
            WALLETS.append((w["label"], w["address"]))
            if w.get("baw_dir"):
                WALLET_DIRS[w["label"]] = w["baw_dir"]
    if not WALLETS:
        return decide("silent", "no-wallets-configured", {})
    state = load_json(args.state, {})
    if not isinstance(state, dict):
        state = {}
    pstate = state.get("projects", {})
    if not isinstance(pstate, dict):
        pstate = {}

    def save_state():
        if dry or check_only:
            return
        state["projects"] = pstate
        try:
            os.makedirs(os.path.dirname(args.state), exist_ok=True)
            save_json_atomic(args.state, state)
        except Exception as exc:
            hlog("state write failed", {"error": str(exc)[:120]})

    active = []
    for p in projects:
        if not isinstance(p, dict) or not p.get("id"):
            continue
        if pstate.get(p["id"], {}).get("status") == "done":
            continue
        if p.get("value") or p.get("confirm_paid"):
            hlog("paid project refused, skipping", {"project": p["id"]})
            continue
        missing = [k for k in ("contract", "mint_fn", "started_sel", "free_sel",
                               "free_cap", "verify_call") if k not in p]
        if missing:
            hlog("project config incomplete, skipping",
                 {"project": p["id"], "missing": missing})
            continue
        active.append(p)

    if not active:
        return decide("silent", "no-active-projects", {})

    # Dry-run only: prove wallet sessions are reachable and rehearse the
    # claim tool with --dry-run (previews, no execution) before the
    # detection decision is returned. Live polls never run this.
    dry_rehearsal = None
    if dry and not check_only:
        probe = probe_baw()
        hlog("dry-run probe: baw sessions", probe)
        try:
            r = subprocess.run(fire_cmd(active[0]) + ["--dry-run"],
                               capture_output=True, text=True, timeout=180,
                               env=dict(os.environ))
            rehearsal = {"rc": r.returncode,
                         "tail": (r.stdout + r.stderr)[-800:]}
        except Exception as exc:
            rehearsal = {"rc": None, "error": str(exc)[:200]}
        hlog("dry-run rehearsal: free-claim --dry-run", rehearsal)
        dry_rehearsal = {"project": active[0]["id"], "probe_baw": probe,
                         "rehearsal": rehearsal}


    # One batch read for every active project.
    calls, owners = [], []
    for p in active:
        c, labels = build_reads(p)
        for call, label in zip(c, labels):
            calls.append(call)
            owners.append((p["id"], label))
    results = rpc_batch(calls)
    if results is None:
        hlog("rpc batch failed on all endpoints", {})
        return decide("silent", "rpc-unavailable", {})

    vals = {}
    ok = True
    for (pid, label), r in zip(owners, results):
        v = to_int(r.get("result")) if isinstance(r, dict) else None
        if v is None:
            ok = False
        vals[(pid, label)] = v
    if not ok:
        hlog("inconclusive read (missing result)", {})
        return decide("silent", "inconclusive", {})

    for p in active:
        pid = p["id"]
        started = vals[(pid, "started")]
        free = vals[(pid, "freeMinted")]
        cap = int(p["free_cap"])
        claimed = {w: vals[(pid, "freeBy_" + w)] for w, _ in WALLETS}
        hlog("project read", {"project": pid, "started": started,
                              "freeMinted": free, "cap": cap, "claimed": claimed})
        if started == 0:
            continue
        if free >= cap:
            if not dry and not check_only:
                pstate[pid] = {"status": "done", "reason": "sold-out",
                               "freeMinted": free, "cap": cap}
                save_state()
            return decide("wake", "sold-out",
                          {"project": pid, "name": p.get("name", pid),
                           "freeMinted": free, "cap": cap,
                           "dry_run": dry or check_only})
        if all(v == 1 for v in claimed.values()):
            if not dry and not check_only:
                pstate[pid] = {"status": "done", "reason": "both-claimed",
                               "freeMinted": free, "cap": cap}
                save_state()
            continue
        # OPEN with free shares left and at least one wallet unclaimed: fire.
        cmd = fire_cmd(p)
        if dry or check_only:
            probe = probe_baw()
            hlog("dry-run probe: baw sessions", probe)
            try:
                r = subprocess.run(cmd + ["--dry-run"], capture_output=True,
                                   text=True, timeout=180,
                                   env=dict(os.environ))
                rehearsal = {"rc": r.returncode,
                             "tail": (r.stdout + r.stderr)[-800:]}
            except Exception as exc:
                rehearsal = {"rc": None, "error": str(exc)[:200]}
            hlog("dry-run rehearsal: free-claim --dry-run", rehearsal)
            return decide("silent", "dry-run-would-fire",
                          {"project": pid, "name": p.get("name", pid),
                           "freeMinted": free, "cap": cap,
                           "probe_baw": probe, "rehearsal": rehearsal})
        # Live fire, guarded by a lock so concurrent polls never double-fire.
        lockdir = os.path.join(os.path.dirname(args.state),
                               "free-mint-watch.firing.lock")
        try:
            os.mkdir(lockdir)
            with open(os.path.join(lockdir, "project"), "w") as f:
                f.write(pid)
        except FileExistsError:
            try:
                age = time.time() - os.path.getmtime(lockdir)
            except Exception:
                age = 0
            if age < LOCK_STALE_SECS:
                hlog("fire already in progress, skipping", {"project": pid})
                return decide("silent", "fire-in-progress", {"project": pid})
            hlog("breaking stale fire lock", {"age": int(age)})
            try:
                import shutil
                shutil.rmtree(lockdir)
                os.mkdir(lockdir)
            except Exception as exc:
                hlog("could not break stale lock", {"error": str(exc)[:120]})
                return decide("silent", "lock-error", {"project": pid})
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            ts = time.strftime("%Y%m%d-%H%M%S")
            logpath = os.path.join(LOG_DIR, "%s-fire-%s.log" % (pid, ts))
            hlog("firing claim tool", {"project": pid, "log": logpath})
            try:
                r = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=FIRE_TIMEOUT,
                    env=dict(os.environ))
                rc, out = r.returncode, r.stdout + r.stderr
            except subprocess.TimeoutExpired as exc:
                rc, out = None, "TIMEOUT after %ds: %s" % (
                    FIRE_TIMEOUT, (exc.stdout or b"").decode("utf-8", "replace")[-500:] if isinstance(exc.stdout, bytes) else str(exc.stdout or "")[-500:])
            except Exception as exc:
                rc, out = None, "SPAWN FAILED: " + str(exc)[:300]
            with open(logpath, "w") as f:
                f.write("cmd: %s\nrc: %s\n" % (" ".join(cmd), rc))
                f.write(out)
            tail = out[-800:]
            if rc == 0:
                pstate[pid] = {"status": "done", "reason": "fired",
                               "freeMinted": free, "cap": cap, "log": logpath}
                save_state()
                return decide("wake", "fired",
                              {"project": pid, "name": p.get("name", pid),
                               "freeMinted": free, "cap": cap, "log": logpath,
                               "tail": tail})
            if rc == 2:
                pstate[pid] = {"status": "done", "reason": "gate-blocked",
                               "freeMinted": free, "cap": cap, "log": logpath}
                save_state()
                return decide("wake", "gate-blocked",
                              {"project": pid, "name": p.get("name", pid),
                               "freeMinted": free, "cap": cap, "log": logpath,
                               "tail": tail})
            if rc == 3:
                pstate[pid] = {"status": "done", "reason": "partial",
                               "freeMinted": free, "cap": cap, "log": logpath}
                save_state()
                return decide("wake", "partial",
                              {"project": pid, "name": p.get("name", pid),
                               "freeMinted": free, "cap": cap, "log": logpath,
                               "tail": tail})
            fails = int(pstate.get(pid, {}).get("setup_failures", 0)) + 1
            pstate[pid] = {"status": "active", "setup_failures": fails,
                           "freeMinted": free, "cap": cap, "log": logpath}
            save_state()
            if fails >= MAX_SETUP_FAILURES:
                pstate[pid]["status"] = "done"
                pstate[pid]["reason"] = "setup-failed"
                save_state()
                return decide("wake", "setup-failed",
                              {"project": pid, "name": p.get("name", pid),
                               "failures": fails, "log": logpath, "tail": tail})
            hlog("fire setup failure, will retry next poll",
                 {"project": pid, "failures": fails, "rc": rc})
            return decide("silent", "fire-retry-later",
                          {"project": pid, "failures": fails})
        finally:
            try:
                import shutil
                shutil.rmtree(lockdir, ignore_errors=True)
            except Exception:
                pass

    return decide("silent", "not-started",
                  {"projects": [p["id"] for p in active]})


if __name__ == "__main__":
    sys.exit(main())
