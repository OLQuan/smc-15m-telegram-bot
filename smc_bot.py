"""smc_bot.py — Telegram alert runner for the 15m SMC strategy (100% free stack).

Data: Yahoo Finance (no API key) · Alerts: Telegram Bot API · Hosting: your PC or GitHub Actions.

Modes
  python smc_bot.py --test          send a test message (verifies token + chat id)
  python smc_bot.py --once          scan once, send alerts for new setups, save state
  python smc_bot.py --loop          run continuously — scans after every 15m candle close
  python smc_bot.py --preview 7     print setups from the last 7 days (no sending, no state)
  python smc_bot.py --status        is a runner active right now? + state.json summary

Only one runner may use a given state file at a time: --once and --loop take an OS-level lock
(``<state>.lock``) and a second instance exits immediately instead of sending duplicate alerts.
When started with pythonw.exe (no console window) output is written to ``bot.log``.

Options
  --dry-run              print messages instead of sending them; never saves state
  --symbols EURUSD,GC    restrict to a subset (debug)
  --delay 30             seconds to wait after each 15m close before scanning (loop mode)
  --state PATH           state file (default: state.json beside this script)
  --max-age 60           ignore setups older than N minutes (delayed scans still alert inside this window)
  --no-hello             don't send the "bot is live" message on the first run
  --no-outcomes          don't send TP/SL/Expired/Missed follow-up messages
  --no-idle-alert        don't send the "no setup formed" message after scans with no new setup
  --no-wait-fresh        don't retry when Yahoo has not yet published the just-closed candle

How it works
  - Every scan downloads 15m + 1h candles from Yahoo Finance and runs the same SMC rules as
    smc_15m_strategy.pine (sweep → BOS → 75% fib limit, SL at leg extreme, TP at opposite extreme).
  - The 4H premium/discount bias is evaluated as of each 15m bar's close (historical timeline),
    so delayed scans and --preview score setups with the bias that was actually current then.
  - Each setup is alerted once (deduped by symbol + direction + signal bar) via state.json.
  - The very first real scan only seeds existing history (no old alerts) and sends a hello message.
  - After an alert, the setup is tracked: TP hit / SL hit / expired unfilled / missed (TP before
    fill) produces a short follow-up message. Intrabar order is conservative: if a bar touches
    both SL and TP after fill, SL is assumed first.
  - Every normal scan that finds no new setup sends a short "NO SETUP FORMED" message (time/date
    in Lagos) so you know the bot is alive. The silent seeding scan and scans where a setup
    formed but failed to send never claim "no setup". At most one notice per 15-minute slot,
    so duplicate/retried runs inside the same slot never double-post. When NOTICE_DELETE_URL +
    NOTICE_DELETE_KEY are set (Cloudflare Worker), each notice is deleted from the chat
    NO_SETUP_TTL_SEC (default 300 s = 5 minutes) after it was sent.

Environment (.env file beside this script, or real env vars / GitHub secrets)
  TELEGRAM_BOT_TOKEN   from @BotFather
  TELEGRAM_CHAT_ID     your chat / group / channel id
  MAX_ALERT_AGE_MIN    ignore setups older than this many minutes (default 60)
  NOTIFY_OUTCOMES      1 = also send TP/SL/Expired/Missed follow-ups (default 1)
  NOTIFY_NO_SETUP      1 = send a "no setup formed" message after scans with no new setup (default 1)
  NO_SETUP_TTL_SEC     auto-delete each "no setup formed" notice after this many seconds (default 300)
  NOTICE_DELETE_URL    Cloudflare Worker /schedule-delete endpoint that performs the deletion
  NOTICE_DELETE_KEY    Worker TRIGGER_KEY (auth for NOTICE_DELETE_URL)
  HELLO_ON_FIRST_RUN   1 = send the start-up message on first run (default 1)
  FRESH_RETRIES        refetch attempts when the newest candle is not yet published (default 2)
  FRESH_PAUSE_SEC      seconds between refetch attempts (default 20)
  plus optional strategy overrides: MIN_SCORE, ENTRY_FIB, ALT_FIB, HTF_HOURS, HTF_LOOKBACK,
  PIV_LEFT, PIV_RIGHT, SWEEP_LOOKBACK, USE_ALT_FIB, IMB_TOL_PCT, POC_TOL_PCT, EXPIRY_BARS
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import pandas as pd
import requests

from smc_core import (
    BAR_MINUTES, SYMBOL_BY_CODE, SYMBOLS, Settings, Setup, SymbolDef,
    build_no_setup_message, build_outcome_message, build_setup_message, build_test_message,
    clean_ohlcv, completed_bars, compute_htf_bias, detect_setups, fetch_data,
    htf_bias_timeline, lagos_time, setup_alert_time_utc,
)

SCRIPT_DIR = Path(__file__).resolve().parent
STATE_VERSION = 1


# ───────────────────────────── Config / env ─────────────────────────────────
def load_dotenv() -> None:
    """Load KEY=VALUE pairs from .env (script dir first, then cwd). Real env vars win."""
    for p in (SCRIPT_DIR / ".env", Path.cwd() / ".env"):
        try:
            if not p.exists():
                continue
            for raw in p.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
        except Exception as ex:  # noqa: BLE001
            log(f"[warn] could not read {p}: {ex}")


def env_flag(name: str, default: str = "1") -> bool:
    return str(os.environ.get(name, default)).strip().lower() not in ("0", "false", "no", "off", "")


def env_num(name: str, default, cast):
    try:
        return cast(str(os.environ.get(name, default)).strip())
    except Exception:  # noqa: BLE001
        return cast(default)


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}Z {msg}", flush=True)


def selected_symbols(arg: str) -> list[SymbolDef]:
    if not arg.strip():
        return list(SYMBOLS)
    wanted = [x.strip().upper() for x in arg.split(",") if x.strip()]
    out, unknown = [], []
    for code in wanted:
        if code in SYMBOL_BY_CODE:
            out.append(SYMBOL_BY_CODE[code])
        else:
            unknown.append(code)
    if unknown:
        raise SystemExit(f"Unknown symbol(s): {', '.join(unknown)}. Valid: {', '.join(s.code for s in SYMBOLS)}")
    return out


# ───────────────────────────── Telegram ─────────────────────────────────────
def tg_send(token: str, chat_id: str, text: str, retries: int = 3, timeout: int = 20) -> int:
    """Send an HTML message via Telegram Bot API. Returns the sent message_id. Raises RuntimeError on failure."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    last = None
    for attempt in range(1, retries + 1):
        try:
            r = requests.post(url, json=payload, timeout=timeout)
            try:
                data = r.json()
            except Exception:  # noqa: BLE001
                data = {}
            if r.status_code == 200 and data.get("ok"):
                return int((data.get("result") or {}).get("message_id") or 0)
            last = f"HTTP {r.status_code}: {data.get('description', r.text[:200])}"
            if r.status_code in (400, 401, 403, 404):  # config error — no point retrying
                break
        except Exception as ex:  # noqa: BLE001
            last = f"{type(ex).__name__}: {ex}"
        if attempt < retries:
            time.sleep(2.0 * attempt)
    raise RuntimeError(f"Telegram sendMessage failed: {last}")


