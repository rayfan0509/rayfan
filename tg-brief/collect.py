#!/usr/bin/env python3
"""Incremental collect new messages from monitored TG groups.
Cursor per group in state.json; output one JSON per run in briefs/raw-*.json.
Read-only: never sends, never marks read beyond normal history fetch."""
import asyncio, fcntl, json, os, tempfile, uuid
from datetime import datetime, timezone
from telethon import TelegramClient

BASE = os.path.expanduser("~/tg-brief")
CFG = os.path.join(BASE, "config.json")
STATE = os.path.join(BASE, "state.json")


def write_json(path, data):
    tmp = tempfile.NamedTemporaryFile("w", dir=os.path.dirname(path), delete=False)
    try:
        with tmp:
            json.dump(data, tmp, ensure_ascii=False)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)


async def main():
    os.makedirs(os.path.join(BASE, "briefs"), mode=0o700, exist_ok=True)
    with open(os.path.join(BASE, "collect.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        await collect()


async def collect():
    with open(CFG) as f:
        cfg = json.load(f)
    groups = cfg.get("groups") or []
    if not groups:
        print(json.dumps({"error": "no_groups_configured"})); return
    # Replay a published brief's cursor if the previous run stopped between
    # the two renames. An unpublished batch is safe to collect again.
    pending = os.path.join(BASE, "pending.json")
    if os.path.exists(pending):
        with open(pending) as f:
            batch = json.load(f)
        if os.path.exists(batch["file"]):
            write_json(STATE, batch["state"])
        os.unlink(pending)
    state = {}
    if os.path.exists(STATE):
        with open(STATE) as f:
            state = json.load(f)
    client = TelegramClient(os.path.join(BASE, "session"), cfg["api_id"], cfg["api_hash"])
    await client.connect()
    if not await client.is_user_authorized():
        print(json.dumps({"error": "not_authorized"})); return
    try:
        await collect_groups(client, groups, state, pending)
    finally:
        await client.disconnect()


async def collect_groups(client, groups, state, pending):
    me = await client.get_me()
    out = {"collected_at": datetime.now(timezone.utc).isoformat(), "me_id": me.id, "groups": []}
    seen_groups = set()
    for g in groups:
        gid, gname = g["id"], g.get("name", str(g["id"]))
        if gid in seen_groups:
            continue
        seen_groups.add(gid)
        last = state.get(str(gid), 0)
        msgs = []
        try:
            async for m in client.iter_messages(gid, min_id=last, limit=1000, reverse=True):
                sender = None
                try:
                    s = await m.get_sender()
                    sender = (getattr(s, "first_name", None) or getattr(s, "title", None)
                              or getattr(s, "username", None) or str(m.sender_id))
                except Exception:
                    sender = str(m.sender_id)
                msgs.append({
                    "id": m.id, "date": m.date.isoformat(), "sender_id": m.sender_id,
                    "sender": sender, "is_me": m.sender_id == me.id,
                    "text": m.message or ("[媒体]" if m.media else ""),
                })
        except Exception as e:
            out["groups"].append({"id": gid, "name": gname, "error": str(e)[:200], "messages": []})
            continue
        if msgs:
            state[str(gid)] = max(m["id"] for m in msgs)
        out["groups"].append({"id": gid, "name": gname, "new_count": len(msgs), "messages": msgs})
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(BASE, "briefs", f"raw-{stamp}-{uuid.uuid4().hex}.json")
    write_json(pending, {"file": path, "state": state})
    write_json(path, out)
    write_json(STATE, state)
    os.unlink(pending)
    summary = {g["name"]: g.get("new_count", 0) for g in out["groups"]}
    print(json.dumps({"file": path, "summary": summary}, ensure_ascii=False))

if __name__ == "__main__":
    asyncio.run(main())
