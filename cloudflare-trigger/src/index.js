/**
 * Cloudflare Worker: reliable 15-minute clock + temporary-message deleter for the
 * SMC 15m Telegram bot.
 *
 * 1) Clock — GitHub's built-in `schedule` trigger has been firing late or not at all, so
 *    this Worker calls the GitHub Actions `workflow_dispatch` API every 15 minutes instead.
 *    The Python bot still runs on GitHub Actions — this only replaces the clock.
 * 2) Temporary "NO SETUP FORMED" notices — the Python bot sends the notice, gets its
 *    Telegram message_id, and POSTs it to /schedule-delete with a delete time (send + 5 min).
 *    The Durable Object alarm wakes up at that time and calls Telegram deleteMessage, so the
 *    notice disappears from the chat after 5 minutes.
 *
 * Clock: a Durable Object alarm (SQLite-backed, included in the Workers Free plan) that
 * re-arms itself for the next quarter-hour (00/15/30/45 UTC) or the next pending message
 * deletion, whichever is sooner. A regular Workers Cron Trigger is NOT used because the
 * account's 5 free cron-trigger slots are already taken by another Worker
 * (ema200-sweep-reclaim-bot). If a slot is ever freed, uncomment `[triggers] crons` in
 * wrangler.toml — the `scheduled` handler below is ready.
 *
 * Secrets (set with `wrangler secret put`, never committed):
 *   GITHUB_DISPATCH_TOKEN  fine-grained GitHub PAT: repo OLQuan/smc-15m-telegram-bot,
 *                          permission "Actions: Read and write" (nothing else).
 *   TRIGGER_KEY            random string protecting POST /trigger, POST /arm,
 *                          POST /schedule-delete, GET /status.
 *   TELEGRAM_BOT_TOKEN     same bot token as the GitHub Actions secret (used only for deleteMessage).
 *   TELEGRAM_CHAT_ID       same chat id as the GitHub Actions secret.
 *
 * Endpoints:
 *   GET  /                 public health check (no secrets)
 *   GET  /status           (auth) alarm, pending deletions, GitHub token configured?
 *   POST /arm              (auth) arm/re-arm the 15-minute alarm
 *   POST /trigger          (auth) dispatch a scan now (also arms the alarm if needed)
 *   POST /schedule-delete  (auth) body {"message_id": 123, "delete_after_utc": "..."} or
 *                          {"message_id": 123, "ttl_sec": 300} → delete that Telegram message then
 */

import { DurableObject } from "cloudflare:workers";

const OWNER = "OLQuan";
const REPO = "smc-15m-telegram-bot";
const WORKFLOW = "smc-bot.yml";
const REF = "main";
const API = `https://api.github.com/repos/${OWNER}/${REPO}`;
const SLOT_MS = 15 * 60 * 1000;
const DELETE_RETRY_MS = 30 * 1000;
const MAX_DELETE_ATTEMPTS = 3;
const MAX_DELETE_DELAY_MS = 60 * 60 * 1000;