def make_sender(token: str, chat_id: str, dry_run: bool):
    """Returns send(text) -> message_id (int) or False. In dry-run mode prints the message instead."""
    if dry_run:
        def _console(text: str) -> bool:
            print("\n" + "═" * 46)
            print(text)
            print("═" * 46, flush=True)
            return True
        return _console

    def _telegram(text: str):
        try:
            return tg_send(token, chat_id, text)
        except Exception as ex:  # noqa: BLE001
            log(f"[error] {ex}")
            return False
    return _telegram


def make_delete_scheduler(url: str, key: str, timeout: int = 20) -> Callable[[int, datetime], bool]:
    """Returns schedule(message_id, delete_after) -> bool.

    Tells the Cloudflare Worker to delete a Telegram message at `delete_after` (UTC).
    The Worker runs the actual Bot API deleteMessage call — GitHub Actions exits long before then.
    """
    endpoint = url.rstrip("/")

    def _schedule(message_id: int, delete_after: datetime) -> bool:
        try:
            when = pd.Timestamp(delete_after).tz_convert("UTC")
        except Exception:  # noqa: BLE001
            when = pd.Timestamp(delete_after, tz="UTC")
        payload = {"message_id": int(message_id), "delete_after_utc": when.isoformat()}
        try:
            r = requests.post(endpoint, json=payload, timeout=timeout,
                              headers={"Authorization": f"Bearer {key}"})
            data = {}
            try:
                data = r.json()
            except Exception:  # noqa: BLE001
                pass
            if r.status_code == 200 and data.get("scheduled"):
                return True
            log(f"[warn] could not schedule notice deletion: HTTP {r.status_code}: {r.text[:160]}")
        except Exception as ex:  # noqa: BLE001
            log(f"[warn] could not schedule notice deletion: {type(ex).__name__}: {ex}")
        return False

    return _schedule


# ───────────────────────────── State ────────────────────────────────────────
def new_state() -> dict:
    return {"version": STATE_VERSION, "initialized": False, "symbols": {},
            "alerts_sent": [], "open_setups": [],
            "stats": {"alerts": 0, "tp": 0, "sl": 0, "no_setup": 0},
            "last_no_setup_slot": None, "last_scan_utc": None}


def load_state(path: str) -> dict:
    if not path or not os.path.exists(path):
        return new_state()
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
    except Exception as ex:  # noqa: BLE001
        log(f"[warn] state file {path} unreadable ({ex}) — starting fresh")
        return new_state()
    if not isinstance(st, dict):
        return new_state()
    base = new_state()
    for k, v in base.items():
        st.setdefault(k, v)
    st.setdefault("stats", {}).setdefault("alerts", 0)
    st["stats"].setdefault("tp", 0)
    st["stats"].setdefault("sl", 0)
    st["stats"].setdefault("no_setup", 0)
    st.setdefault("last_no_setup_slot", None)
    return st


def save_state(path: str, st: dict) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


