import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

test("a failed append can be retried and a successful story is deduplicated", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "eqn-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  process.env.EQN_WS_DIR = dir;
  let socket;
  t.mock.method(globalThis, "setInterval", () => {});
  t.mock.method(globalThis, "WebSocket", function () { socket = {}; return socket; });
  await import("../eqn-listener/listener.mjs");
  const inbox = join(dir, "inbox.jsonl");
  rmSync(inbox);
  mkdirSync(inbox);
  const story = { data: JSON.stringify({ timestamp: 1, news_title: "test" }) };
  socket.onmessage(story);
  rmSync(inbox, { recursive: true });
  socket.onmessage(story);
  socket.onmessage(story);
  assert.equal(JSON.parse(readFileSync(inbox, "utf8")).news_title, "test");
});
