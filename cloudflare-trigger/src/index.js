/**
 * Cloudflare Worker: reliable 15-minute clock for the SMC 15m Telegram bot.
 *
 * GitHub's built-in `schedule` trigger has been firing late or not at all, so this Worker
 * calls the GitHub Actions `workflow_dispatch` API every 15 minutes instead. The Python
 * bot still runs on GitHub Actions — this only replaces the clock.
 *
 * Clock: a Durable Object alarm (SQLite-backed, included in the Workers Free plan) that
 * re-arms itself for the next quarter-hour (00/15/30/45 UTC). A regular Workers Cron
 * Trigger is NOT used because the account's 5 free cron-trigger slots are already taken
 * by another Worker (ema200-sweep-reclaim-bot). If a slot is ever freed, uncomment
 * `[triggers] crons` in wrangler.toml — the `scheduled` handler below is ready.
 *
 * Secrets (set with `wrangler secret put`, never committed):
 *   GITHUB_DISPATCH_TOKEN  fine-grained GitHub PAT: repo OLQuan/smc-15m-telegram-bot,
 *                          permission "Actions: Read and write" (nothing else).
 *   TRIGGER_KEY            random string protecting POST /trigger, POST /arm, GET /status.
 *
 * Endpoints:
 *   GET  /            public health check (no secrets)
 *   GET  /status      (auth) alarm + GitHub token config status
 *   POST /arm         (auth) arm/re-arm the 15-minute alarm (run once after deploy)
 *   POST /trigger     (auth) dispatch a scan now (also makes sure the alarm is armed)
 */

import { DurableObject } from "cloudflare:workers";

const OWNER = "OLQuan";
const REPO = "smc-15m-telegram-bot";
const WORKFLOW = "smc-bot.yml";
const REF = "main";
const API = `https://api.github.com/repos/${OWNER}/${REPO}`;
const SLOT_MS = 15 * 60 * 1000;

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

/** One singleton Durable Object whose only job is to hold the self-renewing alarm. */
export class Scheduler extends DurableObject {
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

  async alarm() {
    // Re-arm first so a failed dispatch can never stop the clock.
    const next = nextSlotTime(Date.now());
    await this.ctx.storage.setAlarm(next);
    const slot = new Date(next - SLOT_MS).toISOString();
    const out = await dispatchScan(this.env, `alarm ${slot}`);
    console.log(JSON.stringify({ event: "alarm", slot_utc: slot, next_alarm_utc: new Date(next).toISOString(), ...out }));
  }

  async status() {
    const alarm = await this.ctx.storage.getAlarm();
    return { alarm_utc: alarm ? new Date(alarm).toISOString() : null };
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
        time_utc: new Date().toISOString(),
      });
    }

    return new Response("not found\n", { status: 404 });
  },
};