# ───────────────────────────── Single-instance lock ─────────────────────────
class InstanceLock:
    """Advisory lock so two runners never scan/send for the same state file at once.

    The OS releases the lock the moment the process dies, so a leftover .lock file is
    harmless. ``<state>.owner`` holds pid/start info for ``--status`` while the lock is held.
    """

    def __init__(self, state_path: str):
        self.path = f"{state_path}.lock"
        self.owner_path = f"{state_path}.owner"
        self._fh = None

    def acquire(self) -> bool:
        if self._fh is not None:
            return True
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            fh = open(self.path, "a+b")
        except OSError:
            return False
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        try:
            started = datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M:%S UTC")
            Path(self.owner_path).write_text(f"pid {os.getpid()} · started {started}\n", encoding="utf-8")
        except OSError:
            pass
        return True

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            self._fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self._fh.close()
        finally:
            self._fh = None
            try:
                os.remove(self.owner_path)
            except OSError:
                pass

    def owner(self) -> str:
        try:
            return Path(self.owner_path).read_text(encoding="utf-8").strip()
        except OSError:
            return ""


def acquire_instance_lock(state_path: str, attempts: int = 5, pause: float = 0.4) -> InstanceLock | None:
    """Become the one active runner for this state file, or return None if another holds the lock."""
    lock = InstanceLock(state_path)
    for i in range(attempts):
        if lock.acquire():
            return lock
        if i < attempts - 1:
            time.sleep(pause)
    return None


# ───────────────────────────── Outcome tracking ─────────────────────────────
def advance_outcome(rec: dict, df: pd.DataFrame | None) -> tuple[str, pd.Timestamp] | None:
    """Advance a sent setup through Pending → Filled → TP/SL/Expired/Missed.

    Mutates `rec` (filled flag, last_eval_bar_utc, result). Returns (status, bar_start_utc)
    once resolved — the stored result is returned again on later calls until the caller
    successfully delivers the follow-up and drops the record.
    """
    if rec.get("result"):
        r = rec["result"]
        return r["status"], pd.Timestamp(r["when"])
    if df is None or df.empty:
        return None
    idx = df.index
    created = pd.Timestamp(rec["created_bar_utc"])
    pos_c = int(idx.searchsorted(created, side="left"))
    if pos_c >= len(idx) or idx[pos_c] != created:
        rec["result"] = {"status": "Expired", "when": idx[-1].isoformat()}
        r = rec["result"]
        return r["status"], pd.Timestamp(r["when"])

    pos = pos_c + 1
    if rec.get("last_eval_bar_utc"):
        pos = max(pos, int(idx.searchsorted(pd.Timestamp(rec["last_eval_bar_utc"]), side="right")))

    d = int(rec["dir"])
    entry = float(rec["entry"])
    sl = float(rec["sl"])
    tp = float(rec["tp"])
    expiry = int(rec.get("expiry_bars", 60))

    for k in range(pos, len(idx)):
        hi = float(df["High"].iloc[k])
        lo = float(df["Low"].iloc[k])
        bars_since = k - pos_c
        if not rec.get("filled"):
            if d == 1:
                if lo <= entry:
                    rec["filled"] = True
                elif hi >= tp:
                    rec["result"] = {"status": "Missed", "when": idx[k].isoformat()}
                    break
            else:
                if hi >= entry:
                    rec["filled"] = True
                elif lo <= tp:
                    rec["result"] = {"status": "Missed", "when": idx[k].isoformat()}
                    break
            if not rec.get("filled") and bars_since >= expiry:
                rec["result"] = {"status": "Expired", "when": idx[k].isoformat()}
                break
        if rec.get("filled"):
            if d == 1:
                if lo <= sl:                       # conservative: SL first if both touched
                    rec["result"] = {"status": "SL", "when": idx[k].isoformat()}
                    break
                if hi >= tp:
                    rec["result"] = {"status": "TP", "when": idx[k].isoformat()}
                    break
            else:
                if hi >= sl:
                    rec["result"] = {"status": "SL", "when": idx[k].isoformat()}
                    break
                if lo <= tp:
                    rec["result"] = {"status": "TP", "when": idx[k].isoformat()}
                    break
        rec["last_eval_bar_utc"] = idx[k].isoformat()

    if rec.get("result"):
        r = rec["result"]
        return r["status"], pd.Timestamp(r["when"])
    return None


# ───────────────────────────── Scan ─────────────────────────────────────────
@dataclass
class RunConfig:
    symbols: list[SymbolDef]
    settings: Settings
    sender: Callable[[str], bool]
    state_path: str = ""
    dry_run: bool = False
    max_alert_age_min: float = 60.0
    notify_outcomes: bool = True
    notify_no_setup: bool = True
    # Optional callback (message_id, delete_after_utc) -> bool: schedules the no-setup
    # notice for auto-deletion after `no_setup_ttl_sec` seconds (Cloudflare Worker).
    delete_scheduler: Optional[Callable[[int, datetime], bool]] = None
    no_setup_ttl_sec: float = 300.0
    hello: bool = True
    freshness_retries: int = 2
    freshness_pause: float = 20.0
    delay_seconds: float = 30.0
    now_fn: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))


def alert_key(symbol: str, direction: int, bar_utc) -> str:
    """Dedupe key: one alert per symbol + direction + signal bar."""
    return f"{symbol}|{int(direction)}|{pd.Timestamp(bar_utc).isoformat()}"


def setup_key(st: Setup) -> str:
    return alert_key(st.symbol, st.direction, st.signal_bar_utc)


def _persist(cfg: RunConfig, state: dict) -> None:
    if cfg.dry_run or not cfg.state_path:
        return
    try:
        save_state(cfg.state_path, state)
    except Exception as ex:  # noqa: BLE001
        log(f"[warn] could not save state to {cfg.state_path}: {ex}")