function ghHeaders(env) {
  return {
    Authorization: `Bearer ${env.GITHUB_DISPATCH_TOKEN}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "smc-15m-cloudflare-trigger",
    "Content-Type": "application/json",
  };
}

async function gh(env, path, init = {}) {
  const res = await fetch(`${API}${path}`, {
    ...init,
    headers: { ...ghHeaders(env), ...(init.headers || {}) },
  });
  const text = await res.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    // non-JSON error body — keep raw text for logging
  }
  return { status: res.status, ok: res.ok, data, text };
}

/** True if a run of this workflow is already queued or running (avoid piling up runs). */
async function scanBusy(env) {
  for (const status of ["in_progress", "queued"]) {
    const r = await gh(env, `/actions/workflows/${WORKFLOW}/runs?status=${status}&per_page=1`);
    if (!r.ok) {
      // If we can't read runs, fail open: dispatching is still safe (bot dedupes).
      console.warn(`busy check failed: HTTP ${r.status} ${r.text.slice(0, 160)}`);
      return false;
    }
    if ((r.data?.total_count ?? 0) > 0) return true;
  }
  return false;
}

async function dispatchScan(env, reason) {
  if (!env.GITHUB_DISPATCH_TOKEN) {
    console.error("missing GITHUB_DISPATCH_TOKEN secret");
    return { dispatched: false, reason: "missing_token" };
  }
  try {
    if (await scanBusy(env)) {
      console.log(`skip dispatch (${reason}): a scan is already queued or in progress`);
      return { dispatched: false, reason: "already_running" };
    }
    const r = await gh(env, `/actions/workflows/${WORKFLOW}/dispatches`, {
      method: "POST",
      body: JSON.stringify({ ref: REF }),
    });
    if (r.status === 204) {
      console.log(`dispatched ${WORKFLOW} on ${REF} (${reason})`);
      return { dispatched: true, reason, status: 204 };
    }
    console.error(`dispatch failed (${reason}): HTTP ${r.status} ${r.text.slice(0, 200)}`);
    return { dispatched: false, reason: `http_${r.status}`, status: r.status };
  } catch (err) {
    console.error(`dispatch error (${reason}): ${err?.stack || err}`);
    return { dispatched: false, reason: "fetch_error" };
  }
}

/** Timestamp (ms) of the next quarter-hour boundary UTC (00/15/30/45 minutes). */
export function nextSlotTime(now = Date.now()) {
  return Math.floor(now / SLOT_MS) * SLOT_MS + SLOT_MS;
}

/** One singleton Durable Object: holds the self-renewing alarm + pending message deletions. */
export class Scheduler extends DurableObject {
  async _pending() {
    const p = await this.ctx.storage.get("pending");
    return Array.isArray(p) ? p : [];
  }

  /** Make sure an alarm is set for the next quarter-hour; keep an already-armed one. */
  async arm() {
    const existing = await this.ctx.storage.getAlarm();
    if (existing === null) {
      const next = nextSlotTime();
      await this.ctx.storage.setAlarm(next);
      console.log(`alarm armed for ${new Date(next).toISOString()}`);
      return { armed: true, alarm_utc: new Date(next).toISOString() };
    }
    return { armed: false, alarm_utc: new Date(existing).toISOString() };
  }

  /** Store a message to delete at `deleteAtMs` and wake the alarm no later than then. */
  async scheduleDelete(messageId, deleteAtMs) {
    const now = Date.now();
    const at = Math.max(now, Math.min(deleteAtMs, now + MAX_DELETE_DELAY_MS));
    const pending = await this._pending();
    const existing = pending.find((p) => p.message_id === messageId);
    if (existing) existing.delete_at_ms = Math.min(existing.delete_at_ms, at);
    else pending.push({ message_id: messageId, delete_at_ms: at, attempts: 0 });
    await this.ctx.storage.put("pending", pending);

    const current = await this.ctx.storage.getAlarm();
    let alarmUtc;
    if (current === null || at < current) {
      const target = Math.max(at, now + 1000);
      await this.ctx.storage.setAlarm(target);
      alarmUtc = target;
    } else {
      alarmUtc = current;
    }
    console.log(JSON.stringify({ event: "schedule-delete", message_id: messageId, delete_at_utc: new Date(at).toISOString(), alarm_utc: new Date(alarmUtc).toISOString() }));
    return { scheduled: true, message_id: messageId, delete_at_utc: new Date(at).toISOString(), alarm_utc: new Date(alarmUtc).toISOString() };
  }

  /** Telegram Bot API deleteMessage. Returns {ok} or {ok:false, permanent, error}. */
  async _deleteTelegram(messageId) {
    if (!this.env.TELEGRAM_BOT_TOKEN || !this.env.TELEGRAM_CHAT_ID) {
      return { ok: false, permanent: true, error: "missing_telegram_secrets" };
    }
    try {
      const res = await fetch(`https://api.telegram.org/bot${this.env.TELEGRAM_BOT_TOKEN}/deleteMessage`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ chat_id: this.env.TELEGRAM_CHAT_ID, message_id: messageId }),
      });
      const text = await res.text();
      let data = null;
      try {
        data = text ? JSON.parse(text) : null;
      } catch {
        // keep raw text
      }
      if (res.ok && data?.ok) return { ok: true };
      const desc = data?.description || text.slice(0, 200);
      if (/message to delete not found|message can't be deleted/i.test(desc)) {
        return { ok: false, permanent: true, error: desc };
      }
      return { ok: false, permanent: false, error: `HTTP ${res.status}: ${desc}` };
    } catch (err) {
      return { ok: false, permanent: false, error: String(err?.message || err) };
    }
  }

  async alarm() {
    const now = Date.now();

    // 1) delete Telegram messages whose 5-minute lifetime has elapsed
    const pending = await this._pending();
    const remaining = [];
    let changed = false;
    for (const p of pending) {
      if (p.delete_at_ms > now) {
        remaining.push(p);
        continue;
      }
      changed = true;
      const r = await this._deleteTelegram(p.message_id);
      const attempt = (p.attempts || 0) + 1;
      const drop = r.ok || r.permanent || attempt >= MAX_DELETE_ATTEMPTS;
      if (r.ok) {
        console.log(JSON.stringify({ event: "delete", message_id: p.message_id, ok: true, attempts: attempt }));
      } else {
        console.error(JSON.stringify({ event: "delete", message_id: p.message_id, ok: false, permanent: r.permanent, attempt, will_retry: !drop, error: r.error }));
      }
      if (drop) {
        // Remember the outcome so GET /status can show whether the last notice really disappeared.
        const history = (await this.ctx.storage.get("recent_deletes")) || [];
        history.push({
          message_id: p.message_id,
          ok: Boolean(r.ok),
          permanent: Boolean(r.permanent),
          attempts: attempt,
          at_utc: new Date().toISOString(),
          ...(r.ok ? {} : { error: r.error || "unknown" }),
        });
        await this.ctx.storage.put("recent_deletes", history.slice(-10));
      }
      if (!drop) {
        remaining.push({ ...p, attempts: attempt, delete_at_ms: Date.now() + DELETE_RETRY_MS });
      }
    }
    if (changed) await this.ctx.storage.put("pending", remaining);

    // 2) dispatch a scan at most once per 15-minute slot (any alarm in a new slot may do it)
    const slot = Math.floor(now / SLOT_MS) * SLOT_MS;
    let dispatched = null;
    const lastSlot = await this.ctx.storage.get("last_dispatch_slot");
    if (lastSlot !== slot) {
      await this.ctx.storage.put("last_dispatch_slot", slot);
      dispatched = await dispatchScan(this.env, `alarm ${new Date(slot).toISOString()}`);
    } else {
      console.log(`slot ${new Date(slot).toISOString()} already dispatched — no scan dispatch`);
    }

    // 3) re-arm for the sooner of the next quarter-hour and the next pending deletion
    const after = Date.now();
    let next = nextSlotTime(after);
    for (const p of remaining) next = Math.min(next, p.delete_at_ms);
    if (next <= after) next = Math.min(nextSlotTime(after), after + 2000);
    await this.ctx.storage.setAlarm(next);
    console.log(JSON.stringify({
      event: "alarm",
      at_utc: new Date(now).toISOString(),
      dispatched: dispatched ? dispatched.dispatched : false,
      dispatch_reason: dispatched ? dispatched.reason : "already_dispatched_this_slot",
      pending_deletes: remaining.length,
      next_alarm_utc: new Date(next).toISOString(),
    }));
  }

  async status() {
    const alarm = await this.ctx.storage.getAlarm();
    const pending = await this._pending();
    const lastSlot = await this.ctx.storage.get("last_dispatch_slot");
    const recent = (await this.ctx.storage.get("recent_deletes")) || [];
    return {
      alarm_utc: alarm ? new Date(alarm).toISOString() : null,
      pending: pending
        .map((p) => ({ message_id: p.message_id, delete_at_utc: new Date(p.delete_at_ms).toISOString(), attempts: p.attempts || 0 }))
        .sort((a, b) => a.delete_at_utc.localeCompare(b.delete_at_utc)),
      recent_deletes: recent.slice(-5),
      last_dispatch_slot_utc: lastSlot ? new Date(lastSlot).toISOString() : null,
    };
  }
}

