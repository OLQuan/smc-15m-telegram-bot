# Cloudflare Worker trigger (free, reliable 15-minute clock)

GitHub's built-in `schedule` trigger has been firing late or not at all, so this small Cloudflare Worker calls the GitHub Actions `workflow_dispatch` API every 15 minutes instead. The Python bot still runs on GitHub Actions — the Worker only replaces the clock.

## What it does

1. **15-minute clock** — calls GitHub's `workflow_dispatch` API at `:00/:15/:30/:45` UTC (skipping if a scan is already queued or running).
2. **Temporary NO SETUP FORMED notices** — the Python bot sends each notice, gets its Telegram `message_id`, and POSTs it to `/schedule-delete` with a delete time (send + `NO_SETUP_TTL_SEC`, default 300 s). The alarm wakes at that time, calls Telegram `deleteMessage`, and the notice disappears from the chat. Failed deletions are retried twice (30 s apart); "message to delete not found" counts as success.

## How the clock works

- **Durable Object alarm** (`Scheduler`, SQLite-backed — included in the Workers Free plan): on every run the alarm re-arms itself for the sooner of the next quarter-hour (00/15/30/45 UTC) and the next pending notice deletion. Pending deletions are stored in the Durable Object and dispatched at most once per 15-minute slot.
- A regular Workers Cron Trigger is **not** used because the account's 5 free cron-trigger slots are already taken by another Worker (`ema200-sweep-reclaim-bot`, which uses 5 staggered crons to run every 3 minutes). If you ever free a slot, uncomment `[triggers] crons = ["*/15 * * * *"]` in `wrangler.toml` — the `scheduled` handler is already there as a second, redundant clock.
- Endpoints:
  - `GET /` or `/health` — public JSON health check (no secrets)
  - `GET /status` — `Authorization: Bearer <TRIGGER_KEY>` → next alarm, pending deletions, last 5 deletion results (`recent_deletes`: `{message_id, ok, attempts, at_utc}`), GitHub/Telegram configured?
  - `POST /arm` — same auth → arm the alarm for the next quarter-hour if it isn't already armed
  - `POST /trigger` — same auth → arm if needed + dispatch a scan now (for testing)
  - `POST /schedule-delete` — same auth → body `{"message_id": 123, "delete_after_utc": "2026-12-28T19:20:35+00:00"}` (or `{"message_id": 123, "ttl_sec": 300}`) → delete that Telegram message then
- Secrets (set via `wrangler secret put`, never committed):
  - `GITHUB_DISPATCH_TOKEN` — fine-grained GitHub PAT, repo `OLQuan/smc-15m-telegram-bot`, permission **Actions: Read and write**
  - `TRIGGER_KEY` — random string protecting `/status`, `/arm`, `/trigger`, `/schedule-delete` (also stored as GitHub secret `CLOUDFLARE_TRIGGER_KEY`)
  - `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` — same values as the GitHub Actions secrets; used only for `deleteMessage`

## Deploy (already done once; repeat if you change the code)

```bash
npm install
npx wrangler login
npx wrangler deploy
npx wrangler secret put GITHUB_DISPATCH_TOKEN   # paste github_pat_...
npx wrangler secret put TRIGGER_KEY             # random string (also GitHub secret CLOUDFLARE_TRIGGER_KEY)
npx wrangler secret put TELEGRAM_BOT_TOKEN      # same bot token as GitHub secret
npx wrangler secret put TELEGRAM_CHAT_ID        # same chat id as GitHub secret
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

# 4) test temporary-message deletion (sends nothing — use a real message id from your chat)
curl -s -X POST -H "Authorization: Bearer <TRIGGER_KEY>" -H "Content-Type: application/json" \
  -d '{"message_id": 123, "ttl_sec": 10}' https://smc-15m-trigger.olquan.workers.dev/schedule-delete
```

The `/trigger` call should return `{"dispatched":true,...}` and a new run should appear in the repo's **Actions** tab within seconds. After that the alarm fires at `:00/:15/:30/:45` UTC on its own and deletes each no-setup notice 5 minutes after it was posted; watch it live with `npx wrangler tail` (logs lines like `{"event":"alarm",...,"dispatched":true,...}` and `{"event":"delete","message_id":...,"ok":true}`).