def market_open_approx(now_utc: datetime) -> bool:
    """Rough FX/CME trading week: closed Fri 22:00 UTC → Sun 22:00 UTC (holidays ignored)."""
    t = pd.Timestamp(now_utc).tz_convert("UTC")
    wd = t.weekday()                                   # Mon=0 … Sun=6
    if wd == 5:
        return False
    if wd == 6:
        return t.hour >= 22
    if wd == 4:
        return t.hour < 22
    return True


def newest_completed_bar(raw, symbols, minutes: int, now: pd.Timestamp):
    """Newest fully-closed bar (across all symbols) in a raw yf.download() frame."""
    best = None
    for sym in symbols:
        df = completed_bars(clean_ohlcv(raw, sym.yahoo), minutes, now)
        if not df.empty:
            t = df.index[-1]
            if best is None or t > best:
                best = t
    return best


def fetch_fresh(cfg: RunConfig, now: pd.Timestamp, fetch_fn=fetch_data):
    """Fetch data; right after a candle close Yahoo can take a moment to publish the new bar,
    so retry a few times if the newest candle is missing (only during market hours)."""
    raw15, raw1h = fetch_fn(cfg.symbols)
    if cfg.freshness_retries <= 0 or not market_open_approx(now.to_pydatetime()):
        return raw15, raw1h
    expected15 = now.floor("15min") - pd.Timedelta(minutes=BAR_MINUTES)
    expected1h = (now - pd.Timedelta(minutes=60)).floor("60min")
    just_closed = (now - now.floor("15min")) <= pd.Timedelta(minutes=5)
    for attempt in range(cfg.freshness_retries + 1):
        newest15 = newest_completed_bar(raw15, cfg.symbols, BAR_MINUTES, now)
        newest1h = newest_completed_bar(raw1h, cfg.symbols, 60, now)
        fresh = (newest15 is not None and newest1h is not None
                 and newest15 >= expected15 and newest1h >= expected1h)
        if fresh:
            if attempt:
                log(f"feed caught up after {attempt} retr{'y' if attempt == 1 else 'ies'}")
            break
        if attempt >= cfg.freshness_retries or not just_closed:
            log(f"[warn] feed possibly lagging — newest 15m bar {newest15} (expected {expected15}), "
                f"newest 1h bar {newest1h} (expected {expected1h})")
            break
        log(f"newest candle not published yet (15m: {newest15}, 1h: {newest1h}) — "
            f"waiting {cfg.freshness_pause:.0f}s and refetching")
        time.sleep(cfg.freshness_pause)
        raw15, raw1h = fetch_fn(cfg.symbols)
    return raw15, raw1h


