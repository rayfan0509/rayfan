#!/usr/bin/env python3
"""Incremental collect new messages from monitored TG groups.
Cursor per group in state.json; output one JSON per run in briefs/raw-*.json.
Read-only: never sends, never marks read beyond normal history fetch."""
import asyncio, json, os, sys
from datetime import datetime, timezone
from telethon import TelegramClient

BASE = os.path.expanduser("~/tg-brief")
CFG = os.path.join(BASE, "config.json")
STATE = os.path.join(BASE, "state.json")

async def main():
    cfg = json.load(open(CFG))
    groups = cfg.get("groups") or []
    if not groups:
        print(json.dumps({"error": "no_groups_configured"})); return
    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    client = TelegramClient(os.path.join(BASE, "session"), cfg["api_id"], cfg["api_hash"])
    await client.connect()
    if not await client.is_user_authorized():
        print(json.dumps({"error": "not_authorized"})); return
    me = await client.get_me()
    out = {"collected_at": datetime.now(timezone.utc).isoformat(), "me_id": me.id, "groups": []}
    for g in groups:
        gid, gname = g["id"], g.get("name", str(g["id"]))
        last = state.get(str(gid), 0)
        msgs = []
        try:
            async for m in client.iter_messages(gid, min_id=last, limit=1000):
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
        msgs.reverse()
        if msgs:
            state[str(gid)] = max(m["id"] for m in msgs)
        out["groups"].append({"id": gid, "name": gname, "new_count": len(msgs), "messages": msgs})
    with open(STATE, "w") as f:
        json.dump(state, f)
    os.chmod(STATE, 0o600)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    path = os.path.join(BASE, "briefs", f"raw-{stamp}.json")
    with open(path, "w") as f:
        json.dump(out, f, ensure_ascii=False)
    os.chmod(path, 0o600)
    summary = {g["name"]: g.get("new_count", 0) for g in out["groups"]}
    print(json.dumps({"file": path, "summary": summary}, ensure_ascii=False))
    await client.disconnect()

if __name__ == "__main__":
    asyncio.run(main())
