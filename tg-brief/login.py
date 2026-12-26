#!/usr/bin/env python3
"""First-time Telegram login for tg-brief. Run interactively in Terminal.
Asks for api_id/api_hash/phone/code on the Mac itself; stores config 600.
Then lists group dialogs so you can pick which to monitor."""
import asyncio, getpass, json, os, sys
from telethon import TelegramClient

BASE = os.path.expanduser("~/tg-brief")
CFG = os.path.join(BASE, "config.json")

async def main():
    os.makedirs(BASE, mode=0o700, exist_ok=True)
    if os.path.exists(CFG):
        cfg = json.load(open(CFG))
    else:
        print("去 https://my.telegram.org 登录 -> API development tools -> 创建应用，拿到 api_id 和 api_hash")
        api_id = input("api_id: ").strip()
        api_hash = getpass.getpass("api_hash (输入不显示): ").strip()
        phone = input("手机号 (带区号, 如 +86...): ").strip()
        cfg = {"api_id": int(api_id), "api_hash": api_hash, "phone": phone, "groups": []}
        with open(CFG, "w") as f:
            json.dump(cfg, f)
        os.chmod(CFG, 0o600)
    client = TelegramClient(os.path.join(BASE, "session"), cfg["api_id"], cfg["api_hash"])
    await client.start(phone=cfg["phone"])  # prompts for code / 2FA in terminal
    me = await client.get_me()
    print(f"登录成功: {me.first_name} (@{me.username}) id={me.id}")
    print("\n你的群/频道列表 (编号 | 类型 | 名称 | id):")
    dialogs = []
    async for d in client.iter_dialogs():
        if d.is_group or d.is_channel:
            dialogs.append(d)
    for i, d in enumerate(dialogs, 1):
        kind = "群" if d.is_group else "频道"
        print(f"{i:3d} | {kind} | {d.name} | {d.id}")
    with open(os.path.join(BASE, "dialogs.json"), "w") as f:
        json.dump([{"id": d.id, "name": d.name, "is_group": bool(d.is_group)} for d in dialogs], f, ensure_ascii=False)
    print("列表已存 dialogs.json。请在 config.json 的 groups 中使用实际群 ID（最后一列）。")
    if dialogs:
        print("配置示例", json.dumps({"groups": [{"id": dialogs[0].id}]}))
    await client.disconnect()

if __name__ == "__main__":
    asyncio.run(main())