def scan_once(cfg: RunConfig, state: dict, fetch_fn=fetch_data) -> dict:
    """One full pass: fetch data → resolve open setups → alert new setups → save state.

    Safe to call repeatedly: already-alerted setups are deduped through state["alerts_sent"].
    (Modifies `state` in place; the first real run only seeds and sends a hello message.)
    """
    now = pd.Timestamp(cfg.now_fn()).tz_convert("UTC")
    res = {"at": now, "symbols": 0, "detected": 0, "new": 0, "sent": 0, "failed": 0,
           "seeded": 0, "old": 0, "resolved": 0, "open": 0, "no_setup": 0}

    raw15, raw1h = fetch_fresh(cfg, now, fetch_fn)

    frames15: dict[str, pd.DataFrame] = {}
    frames1h: dict[str, pd.DataFrame] = {}
    for sym in cfg.symbols:
        df = completed_bars(clean_ohlcv(raw15, sym.yahoo), BAR_MINUTES, now)
        if df.empty:
            log(f"[warn] {sym.code}: no completed 15m bars from Yahoo — skipped this scan")
            continue
        frames15[sym.code] = df
        frames1h[sym.code] = clean_ohlcv(raw1h, sym.yahoo)
    res["symbols"] = len(frames15)
    if not frames15:
        raise RuntimeError("Yahoo Finance returned no usable 15m data for any selected symbol")

    # ── first run: say hello, then seed silently (no alerts for stale history) ──
    first_run = (not state.get("initialized")) and not cfg.dry_run
    if first_run:
        if cfg.hello:
            if not cfg.sender(build_test_message(now.to_pydatetime(), cfg.symbols)):
                raise RuntimeError("could not deliver the start-up message — check TELEGRAM_BOT_TOKEN "
                                   "and TELEGRAM_CHAT_ID (or run: python smc_bot.py --test)")
        state["initialized"] = True
        _persist(cfg, state)

    # ── 1) follow-ups for setups that were already sent ──
    still_open: list[dict] = []
    for rec in state.get("open_setups", []):
        code = rec.get("symbol", "")
        sym = SYMBOL_BY_CODE.get(code)
        created = pd.Timestamp(rec["created_bar_utc"])
        stale = (now - created) > pd.Timedelta(days=14)
        if sym is None or code not in frames15:
            if stale:
                log(f"dropping stale open setup {rec.get('id')} (no data)")
            else:
                still_open.append(rec)
            continue
        try:
            outcome = advance_outcome(rec, frames15[code])
        except Exception as ex:  # noqa: BLE001
            log(f"[warn] outcome check failed for {rec.get('id')}: {ex}")
            still_open.append(rec)
            continue
        if outcome is None:
            if stale:
                log(f"dropping stale open setup {rec.get('id')} (unresolved after 14 days)")
                continue
            still_open.append(rec)
            continue

        status, bar_utc = outcome
        event_utc = bar_utc + pd.Timedelta(minutes=BAR_MINUTES)      # the bar closed → event known
        delivered = True
        if cfg.notify_outcomes:
            msg = build_outcome_message(sym, int(rec["dir"]), float(rec["entry"]), float(rec["tp"]),
                                        float(rec["sl"]), status, event_utc, float(rec.get("rr", 3.0)))
            delivered = bool(cfg.sender(msg))
        if not delivered:
            log(f"[warn] follow-up for {code} ({status}) not delivered — will retry next scan")
            still_open.append(rec)
            continue
        res["resolved"] += 1
        if status == "TP":
            state["stats"]["tp"] = int(state["stats"].get("tp", 0)) + 1
        elif status == "SL":
            state["stats"]["sl"] = int(state["stats"].get("sl", 0)) + 1
        log(f"OUTCOME {code} {'BUY' if int(rec['dir']) == 1 else 'SELL'}: {status} "
            f"(entry {rec['entry']}, TP {rec['tp']}, SL {rec['sl']})")
        _persist(cfg, state)
    state["open_setups"] = still_open

    # ── 2) detect setups and alert genuinely new ones ──
    sent_keys = set(state.get("alerts_sent", []))
    max_age = pd.Timedelta(minutes=float(cfg.max_alert_age_min))

    def mark_seen(key: str) -> None:
        if key not in sent_keys:
            sent_keys.add(key)
            state["alerts_sent"].append(key)

    for sym in cfg.symbols:
        df = frames15.get(sym.code)
        if df is None:
            continue
        try:
            tl = htf_bias_timeline(frames1h[sym.code], now, cfg.settings)
            current = tl[-1][1] if tl else compute_htf_bias(frames1h[sym.code], now, cfg.settings)
            setups = detect_setups(df, sym.code, current, cfg.settings, bias_timeline=tl)
        except Exception as ex:  # noqa: BLE001
            log(f"[warn] {sym.code}: detection failed — {type(ex).__name__}: {ex}")
            continue
        state["symbols"][sym.code] = {
            "last_bar_utc": df.index[-1].isoformat(),
            "htf_state": current.get("state", "unknown"),
            "setups_in_window": len(setups),
        }
        res["detected"] += len(setups)
        for st in setups:
            key = setup_key(st)
            if key in sent_keys:
                continue
            res["new"] += 1
            alert_utc = setup_alert_time_utc(st)
            age = now - alert_utc
            if first_run:                       # seed history silently on the very first run
                mark_seen(key)
                res["seeded"] += 1
                continue
            if age > max_age:                   # too old to act on (already known / bot was off)
                mark_seen(key)
                res["old"] += 1
                continue
            msg = build_setup_message(st, sym)
            if not cfg.sender(msg):
                res["failed"] += 1              # not marked as sent → retried on the next scan
                continue
            mark_seen(key)
            state["open_setups"].append({
                "id": key, "symbol": sym.code, "dir": int(st.direction),
                "entry": float(st.entry), "tp": float(st.tp), "sl": float(st.sl),
                "rr": float(st.rr), "score": int(st.score),
                "created_bar_utc": pd.Timestamp(st.signal_bar_utc).isoformat(),
                "expiry_bars": int(cfg.settings.expiry_bars),
                "filled": False, "last_eval_bar_utc": None, "result": None,
            })
            state["stats"]["alerts"] = int(state["stats"].get("alerts", 0)) + 1
            res["sent"] += 1
            p = sym.decimals
            log(f"ALERT {sym.code} {'BUY' if st.direction == 1 else 'SELL'} · entry {st.entry:.{p}f} · "
                f"TP {st.tp:.{p}f} · SL {st.sl:.{p}f} · score {st.score}% · bar {st.signal_bar_utc}")
            _persist(cfg, state)

    # prune dedupe keys well outside the detection window (Yahoo's "30d" of 15m data can reach back ~6 weeks)
    keep_from = now - pd.Timedelta(days=45)
    kept = []
    for k in state["alerts_sent"]:
        try:
            if pd.Timestamp(k.split("|")[2]) >= keep_from:
                kept.append(k)
        except Exception:  # noqa: BLE001
            continue
    state["alerts_sent"] = kept
    state["last_scan_utc"] = now.isoformat()
    res["open"] = len(state["open_setups"])

    # ── 3) every quiet scan gets a "no setup formed" notice (proof the bot is alive) ──
    # Skipped on the silent seeding run and whenever a setup was found (new > 0 covers
    # sent, failed and too-old setups), so the notice is never sent falsely. Also sent at
    # most once per 15-minute slot, so duplicate/retried runs in the same slot (manual
    # dispatch + schedule, cron retries) never double-post the same "no setup" message.
    if cfg.notify_no_setup and not first_run and res["new"] == 0 and res["sent"] == 0:
        slot = now.floor("15min").isoformat()
        if state.get("last_no_setup_slot") == slot:
            log(f"no-setup notice already sent for the {slot} slot — duplicate scan, notice skipped")
        else:
            msg = build_no_setup_message(now.to_pydatetime(), cfg.symbols, checked=res["symbols"])
            sent = cfg.sender(msg)
            if sent:
                res["no_setup"] = 1
                state["last_no_setup_slot"] = slot
                state["stats"]["no_setup"] = int(state["stats"].get("no_setup", 0)) + 1
                # Make the notice temporary: ask the Cloudflare Worker to delete this
                # Telegram message after NO_SETUP_TTL_SEC (default 300 s = 5 minutes).
                if cfg.delete_scheduler is not None and isinstance(sent, int) and not isinstance(sent, bool):
                    when = now + pd.Timedelta(seconds=float(cfg.no_setup_ttl_sec))
                    try:
                        scheduled = bool(cfg.delete_scheduler(int(sent), when.to_pydatetime()))
                    except Exception as ex:  # noqa: BLE001
                        scheduled = False
                        log(f"[warn] could not schedule notice deletion: {type(ex).__name__}: {ex}")
                    if scheduled:
                        res["no_setup_delete_at"] = when.isoformat()
                        log(f"no-setup notice message_id={int(sent)} will be deleted at "
                            f"{when.strftime('%H:%M:%S')} UTC ({cfg.no_setup_ttl_sec:.0f}s)")
                    else:
                        log("[warn] no-setup notice deletion not scheduled — message will stay")
            else:
                log("[warn] no-setup notice not delivered — not retried (next scan will report again)")

    _persist(cfg, state)
    return res


