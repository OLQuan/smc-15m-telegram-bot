/**
 * Cloudflare Worker: reliable 15-minute clock for the SMC 15m Telegram bot.
 *
 * GitHub's built-in `schedule` trigger has been firing late or not at all, so this Worker
 * calls the GitHub Actions `workflow_dispatch` API every 15 minutes instead. The Python
 * bot still runs on GitHub Actions — this only replaces the clock.
 *
 * Secrets (set with `wrangler secret put`, never committed):
 *   GITHUB_DISPATCH_TOKEN  fine-grained GitHub PAT: repo OLQuan/smc-15m-telegram-bot,
 *                          permission "Actions: Read and write" (nothing else).
 *   TRIGGER_KEY            optional random string for the guarded POST /trigger test endpoint.
 *
 * Free plan friendly: each invocation does 1-3 tiny HTTPS calls (well under the 10 ms CPU cap).
 */

const OWNER = "OLQuan";
const REPO = "smc-15m-telegram-bot";
const WORKFLOW = "smc-bot.yml";
const REF = "main";
const API = `https://api.github.com/repos/${OWNER}/${REPO}`;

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

export default {
  /** Cron Trigger: every 15 minutes (0, 15, 30, 45 UTC). */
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
      if (!env.TRIGGER_KEY) {
        return new Response("manual trigger disabled (TRIGGER_KEY not set)\n", { status: 404 });
      }
      if ((request.headers.get("Authorization") || "") !== `Bearer ${env.TRIGGER_KEY}`) {
        return new Response("forbidden\n", { status: 403 });
      }
      const out = await dispatchScan(env, "manual /trigger");
      return Response.json(out, { status: out.dispatched ? 200 : 409 });
    }

    if (url.pathname === "/" || url.pathname === "/health") {
      return Response.json({
        ok: true,
        service: "smc-15m-trigger",
        repo: `${OWNER}/${REPO}`,
        workflow: WORKFLOW,
        cron: "*/15 * * * *",
        time_utc: new Date().toISOString(),
      });
    }

    return new Response("not found\n", { status: 404 });
  },
};
