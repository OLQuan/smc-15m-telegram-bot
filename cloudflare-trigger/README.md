# Cloudflare Worker trigger (free, reliable 15-minute clock)

GitHub's built-in `schedule` trigger has been firing late or not at all, so this small Cloudflare Worker calls the GitHub Actions `workflow_dispatch` API every 15 minutes instead. The Python bot still runs on GitHub Actions — the Worker only replaces the clock.

## How the clock works

- **Durable Object alarm** (`Scheduler`, SQLite-backed — included in the Workers Free plan): the alarm re-arms itself for the next quarter-hour (00/15/30/45 UTC) on every run, before dispatching, so a failed dispatch can never stop the clock.
- A regular Workers Cron Trigger is **not** used because the account's 5 free cron-trigger slots are already taken by another Worker (`ema200-sweep-reclaim-bot`, which uses 5 staggered crons to run every 3 minutes). If you ever free a slot, uncomment `[triggers] crons = ["*/15 * * * *"]` in `wrangler.toml` — the `scheduled` handler is already there as a second, redundant clock.
- Skips the dispatch if a scan is already queued or running (`in_progress` / `queued`), so manual runs or overlaps never pile up.
- Endpoints:
  - `GET /` or `/health` — public JSON health check (no secrets)
  - `GET /status` — `Authorization: Bearer <TRIGGER_KEY>` → next alarm time, whether the GitHub token is configured
  - `POST /arm` — same auth → arm the alarm for the next quarter-hour if it isn't already armed
  - `POST /trigger` — same auth → arm if needed + dispatch a scan now (for testing)
- Secrets (set via `wrangler secret put`, never committed):
  - `GITHUB_DISPATCH_TOKEN` — fine-grained GitHub PAT, repo `OLQuan/smc-15m-telegram-bot`, permission **Actions: Read and write**
  - `TRIGGER_KEY` — random string protecting `/status`, `/arm`, `/trigger`

## Deploy (already done once; repeat if you change the code)

```bash
npm install
npx wrangler login
npx wrangler deploy
npx wrangler secret put GITHUB_DISPATCH_TOKEN   # paste github_pat_...
npx wrangler secret put TRIGGER_KEY             # random string
```

Worker URL: `https://smc-15m-trigger.olquan.workers.dev`

## Finish setup / test

```bash
# 1) arm the alarm (returns {"armed":true,"alarm_utc":"...T16:15:00.000Z"})
curl -s -X POST -H "Authorization: Bearer <TRIGGER_KEY>" https://smc-15m-trigger.olquan.workers.dev/arm

# 2) check the alarm + token
curl -s -H "Authorization: Bearer <TRIGGER_KEY>" https://smc-15m-trigger.olquan.workers.dev/status

# 3) dispatch immediately (also re-arms)
curl -s -X POST -H "Authorization: Bearer <TRIGGER_KEY>" https://smc-15m-trigger.olquan.workers.dev/trigger
```

The `/trigger` call should return `{"dispatched":true,...}` and a new run should appear in the repo's **Actions** tab within seconds. After that the alarm fires at `:00/:15/:30/:45` UTC on its own; watch it live with `npx wrangler tail` (logs lines like `{"event":"alarm","slot_utc":"...","dispatched":true,...}`).