def scan_summary(res: dict) -> str:
    extra = " · no-setup notice sent" if res.get("no_setup") else ""
    return (f"scan: {res['symbols']} symbols · {res['new']} new setup(s) · {res['sent']} sent · "
            f"{res['failed']} failed · {res['resolved']} outcome(s) · {res['open']} open · "
            f"{res['seeded']} seeded · {res['old']} too old{extra}")


# ───────────────────────────── Preview ──────────────────────────────────────
def run_preview(days: float, symbols: list[SymbolDef], settings: Settings, fetch_fn=fetch_data) -> int:
    """Print setups from the last N days using historical (per-bar) 4H bias. No Telegram, no state."""
    now = pd.Timestamp(datetime.now(timezone.utc))
    since = now - pd.Timedelta(days=days)
    print(f"\nSMC 15m preview — last {days:g} day(s) up to {now:%d/%m/%Y %H:%M} UTC "
          f"(Yahoo Finance data, historical 4H bias per bar)\n")
    raw15, raw1h = fetch_fn(symbols)
    rows: list[tuple] = []
    print(f"  {'Sym':7s} {'bars(30d)':>9s} {'Newest bar (UTC)':17s} {'4H bias':10s} {'Setups':>6s}")
    for sym in symbols:
        df15 = completed_bars(clean_ohlcv(raw15, sym.yahoo), BAR_MINUTES, now)
        df1h = clean_ohlcv(raw1h, sym.yahoo)
        if df15.empty:
            print(f"  {sym.code:7s} {'—':>9s} {'no data':17s} {'—':10s} {'—':>6s}")
            continue
        tl = htf_bias_timeline(df1h, now, settings)
        cur = tl[-1][1] if tl else compute_htf_bias(df1h, now, settings)
        setups = detect_setups(df15, sym.code, cur, settings, bias_timeline=tl)
        recent = [st for st in setups if since <= setup_alert_time_utc(st) <= now]
        rows.extend(recent)
        print(f"  {sym.code:7s} {len(df15):9d} {df15.index[-1]:%d/%m %H:%M}        "
              f"{cur.get('state', 'unknown'):10s} {len(recent):6d}")
    rows.sort(key=lambda st: st.signal_bar_utc)
    if not rows:
        print("\nNo setups matched the rules in this period.")
        return 0
    print(f"\n{len(rows)} setup(s), newest last — times are candle-close times in Lagos (UTC+1):\n")
    print(f"  {'Lagos time':11s} {'Date':9s} {'Symbol':7s} {'Side':4s} {'Entry':>11s} {'Take Profit':>11s} "
          f"{'Stop Loss':>11s} {'R:R':>7s} {'Score':>5s}")
    for st in rows:
        sym = SYMBOL_BY_CODE[st.symbol]
        p = sym.decimals
        t, d = lagos_time(setup_alert_time_utc(st))
        print(f"  {t:11s} {d:9s} {sym.code:7s} {'BUY' if st.direction == 1 else 'SELL':4s} "
              f"{st.entry:>11.{p}f} {st.tp:>11.{p}f} {st.sl:>11.{p}f} {st.rr:>7.2f} {st.score:>4d}%"
              + ("  ★POC" if st.poc_ok else ""))
    print("\nNote: Yahoo Finance data is indicative; futures use the continuous front-month contract on Yahoo.")
    return 0


# ───────────────────────────── Loop ─────────────────────────────────────────
def seconds_until_next_scan(now_utc: datetime, delay_seconds: float) -> float:
    """Seconds until the next 15m candle close + delay (always > 0)."""
    t = pd.Timestamp(now_utc).tz_convert("UTC")
    nxt = t.floor("15min") + pd.Timedelta(minutes=BAR_MINUTES) + pd.Timedelta(seconds=float(delay_seconds))
    return max(1.0, float((nxt - t).total_seconds()))