async function schedulerStub(env) {
  const id = env.SCHEDULER.idFromName("smc-15m-clock");
  return env.SCHEDULER.get(id);
}

function isAuthorized(request, env) {
  return Boolean(env.TRIGGER_KEY) && (request.headers.get("Authorization") || "") === `Bearer ${env.TRIGGER_KEY}`;
}

export default {
  /** Optional fallback clock if a Workers Cron Trigger slot becomes free. */
  async scheduled(controller, env, ctx) {
    const out = dispatchScan(env, `cron ${controller.cron}`);
    ctx.waitUntil(out);
    await out;
  },

  async fetch(request, env) {
    const url = new URL(request.url);

    if (url.pathname === "/schedule-delete") {
      if (request.method !== "POST") {
        return new Response("POST only\n", { status: 405, headers: { Allow: "POST" } });
      }
      if (!isAuthorized(request, env)) return new Response("forbidden\n", { status: 403 });
      let body = null;
      try {
        body = await request.json();
      } catch {
        // handled below
      }
      const messageId = Number(body?.message_id);
      if (!Number.isInteger(messageId) || messageId <= 0) {
        return Response.json({ scheduled: false, error: "message_id must be a positive integer" }, { status: 400 });
      }
      const now = Date.now();
      let deleteAt = Date.parse(body?.delete_after_utc);
      if (!Number.isFinite(deleteAt)) {
        const ttl = Number(body?.ttl_sec);
        deleteAt = now + (Number.isFinite(ttl) && ttl > 0 ? ttl * 1000 : 300 * 1000);
      }
      const stub = await schedulerStub(env);
      return Response.json(await stub.scheduleDelete(messageId, deleteAt));
    }

    if (url.pathname === "/trigger") {
      if (request.method !== "POST") {
        return new Response("POST only\n", { status: 405, headers: { Allow: "POST" } });
      }
      if (!isAuthorized(request, env)) return new Response("forbidden\n", { status: 403 });
      // A manual trigger also (re)arms the clock, so testing doubles as setup.
      const stub = await schedulerStub(env);
      const alarm = await stub.arm();
      const out = await dispatchScan(env, "manual /trigger");
      return Response.json({ ...out, ...alarm }, { status: out.dispatched ? 200 : 409 });
    }

    if (url.pathname === "/arm") {
      if (request.method !== "POST") {
        return new Response("POST only\n", { status: 405, headers: { Allow: "POST" } });
      }
      if (!isAuthorized(request, env)) return new Response("forbidden\n", { status: 403 });
      const stub = await schedulerStub(env);
      return Response.json(await stub.arm());
    }

    if (url.pathname === "/status") {
      if (!isAuthorized(request, env)) return new Response("forbidden\n", { status: 403 });
      const stub = await schedulerStub(env);
      const s = await stub.status();
      return Response.json({
        ok: true,
        clock: "durable-object-alarm",
        ...s,
        github_token_configured: Boolean(env.GITHUB_DISPATCH_TOKEN),
        telegram_configured: Boolean(env.TELEGRAM_BOT_TOKEN && env.TELEGRAM_CHAT_ID),
        time_utc: new Date().toISOString(),
      });
    }

    if (url.pathname === "/" || url.pathname === "/health") {
      return Response.json({
        ok: true,
        service: "smc-15m-trigger",
        repo: `${OWNER}/${REPO}`,
        workflow: WORKFLOW,
        clock: "durable-object-alarm",
        interval_minutes: 15,
        features: ["workflow-dispatch", "temporary-no-setup-notices"],
        time_utc: new Date().toISOString(),
      });
    }

    return new Response("not found\n", { status: 404 });
  },
};
