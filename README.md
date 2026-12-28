# SMC 15m Strategy → Telegram Alerts (100% free)

Free automation that watches **15 instruments** — 7 FX majors and 8 CME futures — on the 15-minute chart, applies the same SMC rules as `smc_15m_strategy.pine` (the strategy from *"The ONLY 15 Minute Trading Strategy You Need in 2026"*), and sends a Telegram alert whenever a valid buy or sell setup forms.

No TradingView plan, no paid data, no paid server, no API keys.

| Piece | What it uses | Cost |
|---|---|---|
| Market data | Yahoo Finance via `yfinance` (15m + 1h candles, 30 days of history) | free |
| Strategy engine | Pure-Python port of `smc_15m_strategy.pine` (`smc_core.py`) | — |
| Delivery | Telegram Bot API (`sendMessage`) | free |
| Hosting | Your PC (`--loop`) **or** GitHub Actions every 15 min (`--once`) | free |

**Instruments:** EURUSD, GBPUSD, USDJPY, USDCHF, USDCAD, AUDUSD, NZDUSD · GC (Gold), 6E (Euro FX), 6B (British Pound), 6J (Japanese Yen), 6A (Aussie), 6C (Canadian Dollar), 6S (Swiss Franc), 6N (NZ Dollar). (`GPBUSD` is treated as GBPUSD.)

---

## What an alert looks like

```
⚠️ BUY SETUP — EURUSD
Time: 07:15 AM (Lagos, UTC+1)
Date: 28/12/26

Entry: 98.95000
Take Profit: 103.60000
Stop Loss: 97.40000

R:R 1:3.00 · Score 100%
4H: Discount ✓ · FVG: ✓ · EUR/USD
```

- **Time** = the candle-close time of the signal bar in Lagos (WAT = UTC+1 all year, no DST), 12-hour clock. **Date** = DD/MM/YY.
- **Entry** is where the limit order goes (75% retracement of the sweep→BOS leg, exactly like the indicator — or the `ENTRY_FIB` you configure). **Do not buy/sell at market on the alert price**: wait for price to retrace to Entry with a pending order.
- **Take Profit** = opposite extreme of the leg, **Stop Loss** = leg extreme. A 75% entry gives 1:3 R:R; a 71% entry gives about 1:2.45.
- **Score** = 50 (liquidity sweep + BOS) + 25 (4H premium/discount alignment) + 25 (FVG at the entry zone). Only setups with score ≥ `MIN_SCORE` (default 75%) are sent. `POC ★` is an extra, non-scored bonus (futures only).
- Each setup is sent **once** (deduped by symbol + direction + signal candle).

### Follow-up messages (optional, on by default)

After an alert, the bot tracks the setup and sends one short follow-up when it is done:

| Message | Meaning |
|---|---|
| ✅ **TAKE PROFIT HIT** | Limit filled and TP reached (`+3.00R`) |
| 🛑 **STOP LOSS HIT** | Limit filled and SL reached (`-1.00R`) |
| ⌛ **SETUP EXPIRED** | Limit not filled within `EXPIRY_BARS` (60 bars = 15 h) |
| ⏭️ **SETUP MISSED** | Price reached TP before the limit was filled |

If a single 15m candle touches both SL and TP after filling, the bot assumes **SL first** (conservative). Times in follow-ups are the close of the candle where the event happened. Turn follow-ups off with `NOTIFY_OUTCOMES=0` or `--no-outcomes`.

### "No setup formed" notice (on by default)

After every scan that finds **no new setup**, the bot sends a short "I'm alive" message:

```
💤 NO SETUP FORMED
Time: 09:45 AM (Lagos, UTC+1)
Date: 28/12/26
Scanned 15 symbols — no valid SMC setup formed on this scan.
```

