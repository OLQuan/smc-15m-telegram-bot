# Cloudflare Worker trigger (free, reliable 15-minute clock)

GitHub's built-in `schedule` trigger has been firing late or not at all, so this small Cloudflare Worker calls the GitHub Actions `workflow_dispatch` API every 15 minutes instead. The Python bot still runs on GitHub Actions — the Worker only replaces the clock.

- Cron: `*/15 * * * *` (minutes 0, 15, 30, 45 UTC)
- Skips the dispatch if a scan is already queued or running (`in_progress` / `queued`), so manual runs or overlaps never pile up
- `GET /` or `/health` — JSON health check
- `POST /trigger` with `Authorization: Bearer <TRIGGER_KEY>` — guarded manual dispatch for testing
- Secrets (set via `wrangler secret put`, never committed): `GITHUB_DISPATCH_TOKEN` (fine-grained GitHub PAT, repo `OLQuan/smc-15m-telegram-bot`, permission **Actions: Read and write**), optional `TRIGGER_KEY`

## Deploy

```bash
npm install
npx wrangler login
npx wrangler deploy
npx wrangler secret put GITHUB_DISPATCH_TOKEN   # paste github_pat_...
npx wrangler secret put TRIGGER_KEY             # optional random string for POST /trigger tests
```

Wrangler prints the Worker URL (`https://smc-15m-trigger.<subdomain>.workers.dev`). Check the trigger and logs in Cloudflare dashboard → **Workers & Pages → smc-15m-trigger → Settings → Trigger events** / **Logs**, or run `npx wrangler tail` to watch dispatches live.

## Test

```bash
curl -s https://smc-15m-trigger.<subdomain>.workers.dev/
curl -s -X POST -H "Authorization: Bearer <TRIGGER_KEY>" https://smc-15m-trigger.<subdomain>.workers.dev/trigger
```

The second call should return `{"dispatched":true,...}` and a new run should appear in the repo's **Actions** tab within seconds.