def run_loop(cfg: RunConfig, state: dict, fetch_fn=fetch_data) -> None:
    """Scan right after every 15m candle close, forever (Ctrl+C to stop)."""
    log(f"loop mode: {len(cfg.symbols)} symbols · scan {cfg.delay_seconds:g}s after each 15m close")
    if not state.get("initialized"):
        log("first run: seeding existing setups silently, then waiting for the next candle close")
        try:
            log(scan_summary(scan_once(cfg, state, fetch_fn)))
        except Exception as ex:  # noqa: BLE001
            log(f"[error] initial scan failed: {type(ex).__name__}: {ex} — will retry at the next close")
    while True:
        now = datetime.now(timezone.utc)
        wait = seconds_until_next_scan(now, cfg.delay_seconds)
        nxt = now + timedelta(seconds=wait)
        t_txt, d_txt = lagos_time(nxt)
        log(f"next scan at {t_txt} Lagos ({d_txt}) / {pd.Timestamp(nxt).strftime('%H:%M:%S')} UTC "
            f"— sleeping {wait:.0f}s")
        time.sleep(wait)
        try:
            log(scan_summary(scan_once(cfg, state, fetch_fn)))
        except Exception as ex:  # noqa: BLE001
            log(f"[error] scan failed: {type(ex).__name__}: {ex}")
            traceback.print_exc()


def _ensure_output_streams() -> None:
    """pythonw.exe (background, no console window) sets stdout/stderr to None → log to bot.log."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    log_path = SCRIPT_DIR / "bot.log"
    try:
        if log_path.exists() and log_path.stat().st_size > 2_000_000:   # keep the log small
            os.replace(log_path, log_path.with_suffix(".log.1"))
    except OSError:
        pass
    try:
        stream = open(log_path, "a", encoding="utf-8", buffering=1)
    except OSError:
        stream = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def show_status(state_path: str, delay_seconds: float = 30.0) -> int:
    """Print whether a runner is active (lock held) and a summary of state.json. Exit 0 = active."""
    probe = InstanceLock(state_path)
    active = not probe.acquire()          # if we got the lock, nobody else is running
    owner = probe.owner() if active else ""
    if not active:
        probe.release()
    now = datetime.now(timezone.utc)
    t_txt, d_txt = lagos_time(now)
    print(f"Now:       {t_txt} Lagos ({d_txt}) / {pd.Timestamp(now).strftime('%d/%m %H:%M:%S')} UTC")
    if active:
        print(f"Runner:    RUNNING — {owner or 'another instance holds the lock'}")
        nxt = pd.Timestamp(now) + pd.Timedelta(seconds=seconds_until_next_scan(now, delay_seconds))
        nt, nd = lagos_time(nxt)
        print(f"Next scan: {nt} Lagos ({nd}) / {pd.Timestamp(nxt).strftime('%H:%M:%S')} UTC "
              f"(loop mode, {delay_seconds:g}s after the close)")
    else:
        print("Runner:    NOT running — no bot process holds the lock")
    st = load_state(state_path)
    if not st.get("initialized"):
        print("History:   no scan completed yet (the first scan seeds history silently)")
        return 0 if active else 1
    last = st.get("last_scan_utc")
    if last:
        lt, ld = lagos_time(pd.Timestamp(last))
        print(f"Last scan: {lt} Lagos ({ld}) / {pd.Timestamp(last).strftime('%d/%m %H:%M:%S')} UTC")
    stats = st.get("stats", {})
    opens = st.get("open_setups", [])
    print(f"History:   alerts {stats.get('alerts', 0)} · TP {stats.get('tp', 0)} · SL {stats.get('sl', 0)} · "
          f"no-setup notices {stats.get('no_setup', 0)} · "
          f"open setups {len(opens)} · remembered setups {len(st.get('alerts_sent', []))}")
    for rec in opens[:5]:
        print(f"  open: {rec.get('symbol')} {'BUY' if rec.get('dir') == 1 else 'SELL'} "
              f"entry {rec.get('entry')} TP {rec.get('tp')} SL {rec.get('sl')} filled={bool(rec.get('filled'))}")
    print(f"State:     {state_path}")
    return 0 if active else 1


# ───────────────────────────── CLI ──────────────────────────────────────────
def get_credentials(required: bool) -> tuple[str, str]:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if required and (not token or not chat):
        raise SystemExit(
            "\nMissing Telegram credentials (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID).\n"
            "  1) Create a bot with @BotFather in Telegram and copy the token.\n"
            "  2) Send your bot a message (e.g. /start), then read your chat id (see README).\n"
            "  3) Put both values in telegram-bot/.env (copy .env.example) or set them as env vars.\n"
            "  Tip: add --dry-run to print alerts to the console without Telegram.\n")
    return token, chat


EPILOG = """\
examples:
  python smc_bot.py --test                 verify your bot token + chat id
  python smc_bot.py --preview 7            see which setups the rules found in the last 7 days
  python smc_bot.py --once --dry-run       one scan, alerts printed to the console (no Telegram, no state)
  python smc_bot.py --once                 one scan + send alerts (cron / GitHub Actions)
  python smc_bot.py --loop                 stay running; scans after every 15m candle close
  python smc_bot.py --loop --symbols EURUSD,GC   only selected symbols
  python smc_bot.py --status               is the bot running right now? + recent history