- **Time** is the moment of the scan in Lagos (UTC+1, 12-hour clock); **Date** is DD/MM/YY.
- It is **not** sent when the scan alerted a setup, when a found setup failed to send (it is retried next scan instead), when a too-old setup was skipped, or on the silent first (seeding) run.
- Sent **at most once per 15-minute slot** (`state.json` → `last_no_setup_slot`): a duplicate or retried scan in the same slot (e.g. an external trigger plus a late GitHub schedule tick) never double-posts the notice. Failed deliveries are not retried; the next slot reports again.
- **Temporary (auto-deleted after 5 minutes):** after sending, the bot hands the Telegram `message_id` to the Cloudflare Worker (`NOTICE_DELETE_URL` + `NOTICE_DELETE_KEY`, set in the workflow). The Worker's Durable Object alarm wakes up at send time + `NO_SETUP_TTL_SEC` (default `300` seconds), calls Telegram `deleteMessage`, and the notice vanishes from the chat. So the chat stays clean — you still see each notice for 5 minutes as proof of life. If the Worker env is not configured (e.g. a local-only setup) the notice is sent normally and stays in chat.
- With a scan every 15 minutes that is up to **96 messages a day** — including weekends and holidays, when markets are closed; each one shows for 5 minutes and then disappears.
- Turn it off with `NOTIFY_NO_SETUP=0` (local `.env`, or GitHub → Settings → Secrets and variables → Actions → Variables / workflow env) or `--no-idle-alert`.

---

## Folder contents

| File | Purpose |
|---|---|
| `smc_core.py` | Data helpers + strategy engine (port of `smc_15m_strategy.pine`) + message formatting |
| `smc_bot.py` | Runner: Telegram sender, scan/state/dedupe, outcome tracking, preview, loop, CLI |
| `test_smc_core.py` | Offline tests for the strategy engine and message formatting |
| `test_smc_bot.py` | Offline tests for the runner (hello/seed, dedupe, retries, outcomes, scheduling, lock/status) |
| `requirements.txt` | Python dependencies |
| `.env.example` | Template for your Telegram token / chat id and optional settings |
| `install-autostart.ps1` | Windows: registers a logon task so the bot runs hidden in the background, and starts it now |
| `uninstall-autostart.ps1` | Windows: stops the background bot and removes the logon task |
| `start-bot.bat` | Windows: double-click to run `--loop` in a visible console |
| `.github/workflows/smc-bot.yml` | Free GitHub Actions schedule (runs `--once` every 15 min and saves state) |
| `cloudflare-trigger/` | Free Cloudflare Worker: triggers the workflow every 15 min and deletes each NO SETUP FORMED notice 5 minutes after it is sent |

