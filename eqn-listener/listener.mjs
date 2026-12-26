#!/usr/bin/env node
// Equation News WebSocket listener.
// Connects to wss://api.eqn.news/public/ws, appends each main-feed story
// to inbox.jsonl, one JSON object per line. Node 22 stdlib only.
// Run: EQN_WS_DIR=/path/to/state node listener.mjs
// Filter config: $EQN_WS_DIR/config.json
// { "coins": ["BTC"], "keywords": ["Binance"] }
// (empty = forward everything). The listener reads it once at startup.
import { appendFileSync, readFileSync, writeFileSync } from "node:fs";

const WS_URL = "wss://api.eqn.news/public/ws";
// State directory (inbox, log, config). Defaults to the current directory.
const DIR = process.env.EQN_WS_DIR || process.cwd();
const INBOX = `${DIR}/inbox.jsonl`;
const LOG = `${DIR}/listener.log`;
const CONFIG = `${DIR}/config.json`;

let config = { coins: [], keywords: [] };
try {
  config = { ...config, ...JSON.parse(readFileSync(CONFIG, "utf8")) };
} catch { /* no config file yet: forward everything */ }

function log(line) {
  // File only. stdout/stderr are already redirected to this same file by
  // the nohup start command, so writing to both would double every line.
  const msg = `[${new Date().toISOString()}] ${line}\n`;
  try { appendFileSync(LOG, msg); } catch { /* log write must never kill the listener */ }
}

function matchFilter(m) {
  const coins = (config.coins || []).map((c) => String(c).toUpperCase());
  const kws = (config.keywords || []).map((k) => String(k).toLowerCase());
  if (!coins.length && !kws.length) return true;
  const title = String(m.news_title || "").toLowerCase();
  const mc = (m.coins_included || []).map((c) => String(c).toUpperCase());
  if (coins.length && coins.some((c) => mc.includes(c))) return true;
  if (kws.length && kws.some((k) => title.includes(k))) return true;
  return false;
}

let ws = null;
let pingTimer = null;
let reconnectTimer = null;
let backoff = 1000;
let lastPong = 0;
const seen = new Set();

function connect() {
  log("connecting...");
  ws = new WebSocket(WS_URL);
  ws.onopen = () => {
    log("OPEN");
    backoff = 1000;
    lastPong = Date.now();
    try { ws.send("ping"); } catch { /* send failure surfaces as close */ }
    pingTimer = setInterval(() => {
      try { ws.send("ping"); } catch { /* send failure surfaces as close */ }
    }, 30000);
  };
  ws.onmessage = (ev) => {
    const d = typeof ev.data === "string" ? ev.data : String(ev.data);
    if (d === "pong") { lastPong = Date.now(); return; }
    let m;
    try { m = JSON.parse(d); } catch { log(`RAW non-json: ${d.slice(0, 200)}`); return; }
    if (!m || typeof m.news_title !== "string") { log(`skip malformed: ${d.slice(0, 200)}`); return; }
    if (!matchFilter(m)) return;
    const key = `${m.timestamp}:${m.news_title}`;
    if (seen.has(key)) return;
    const rec = { received_at: new Date().toISOString(), ...m };
    try {
      appendFileSync(INBOX, JSON.stringify(rec) + "\n");
    } catch (e) {
      log(`inbox write failed: ${e.message}`);
      return;
    }
    seen.add(key);
    if (seen.size > 5000) seen.delete(seen.values().next().value);
    log(`STORY ${m.timestamp} ${m.source_name || ""} ${String(m.news_title).slice(0, 120)}`);
  };
  ws.onerror = () => log("ws error");
  ws.onclose = (ev) => {
    log(`CLOSE code=${ev.code} reason=${ev.reason || ""}`);
    clearInterval(pingTimer);
    scheduleReconnect();
  };
}

function scheduleReconnect() {
  if (reconnectTimer) return;
  const delay = backoff + Math.floor(Math.random() * 1000);
  log(`reconnect in ${delay}ms`);
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    backoff = Math.min(backoff * 2, 30000);
    connect();
  }, delay);
}

// Watchdog: no pong for 90 s means the connection is dead even if the
// socket has not fired close yet.
setInterval(() => {
  if (ws && Date.now() - lastPong > 90000) {
    log("pong timeout, reconnecting");
    try { ws.close(); } catch { /* close failure is fine, onclose still fires */ }
  }
}, 15000);

try { writeFileSync(INBOX, "", { flag: "a" }); } catch { /* inbox is created on first story */ }
log(`listener started (coins=${JSON.stringify(config.coins || [])} keywords=${JSON.stringify(config.keywords || [])})`);
connect();