"""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="smc_bot.py",
        description="Free 15m SMC strategy alerts → Telegram (Yahoo Finance data + Telegram Bot API).",
        epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--test", action="store_true", help="send a Telegram test message and exit")
    g.add_argument("--once", action="store_true", help="scan once, send new alerts, save state, exit")
    g.add_argument("--loop", action="store_true", help="run forever, scanning after every 15m close")
    g.add_argument("--preview", type=float, metavar="DAYS", help="print setups from the last N days (1-30); no sending")
    g.add_argument("--status", action="store_true", help="show whether a runner is active and summarize state.json")
    p.add_argument("--dry-run", action="store_true", help="print alerts to the console instead of sending; state is not saved")
    p.add_argument("--symbols", default="", help="comma-separated subset, e.g. EURUSD,GC (default: all 15 symbols)")
    p.add_argument("--state", default=str(SCRIPT_DIR / "state.json"), help="state file (default: state.json beside the script)")
    p.add_argument("--delay", type=float, default=30.0, help="loop mode: seconds to wait after a 15m close before scanning (default 30)")
    p.add_argument("--max-age", type=float, default=None, help="ignore setups older than N minutes (default: MAX_ALERT_AGE_MIN or 60)")
    p.add_argument("--no-hello", action="store_true", help="don't send the start-up message on the first run")
    p.add_argument("--no-outcomes", action="store_true", help="don't send TP/SL/expired/missed follow-up messages")
    p.add_argument("--no-idle-alert", action="store_true",
                   help="don't send the \"no setup formed\" message after scans with no new setup")
    p.add_argument("--no-wait-fresh", action="store_true", help="don't retry when the newest candle is not yet published by Yahoo")
    return p


def main(argv: list[str] | None = None) -> int:
    _ensure_output_streams()
    for stream in (sys.stdout, sys.stderr):          # Windows consoles default to cp1252
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass

    args = build_parser().parse_args(argv)
    load_dotenv()
    symbols = selected_symbols(args.symbols)
    settings = Settings.from_env()

    if args.status:
        return show_status(args.state, args.delay)

    if args.preview is not None:
        if not (1 <= args.preview <= 30):
            raise SystemExit("--preview DAYS must be between 1 and 30 (Yahoo Finance 15m history limit).")
        try:
            return run_preview(args.preview, symbols, settings)
        except Exception as ex:  # noqa: BLE001
            log(f"[error] {ex}")
            return 1

    token, chat_id = get_credentials(required=not args.dry_run)

    if args.test:
        msg = build_test_message(symbols=symbols)
        if args.dry_run:
            print(msg)
            return 0
        try:
            tg_send(token, chat_id, msg)
        except Exception as ex:  # noqa: BLE001
            log(f"[error] {ex}")
            return 1
        log("test message sent — check your Telegram chat")
        return 0

    max_age = args.max_age if args.max_age is not None else env_num("MAX_ALERT_AGE_MIN", 60.0, float)
    delete_url = os.environ.get("NOTICE_DELETE_URL", "").strip()
    delete_key = os.environ.get("NOTICE_DELETE_KEY", "").strip()
    delete_scheduler = (make_delete_scheduler(delete_url, delete_key)
                        if delete_url and delete_key and not args.dry_run else None)
    if env_flag("NOTIFY_NO_SETUP", "1") and not args.no_idle_alert and not args.dry_run and delete_scheduler is None:
        log("[warn] NOTICE_DELETE_URL / NOTICE_DELETE_KEY not set — NO SETUP FORMED notices will not auto-delete")
    cfg = RunConfig(
        symbols=symbols,
        settings=settings,
        sender=make_sender(token, chat_id, args.dry_run),
        state_path="" if args.dry_run else args.state,
        dry_run=args.dry_run,
        max_alert_age_min=float(max_age),
        notify_outcomes=env_flag("NOTIFY_OUTCOMES", "1") and not args.no_outcomes,
        notify_no_setup=env_flag("NOTIFY_NO_SETUP", "1") and not args.no_idle_alert,
        delete_scheduler=delete_scheduler,
        no_setup_ttl_sec=env_num("NO_SETUP_TTL_SEC", 300.0, float),
        hello=(not args.no_hello) and env_flag("HELLO_ON_FIRST_RUN", "1"),
        freshness_retries=0 if args.no_wait_fresh else env_num("FRESH_RETRIES", 2, int),
        freshness_pause=env_num("FRESH_PAUSE_SEC", 20.0, float),
        delay_seconds=float(args.delay),
    )
    lock = None
    if not args.dry_run:                # one runner per state file → no duplicate alerts
        lock = acquire_instance_lock(args.state)
        if lock is None:
            log(f"another SMC bot instance is already running for {args.state} — exiting "
                f"(check with: python smc_bot.py --status)")
            return 0
    try:
        state = load_state(args.state)      # read-only when --dry-run
        if args.once:
            if args.dry_run:
                log("dry run — alerts are printed below, nothing is sent, state is not saved")
            try:
                res = scan_once(cfg, state)
            except Exception as ex:  # noqa: BLE001
                log(f"[error] scan failed: {type(ex).__name__}: {ex}")
                traceback.print_exc()
                return 1
            log(scan_summary(res))
            return 0

        try:
            run_loop(cfg, state)
        except KeyboardInterrupt:
            log("stopped (Ctrl+C)")
        return 0
    finally:
        if lock is not None:
            lock.release()


if __name__ == "__main__":
    sys.exit(main())