Files created at runtime: `state.json` (the bot's memory — keep it), `bot.log` (background-run log), `state.json.lock` / `state.json.owner` (single-instance lock, removed automatically when the bot stops).

---

## 1. Create your Telegram bot (2 minutes)

1. In Telegram open [@BotFather](https://t.me/BotFather) → send `/newbot` → pick a name and a username ending in `bot`. Copy the **token** (`123456789:AA...`).
2. Send your new bot any message, e.g. `/start` (a bot cannot message you first).
3. Get your **chat id**: open `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` in a browser and find `"chat":{"id":123456789`. That number is `TELEGRAM_CHAT_ID`.
   - **Group:** add the bot to the group, send a message in the group, then open the same URL — the group id is a negative number like `-1001234567890`.
   - **Channel:** add the bot as an administrator and use the channel id (`-100...`).
   - Or message [@userinfobot](https://t.me/userinfobot) to get your personal id.

> If `getUpdates` returns `{"ok":true,"result":[]}`, send another message to the bot and refresh.

## 2. Install and test on your PC

Requires Python 3.10+ (tested on Python 3.13). In PowerShell:

```powershell
cd C:\Users\quadr\Downloads\15m\telegram-bot
python -m pip install -r requirements.txt
Copy-Item .env.example .env
notepad .env            # paste TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID, save
```

Then check everything works:

```powershell
python smc_bot.py --test            # sends "SMC 15m bot connected" to your Telegram
python smc_bot.py --preview 7       # lists the setups the rules found in the last 7 days (no Telegram, no state)
python smc_bot.py --once --dry-run  # one scan now; any alert is printed in the console instead of sent
```

If `--test` arrives in Telegram you are ready to go live.

## 3. Run it

### Option A — keep it running on your PC (`--loop`) — recommended for timing

**Recommended on Windows: run it hidden in the background, starting at every logon**

```powershell
powershell -ExecutionPolicy Bypass -File .\install-autostart.ps1   # registers the task + starts the bot now
python smc_bot.py --status                                         # should say: Runner: RUNNING
```

That registers a Scheduled Task named `SMC15mTelegramBot` which runs `pythonw smc_bot.py --loop` with **no console window**:

- it starts **now** and again at every **logon**, restarts up to 3 times if it crashes, and writes its log to `bot.log` in this folder;
- there is no terminal attached, so closing a window or pressing `Ctrl+C` cannot stop it accidentally;
- a single-instance lock (`state.json.lock`) guarantees only one runner can use `state.json` — starting a second `--loop` or `--once` exits immediately with `another SMC bot instance is already running`;
- to stop it and remove the task: `powershell -ExecutionPolicy Bypass -File .\uninstall-autostart.ps1`.

**Or run it in a visible terminal** (log scrolls in the window; closing the window or pressing `Ctrl+C` stops the bot):

```powershell
python smc_bot.py --loop
```

or double-click `start-bot.bat`.

Either way it scans 30 seconds after every 15-minute candle close (00, 15, 30, 45 minutes UTC).

- The PC must stay **awake and online**.
- After a sleep, crash or restart the background task restarts at logon; anything whose signal candle closed within `MAX_ALERT_AGE_MIN` minutes (default 60) is still alerted, older setups are skipped, and `state.json` prevents duplicates.
- **First run:** the bot sends the "bot connected" hello and silently records the setups already in the 30-day window without alerting them. That is deliberate — you don't get spammed with stale history. Start the bot before the session you care about.
- **Check any time:** `python smc_bot.py --status` prints `Runner: RUNNING` (pid, next scan time) or `NOT running`, plus the last scan and history. It exits with code 1 when no runner is active. Allow ~10 s after a start/logon for Python to import its libraries.
- **Background log:** `bot.log` next to the script (rotated to `bot.log.1` once it passes ~2 MB).
- The bot never modifies its own state while `--dry-run` is on.

### Option B — GitHub Actions, every 15 minutes, no PC needed — **runs with your PC off**

This copy is already deployed as **https://github.com/OLQuan/smc-15m-telegram-bot** (public repo, `main` branch):

- `.github/workflows/smc-bot.yml` runs `python smc_bot.py --once` from GitHub's servers on the schedule `*/15 * * * *` (every 15 minutes, 24/7) and can also be started by hand (**Actions** tab → *SMC 15m Telegram alerts* → **Run workflow**).
- `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` live in **Settings → Secrets and variables → Actions** (encrypted; they are not in the code and the `.env` file is not in the repo).
- After each scan the workflow commits `state.json` back to `main` (`chore: bot state … [skip ci]`), so dedupe and outcome tracking survive between runs. Pull the repo before editing files locally.
- The local Windows task (`SMC15mTelegramBot`) was removed when this went live, so only one runner is active. Do not re-enable local `--loop` on the same Telegram chat — two runners with separate `state.json` files send duplicate alerts.

To deploy the same thing under a different GitHub account/repo:

1. Create a GitHub repository and upload **the contents of this `telegram-bot` folder**, including the hidden `.github` folder. Easiest: `git init`, commit, push — or drag the files into GitHub's web uploader.
2. Repo → **Settings → Secrets and variables → Actions → New repository secret**:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
3. **Actions** tab → *SMC 15m Telegram alerts* → **Run workflow** once. That first run seeds state and sends the hello message.
4. Done. `.github/workflows/smc-bot.yml` runs `python smc_bot.py --once` at `*/15 * * * *` and commits `state.json` back to the repo, so dedupe and outcome tracking survive between runs.

Things to know about the free GitHub option:

- **Make the repo public for truly unlimited free runs.** GitHub-hosted Actions minutes are free and unlimited for public repositories. On a **private** repo the free allowance is 2,000 minutes/month, and 96 runs/day × ~1 billed minute per run uses about 2,900 minutes/month — you would run out before the month ends. Nothing sensitive is stored in a public repo: the bot token and chat id are only in encrypted Actions secrets, and `state.json` contains just symbol stats and alert history.
- **Scheduled jobs are best-effort.** GitHub can start them 1–15+ minutes late (occasionally skip one) when busy. The alert text always shows the correct signal-candle close time, and alerts still go out as long as the delay is within `MAX_ALERT_AGE_MIN` (default 60 min). For the freshest timing use Option A on a PC that stays on.
- **Scheduled workflows are disabled after 60 days without repository activity.** The bot's state commits normally count as activity, so this only matters if scheduled runs have already stopped; re-enable it in the Actions tab.
- **Run only one runner per Telegram chat** (Option A **or** Option B, not both; or use a different `TELEGRAM_CHAT_ID`). Each has its own `state.json`.
- The workflow needs Actions enabled (default) and write permission for `GITHUB_TOKEN`: `permissions: contents: write` is set in the YAML, and the repo setting **Settings → Actions → General → Workflow permissions** must be "Read and write permissions" (set on the deployed repo via the API).

#### If GitHub's own schedule does not fire (known GitHub issue) — reliable free external trigger

GitHub's `schedule` event is best-effort and has been unreliable platform-wide (runs hours late or never created at all, with no error). Symptoms: **Actions** shows no `schedule` runs while **Run workflow** works instantly and `state.json` stops updating. GitHub recommends nothing better than waiting; the practical fix is an outside clock that calls the workflow every 15 minutes.

The repo ships a tiny **Cloudflare Worker** for exactly this (`cloudflare-trigger/`). It runs on Cloudflare's free plan, calls GitHub's `workflow_dispatch` API at minutes `0, 15, 30, 45` UTC, and skips the call if a scan is already queued or running. The Python bot still runs on GitHub Actions — the Worker only replaces the clock. The same Worker also **deletes each `NO SETUP FORMED` notice 5 minutes after it is sent** (the bot POSTs the Telegram `message_id` to `/schedule-delete`; the alarm wakes at send + 5 min and calls Telegram `deleteMessage`).

Its clock is a self-renewing **Durable Object alarm** (SQLite-backed, included in the Workers Free plan) rather than a Workers Cron Trigger, because the Cloudflare account's 5 free cron-trigger slots are already used by another Worker (`ema200-sweep-reclaim-bot`). No cron slot is needed; if one ever frees up, uncomment `[triggers] crons` in `cloudflare-trigger/wrangler.toml` to add a redundant cron clock.

**One-time setup:**

1. **Create a fine-grained GitHub token limited to this repository:**
   - GitHub → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**
   - **Repository access:** Only select repositories → `smc-15m-telegram-bot`
   - **Permissions → Repository permissions → Actions: Read and write** (the only permission the Worker needs: dispatch + check for running scans)
   - Set an **expiration** (e.g. 1 year) and put a reminder in your calendar — an expired token makes the trigger fail.
2. **Deploy the Worker** (Node.js installed; commands in `cloudflare-trigger/`):
   ```bash
   cd cloudflare-trigger
   npm install
   npx wrangler login            # opens the browser → Allow
   npx wrangler deploy           # prints https://smc-15m-trigger.<subdomain>.workers.dev
   npx wrangler secret put GITHUB_DISPATCH_TOKEN   # paste the fine-grained github_pat_... token
   npx wrangler secret put TRIGGER_KEY             # random string: protects /trigger, /arm, /status, /schedule-delete
   npx wrangler secret put TELEGRAM_BOT_TOKEN      # same bot token as the GitHub secret (used for deleteMessage)
   npx wrangler secret put TELEGRAM_CHAT_ID        # same chat id as the GitHub secret
   ```
   Wrangler reads secret values from stdin and stores them encrypted on Cloudflare — never in the repo. Add the Worker's `TRIGGER_KEY` value as the GitHub Actions secret **`CLOUDFLARE_TRIGGER_KEY`** (Settings → Secrets and variables → Actions) so the bot can schedule notice deletions; the workflow already passes `NOTICE_DELETE_URL`, `NOTICE_DELETE_KEY` and `NO_SETUP_TTL_SEC=300`.
3. **Arm the clock and test it:** `POST https://smc-15m-trigger.<subdomain>.workers.dev/arm` with header `Authorization: Bearer <TRIGGER_KEY>` → returns `{"armed":true,"alarm_utc":"...T16:15:00.000Z"}`. Then `POST .../trigger` → expect `{"dispatched":true,...}` (HTTP 200) and a new run in the **Actions** tab within seconds. `GET /` is a public JSON health check; `GET /status` (with the key) shows the next alarm time, pending notice deletions, the last few deletion results (`recent_deletes`), and whether GitHub/Telegram are configured.
4. **Verify the clock:** in Cloudflare dashboard → **Workers & Pages → smc-15m-trigger → Logs** (or `npx wrangler tail`) you should see `{"event":"alarm",...,"dispatched":true,...}` at `:00/:15/:30/:45` UTC and, 5 minutes after each no-setup notice, `{"event":"delete","message_id":...,"ok":true}`. From then on the Actions tab gets runs at those times with no PC or website account involved.

Notes:
- If cron-job.org (or any other dispatcher) is also configured, delete it so only one clock triggers scans.
- The `schedule:` trigger in the workflow YAML is left as a dormant backup; it is harmless: the bot dedupes alert keys, `NO SETUP FORMED` is sent at most once per 15-minute slot (`last_no_setup_slot`), and the workflow's `concurrency` group stops two runs overlapping, so a duplicate trigger never double-posts.
- The Cloudflare free plan limit for a Worker request is 10 ms CPU; this Worker only makes 1–3 small `fetch` calls, so it stays far below that (network wait time does not count as CPU). The Durable Object alarm is a single tiny storage read/write per 15 minutes, far inside the free daily Durable Objects allowance.

### Option C — always-on spare machine / Raspberry Pi / free-tier VM

Exactly the same as Option A on Linux/macOS: `python smc_bot.py --loop` under `tmux`, `screen` or systemd. Nothing in the code is Windows-specific.

---

## Configuration

Everything except the two Telegram values is optional. Set them in `.env` (local) or as workflow env / repository variables (GitHub Actions).

| Variable | Default | Meaning |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — | Bot token from @BotFather (required) |
| `TELEGRAM_CHAT_ID` | — | Your chat / group / channel id (required) |
| `MAX_ALERT_AGE_MIN` | `60` | Ignore setups whose signal candle closed longer ago than this (minutes). Delayed scans inside this window still alert with the original candle time. |
| `NOTIFY_OUTCOMES` | `1` | `1` = send TP / SL / expired / missed follow-ups, `0` = alerts only |
| `NOTIFY_NO_SETUP` | `1` | `1` = send the "NO SETUP FORMED" message after every scan with no new setup (up to 96/day), `0` = quiet scans send nothing |
| `NO_SETUP_TTL_SEC` | `300` | Seconds before each "NO SETUP FORMED" notice is auto-deleted by the Cloudflare Worker (300 = 5 minutes) |
| `NOTICE_DELETE_URL` | — | Cloudflare Worker endpoint that schedules the deletion, e.g. `https://smc-15m-trigger.olquan.workers.dev/schedule-delete`. Unset = notices stay in chat |
| `NOTICE_DELETE_KEY` | — | Shared key for that endpoint = the Worker's `TRIGGER_KEY` (stored as GitHub secret `CLOUDFLARE_TRIGGER_KEY`) |
| `HELLO_ON_FIRST_RUN` | `1` | `1` = send the "bot connected" message on the first real scan |
| `FRESH_RETRIES` | `2` | Extra refetches when Yahoo has not yet published the just-closed candle |
| `FRESH_PAUSE_SEC` | `20` | Seconds between those refetches |
| `MIN_SCORE` | `75` | Minimum score to alert (50 sweep+BOS, +25 4H alignment, +25 FVG). `100` = only fully-aligned setups with FVG |
| `ENTRY_FIB` | `75` | Entry retracement level in % of the leg |
| `ALT_FIB` | `71` | Secondary level: with `USE_ALT_FIB=1` the FVG check zone spans `ALT_FIB…ENTRY_FIB` |
| `USE_ALT_FIB` | `1` | `1` = FVG zone from ALT_FIB to ENTRY_FIB, `0` = ±2% of leg around ENTRY_FIB |
| `HTF_HOURS` | `4` | Higher-timeframe bias anchor (hours; bars start at 00/04/08/12/16/20 UTC) |
| `HTF_LOOKBACK` | `30` | Number of 4H bars in the premium/discount range |
| `PIV_LEFT` / `PIV_RIGHT` | `5` / `3` | Swing pivot look-back / look-forward (15m bars) |
| `SWEEP_LOOKBACK` | `20` | Max bars between liquidity sweep and BOS |
| `IMB_TOL_PCT` | `0` | FVG overlap tolerance, % of leg range |
| `POC_TOL_PCT` | `10` | POC bonus tolerance around the entry zone, % of leg range |
| `EXPIRY_BARS` | `60` | Unfilled setups expire after this many 15m bars |

### Command-line options

```
python smc_bot.py --test                  send a Telegram test message
python smc_bot.py --preview 7             setups from the last N days (1–30), no Telegram, no state
python smc_bot.py --once                  scan once, send alerts, save state (cron / GitHub Actions)
python smc_bot.py --loop                  run forever, scanning after every 15m close
python smc_bot.py --status                is a runner active right now? + last scan / history summary
  --dry-run             print alerts to the console instead of sending; state is not saved
  --symbols EURUSD,GC   only selected symbols (e.g. while testing)
  --state PATH          state file (default: state.json beside the script)
  --delay 30            loop mode: seconds to wait after a candle close before scanning
  --max-age 60          override MAX_ALERT_AGE_MIN
  --no-hello            don't send the start-up message on the first run
  --no-outcomes         don't send TP / SL / expired / missed follow-ups
  --no-idle-alert       don't send the "NO SETUP FORMED" message on scans with no new setup
  --no-wait-fresh       don't refetch when the newest candle is not yet published
```

---

## How it works

1. **Data.** Every scan downloads 15-minute and 1-hour candles for all symbols from Yahoo Finance in two batched requests (single-threaded, which avoids yfinance's SQLite cookie-cache "database is locked" race on fresh CI runners). If the batch drops a symbol, that symbol is refetched on its own and merged back in. Only *closed* candles are used (nothing repaints). If the newest 15m candle is not published yet just after a close, the bot waits and refetches up to `FRESH_RETRIES` times.
2. **4H bias.** Completed 1h candles are resampled into 4H bars (00/04/08/12/16/20 UTC). For each 4H bar the 30-bar range high/low gives an equilibrium (50%); close above = **premium**, below = **discount**. A *timeline* of this bias is built, so every 15m bar is scored with the bias that was current at **its** close — delayed scans and `--preview` therefore match what the live bot would have seen (not today's bias applied to old setups).
3. **Setup detection** (identical rules to `smc_15m_strategy.pine`):
   - confirmed swing highs/lows: pivot with `PIV_LEFT` bars on the left and `PIV_RIGHT` on the right;
   - **liquidity sweep**: wick beyond the most recent confirmed swing, close back inside;
   - **BOS** within `SWEEP_LOOKBACK` bars: close beyond the opposite swing;
   - leg = highest high to lowest low from the sweep bar to the BOS bar;
   - **entry** = limit at `ENTRY_FIB`% retracement, valid only if it sits on the retracement side of the BOS close;
   - **SL** = leg extreme, **TP** = opposite leg extreme;
   - **score** = 50 + 25 if 4H bias aligns (discount for buys, premium for sells) + 25 if an FVG overlapping the entry zone formed inside the leg between sweep and BOS;
   - **POC** (bonus, not scored) = approximate volume-profile POC of the leg near the entry zone — needs volume, so it shows on futures and never on Yahoo FX (volume is 0).
4. **Alerting.** New setups are deduped via `state.json` (`alerts_sent`), formatted, and sent with the Telegram Bot API. Alert time = close time of the BOS candle, shown in Lagos time (UTC+1) on a 12-hour clock. Every normal scan that produced no new setup alert instead sends the `NO SETUP FORMED` notice (scan time + date); failed notices are not retried (the next scan reports again) and quiet notices never fire on the seeding run.
5. **State & recovery.** State is saved (atomically) after every delivered alert/follow-up, not just at the end of a scan. If Telegram fails, the setup is **not** marked as sent and is retried on the next scan (inside `MAX_ALERT_AGE_MIN`). Follow-ups that fail to send stay in `open_setups` and are retried next scan.

`state.json` is the bot's memory: dedupe keys (last 45 days), open setups being tracked, per-symbol last-seen bar and 4H state, and simple stats (`alerts`, `tp`, `sl`, `no_setup`). Deleting it resets the bot (next scan becomes a silent first run again). Yahoo's "30d" of 15m data can reach back about six weeks, hence the 45-day horizon.

`--once` and `--loop` hold an OS-level lock (`state.json.lock`) for as long as they run. If a second copy targets the same state file it exits immediately instead of scanning. The OS drops the lock automatically if the process dies, so a leftover lock file never blocks a restart. Background runs via `pythonw.exe` have no console, so their output goes to `bot.log`.

---

## Tests

```powershell
python test_smc_core.py     # strategy math, bias timeline, time/date formatting
python test_smc_bot.py      # runner: seeding, dedupe, retries, outcome tracking, scheduling, lock/status
```

Both are fully offline (synthetic candles, fake sender) and print `ALL PASS`.

---

## Limitations — please read

- **Yahoo Finance data is free and indicative.** Spot-FX prices can differ from your broker's feed, and futures are Yahoo's continuous front-month contracts, which roll. Always confirm a level on your own chart before placing an order.
- **Yahoo's 15m feed can lag** a little after a close; the bot's freshness retry covers the common case, but during heavy load or feed hiccups an alert can arrive a few minutes late or be skipped if the delay exceeds `MAX_ALERT_AGE_MIN`.
- **FX has no volume on Yahoo**, so the POC bonus only appears on futures (GC, 6E, 6B, 6J, 6A, 6C, 6S, 6N).
- **This is an alert tool, not auto-trading and not financial advice.** It places no orders. A 1:3 R:R strategy is expected to take losses most of the time; risk only what you can afford to lose.
- **Market hours:** the market is closed over the weekend (roughly Fri 22:00 UTC → Sun 22:00 UTC) and on holidays; stale candles produce no new setups. With the default `NOTIFY_NO_SETUP=1` the bot still sends the "NO SETUP FORMED" notice every scan (that is how you know it is alive) — set `NOTIFY_NO_SETUP=0` if you prefer silence when nothing happens.
- **GitHub Actions timing** is best-effort (see above). For dependable timing run `--loop` on a machine you control.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Missing Telegram credentials` | `.env` not created or values empty / misspelled. Copy `.env.example` → `.env`, or add the GitHub secrets. |
| `Telegram sendMessage failed: HTTP 401` | Wrong bot token. Re-copy it from @BotFather. |
| `HTTP 400 ... chat not found` | Wrong chat id, or you never sent your bot a message. Send `/start` to the bot, re-read `getUpdates`. For groups the id is negative. |
| `HTTP 403 ... bot was blocked by the user` | You blocked the bot, or the bot is not a member/admin of the target chat. |
| `Yahoo Finance download failed ... empty response` | Transient Yahoo rate limit or outage; the bot retries automatically. If it persists, wait a few minutes and `pip install -U yfinance`. |
| No alerts for hours | Normal — setups are selective (score ≥ 75). If the bot is running you still get a `NO SETUP FORMED` message after every quiet scan (`NOTIFY_NO_SETUP=1`, default). Check `python smc_bot.py --preview 1` or run `--once --dry-run`; also check weekends/holidays and the Actions log. |
| "NO SETUP FORMED" notices stay in the chat | Auto-delete needs the Cloudflare Worker: check the GitHub secrets include `CLOUDFLARE_TRIGGER_KEY`, the workflow passes `NOTICE_DELETE_URL`, `NOTICE_DELETE_KEY`, `NO_SETUP_TTL_SEC`, and the Worker has `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` secrets. The Actions log shows `no-setup notice message_id=... will be deleted at HH:MM:SS UTC` when it works, or a `[warn] no-setup notice deletion ...` line when not. |
| Too many "NO SETUP FORMED" messages | One is sent per quiet scan (up to 96/day) and auto-deletes after 5 minutes (`NO_SETUP_TTL_SEC`). Set `NOTIFY_NO_SETUP=0` (or `--no-idle-alert`) to receive only real setups and follow-ups. |
| Alert time looks "off" | Times are Lagos (UTC+1) 12-hour, taken from the **signal candle's close** — not the moment Telegram delivered it. |
| GitHub workflow didn't run | Check the **Actions** tab: if there are only manual `workflow_dispatch` runs and no `schedule` runs, GitHub's scheduler has dropped/never created them (known GitHub issue — see *reliable free external trigger* under Option B), or the workflow is disabled after 60 days of inactivity (re-enable it). Confirm the repo has Actions enabled. |
| Alerts stopped for hours while the PC was off | Check the repo's Actions tab; if the last run is a manual run hours ago, GitHub's schedule is not firing — deploy the Cloudflare Worker trigger (Option B → *reliable free external trigger*) and check its **Logs** / **Trigger events** in the Cloudflare dashboard. |
| Is it actually running? | `python smc_bot.py --status` → `Runner: RUNNING` shows pid + next scan time; `NOT running` (exit code 1) means nothing is watching the market. |
| `Runner: NOT running` in `--status` | Start it with `powershell -ExecutionPolicy Bypass -File .\install-autostart.ps1` (background, auto-start at logon) or `python smc_bot.py --loop`. Right after a start allow ~10 s for Python imports. |
| `another SMC bot instance is already running` | Normal when the background task is already running — the new copy exits to prevent duplicates. Check `python smc_bot.py --status`. |
| Task stops when I log off / PC sleeps | The bot needs your Windows session awake and online. `--status` will say `NOT running`; the logon task restarts it next time you sign in. |
| Duplicate alerts | Two runners with **separate** `state.json` files (e.g. local `--loop` **and** GitHub Actions, or two PCs). The lock stops duplicates only on the same machine + state file. Run only one runner. |

---

*Strategy source: `smc_15m_strategy.pine` in the parent folder (`README-smc-indicator.md`, `strategy-analysis.md`). Trading involves substantial risk; this tool only reports what the rules detect on free Yahoo Finance candles.*
