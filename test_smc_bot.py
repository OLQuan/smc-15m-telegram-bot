"""test_smc_bot.py — offline tests for the runner (no network, no Telegram, no state files).

Run:  python test_smc_bot.py
"""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
from datetime import datetime, timezone

import pandas as pd

for _s in (sys.stdout, sys.stderr):          # Windows consoles default to cp1252
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

import smc_bot
from smc_bot import (
    RunConfig, advance_outcome, fetch_fresh, market_open_approx, new_state,
    scan_once, seconds_until_next_scan, selected_symbols,
)
from smc_core import SYMBOL_BY_CODE, SYMBOLS, Settings
from test_smc_core import LONG_ROWS, make_df

UTC = timezone.utc
FIELDS = ("Open", "High", "Low", "Close", "Volume")
START = "2026-12-28 02:00"          # 15m bars: bar k starts at 02:00 + 15m * k

# LONG_ROWS = bars 0..12: setup #1 at bar 9 (04:15, closes 04:30 UTC).
# Bars 13..20 add setup #2 at bar 16 (06:00, closes 06:15 UTC):
#   bars 13..15 pull back, bar 15 (05:45) sweeps the 97.50 low (low 97.4),
#   bar 16 (06:00) closes at 103.4 above the 103.0 swing high → BOS up.
#   leg 97.4–103.6 → entry = 103.6 - 0.75 * 6.2 = 98.95, SL 97.40, TP 103.60
EXT_ROWS = LONG_ROWS + [
    (102.5, 101.5, 102.0),   # 13  05:15
    (102.0, 101.0, 101.6),   # 14  05:30
    (101.0, 97.4, 98.2),     # 15  05:45  sweep of the 97.50 low
    (103.6, 99.0, 103.4),    # 16  06:00  BOS up → setup #2 (alert 06:15 UTC = 07:15 AM Lagos)
    (99.5, 98.0, 99.0),      # 17  06:15  fills the 98.95 limit
    (104.0, 98.5, 103.0),    # 18  06:30  TP 103.60 hit
    (103.5, 102.0, 103.0),   # 19  06:45
    (103.2, 102.2, 102.8),   # 20  07:00
]
SIG2_ROWS = EXT_ROWS[:17]        # bars 0..16: setup #2 exists, no bar after its signal bar yet
SIG2_BAR = pd.Timestamp("2026-12-28 06:00", tz="UTC")
SIG2_KEY = f"EURUSD|1|{SIG2_BAR.isoformat()}"


def t(h: int, m: int, s: int = 30, day: int = 28) -> datetime:
    return datetime(2026, 12, day, h, m, s, tzinfo=UTC)


def raw_from(rows_by_ticker: dict[str, list[tuple]], start: str = START) -> pd.DataFrame:
    """Build a yfinance-style MultiIndex (ticker, field) frame from (H, L, C) rows."""
    parts = {}
    for ticker, rows in rows_by_ticker.items():
        df = make_df(rows, start=start)
        for f in FIELDS:
            parts[(ticker, f)] = df[f].astype(float)
    return pd.DataFrame(parts)


def flat_rows(n: int, h=101.0, l=99.0, c=100.0):
    return [(h, l, c)] * n


def make_1h(ticker_close: float = 97.0) -> pd.DataFrame:
    """1h bars 01 Nov → 28 Dec 08:00 UTC. Range 95–105, close 97 → always DISCOUNT."""
    idx = pd.date_range("2026-11-01 00:00", "2026-12-28 08:00", freq="1h", tz="UTC")
    return pd.DataFrame({"Open": ticker_close, "High": 105.0, "Low": 95.0,
                         "Close": ticker_close, "Volume": 0.0}, index=idx)


class FakeFeed:
    """Mimics smc_core.fetch_data(symbols) → (raw15, raw1h) for EURUSD=X and GC=F."""

    def __init__(self, eurusd_rows, gc_rows=None):
        self.eurusd_rows = eurusd_rows
        self.gc_rows = gc_rows if gc_rows is not None else flat_rows(len(eurusd_rows))
        self.calls = 0
        self.raw1h_override = None
        self.raw15_override = None

    def __call__(self, symbols):
        self.calls += 1
        tickers15 = {s.yahoo for s in symbols}
        frames15 = {}
        if "EURUSD=X" in tickers15:
            frames15["EURUSD=X"] = self.eurusd_rows
        if "GC=F" in tickers15:
            frames15["GC=F"] = self.gc_rows
        raw15 = raw_from(frames15, START)
        h1 = make_1h(97.0)
        frames1h = {s.yahoo: h1 for s in symbols}
        raw1h = pd.concat(frames1h, axis=1)
        if self.raw15_override is not None:
            raw15 = self.raw15_override
        if self.raw1h_override is not None:
            raw1h = self.raw1h_override
        return raw15, raw1h


class FakeSender:
    def __init__(self):
        self.messages: list[str] = []
        self.fail = lambda text: False

    def __call__(self, text: str) -> bool:
        if self.fail(text):
            return False
        self.messages.append(text)
        return True

    def count(self, needle: str) -> int:
        return sum(1 for m in self.messages if needle in m)


def make_cfg(sender, clock, **kw):
    kw.setdefault("freshness_retries", 2)
    kw.setdefault("freshness_pause", 0.0)
    return RunConfig(
        symbols=[SYMBOL_BY_CODE["EURUSD"], SYMBOL_BY_CODE["GC"]],
        settings=Settings(piv_left=2, piv_right=1, sweep_lookback=10),
        sender=sender, state_path="", now_fn=lambda: clock["now"], **kw)


def run() -> int:
    ok = True

    def check(cond, msg):
        nonlocal ok
        print(("  PASS  " if cond else "  FAIL  ") + msg)
        if not cond:
            ok = False

    # ── 1) first run: hello + silent seeding ─────────────────────────────────
    print("[1] first scan: hello message, existing setup seeded silently")
    clock = {"now": t(4, 30)}
    feed = FakeFeed(LONG_ROWS)
    sender = FakeSender()
    cfg = make_cfg(sender, clock)
    state = new_state()
    res = scan_once(cfg, state, feed)
    check(len(sender.messages) == 1 and "SMC 15m bot connected" in sender.messages[0], "one hello message sent")
    check(res["seeded"] == 1 and res["sent"] == 0 and res["new"] == 1,
          f"1 setup seeded, 0 sent (got seeded={res['seeded']} sent={res['sent']} new={res['new']})")
    check(state["initialized"] is True and len(state["alerts_sent"]) == 1, "state initialised, setup key remembered")
    check(state["open_setups"] == [] and res["open"] == 0, "no open setups tracked for seeded history")
    check(res["no_setup"] == 0 and sender.count("NO SETUP FORMED") == 0 and state["stats"]["no_setup"] == 0,
          "silent seeding scan sends no 'no setup formed' notice (it found history setups)")

    # ── 2) same data again: nothing new, no second hello, one NO SETUP notice ─
    print("[2] repeat scan: no duplicates, no new hello, one NO SETUP FORMED notice")
    clock["now"] = t(4, 31)
    res2 = scan_once(cfg, state, feed)
    check(res2["new"] == 0 and res2["sent"] == 0 and res2["seeded"] == 0, "nothing new on second scan")
    check(len(sender.messages) == 2 and sender.count("SMC 15m bot connected") == 1,
          f"hello not resent; exactly one new message (total {len(sender.messages)})")
    idle = sender.messages[-1]
    print("----- no-setup preview -----")
    print(idle)
    print("----------------------------")
    for needle in ["NO SETUP FORMED", "Time: <b>05:31 AM</b> (Lagos, UTC+1)", "Date: <b>28/12/26</b>",
                   "Scanned <b>2</b> symbols"]:
        check(needle in idle, f"no-setup notice contains {needle!r}")
    check(res2["no_setup"] == 1 and state["stats"]["no_setup"] == 1, "notice counted in scan result and stats")

    # ── 3) new candle closes with a new setup → alert sent once ──────────────
    print("[3] next close: new BOS setup → BUY alert (no no-setup notice)")
    clock["now"] = t(6, 15)
    feed.eurusd_rows = EXT_ROWS
    res3 = scan_once(cfg, state, feed)
    check(res3["new"] == 1 and res3["sent"] == 1 and res3["failed"] == 0,
          f"1 new setup sent (got new={res3['new']} sent={res3['sent']} failed={res3['failed']})")
    check(len(sender.messages) == 3, f"exactly one new Telegram message (total {len(sender.messages)})")
    check(res3["no_setup"] == 0 and sender.count("NO SETUP FORMED") == 1,
          "no 'no setup formed' notice on a scan that alerted a setup")
    msg = sender.messages[-1]
    print("----- alert preview -----")
    print(msg)
    print("-------------------------")
    for needle in ["BUY SETUP", "EURUSD", "Time: <b>07:15 AM</b> (Lagos, UTC+1)", "Date: <b>28/12/26</b>",
                   "Entry: <b>98.95000</b>", "Take Profit: <b>103.60000</b>", "Stop Loss: <b>97.40000</b>",
                   "R:R 1:3.00", "Score 75%", "4H: Discount ✓"]:
        check(needle in msg, f"alert contains {needle!r}")
    check(res3["open"] == 1 and len(state["open_setups"]) == 1, "setup added to open_setups")
    rec = state["open_setups"][0]
    check(rec["dir"] == 1 and abs(rec["entry"] - 98.95) < 1e-9 and abs(rec["tp"] - 103.6) < 1e-9
          and abs(rec["sl"] - 97.4) < 1e-9, "tracked entry/TP/SL match")
    check(rec["created_bar_utc"] == SIG2_BAR.isoformat(),
          f"tracked signal bar = 06:00 UTC (got {rec['created_bar_utc']})")
    check(state["stats"]["alerts"] == 1, "stats.alerts = 1")
    check(EXT_ROWS[16] == (103.6, 99.0, 103.4) and EXT_ROWS[18] == (104.0, 98.5, 103.0), "fixture bars in expected slots")

    # ── 4) dedupe: re-scan same close (e.g. GitHub cron retry) ───────────────
    print("[4] repeat scan of same close: no duplicate alert, one NO SETUP notice")
    clock["now"] = t(6, 16)
    res4 = scan_once(cfg, state, feed)
    check(res4["sent"] == 0 and res4["new"] == 0 and sender.count("BUY SETUP") == 1,
          "no duplicate alert")
    check(res4["no_setup"] == 1 and len(sender.messages) == 4 and "NO SETUP FORMED" in sender.messages[-1],
          "quiet re-scan sends the no-setup notice")
    check(state["open_setups"][0]["created_bar_utc"] == SIG2_BAR.isoformat(), "tracked setup untouched by quiet scan")

    # ── 5) next candle fills the limit → still open, then TP → follow-up ─────
    print("[5] outcome tracking: fill on bar 17 (06:15), TP on bar 18 (06:30)")
    clock["now"] = t(6, 30)
    res5 = scan_once(cfg, state, feed)
    check(res5["resolved"] == 0 and res5["open"] == 1 and state["open_setups"][0]["filled"] is True,
          "bar 06:15 fills the 98.95 limit; setup still open")
    check(sender.count("NO SETUP FORMED") == 3 and len(sender.messages) == 5
          and "NO SETUP FORMED" in sender.messages[-1],
          "no follow-up before TP/SL; quiet scan still gets its no-setup notice")
    clock["now"] = t(6, 45)
    res6 = scan_once(cfg, state, feed)
    check(res6["resolved"] == 1 and res6["open"] == 0 and res6["sent"] == 0,
          f"TP resolved, 0 new alerts (got resolved={res6['resolved']} open={res6['open']} sent={res6['sent']})")
    tp_msgs = [m for m in sender.messages if "TAKE PROFIT HIT" in m]
    check(len(tp_msgs) == 1 and len(sender.messages) == 7 and "NO SETUP FORMED" in sender.messages[-1],
          "TP follow-up delivered, followed by the no-new-setup notice")
    om = tp_msgs[0]
    print("----- outcome preview -----")
    print(om)
    print("---------------------------")
    for needle in ["TAKE PROFIT HIT", "EURUSD", "Time: <b>07:45 AM</b>", "Date: <b>28/12/26</b>", "+3.00R"]:
        check(needle in om, f"outcome contains {needle!r}")
    check(state["open_setups"] == [] and state["stats"]["tp"] == 1, "open list empty, stats.tp = 1")
    check(res6["no_setup"] == 1, "TP scan with no new setup reports no-setup notice")

    print("[6] repeat scan after TP: same 15m slot → no duplicate notice; next slot → fresh notice")
    clock["now"] = t(6, 46)                                      # same 06:45 slot as the TP scan
    res7 = scan_once(cfg, state, feed)
    check(res7["resolved"] == 0 and res7["sent"] == 0 and res7["no_setup"] == 0,
          "no re-send after resolution; duplicate scan in the same slot stays quiet")
    check(len(sender.messages) == 7, "no extra message for a duplicate scan in the same 15m slot")
    clock["now"] = t(7, 2)                                       # new 07:00 slot
    res7b = scan_once(cfg, state, feed)
    check(res7b["resolved"] == 0 and res7b["sent"] == 0, "nothing re-sent after resolution")
    check(res7b["no_setup"] == 1 and sender.count("TAKE PROFIT HIT") == 1
          and sender.count("NO SETUP FORMED") == 5 and len(sender.messages) == 8,
          "only the no-setup notice was added for the new slot")

    # ── 7) failed Telegram send → not marked as sent → retried next scan ─────
    print("[7] Telegram failure on alert → retried next scan, no false 'no setup' notice")
    clock = {"now": t(4, 30)}
    feed = FakeFeed(LONG_ROWS)
    sender = FakeSender()
    cfg = make_cfg(sender, clock)
    state = new_state()
    scan_once(cfg, state, feed)                                  # hello + seed
    clock["now"] = t(6, 15)
    feed.eurusd_rows = EXT_ROWS
    sender.fail = lambda text: "BUY SETUP" in text
    resf = scan_once(cfg, state, feed)
    check(resf["failed"] == 1 and resf["sent"] == 0 and resf["open"] == 0, "alert send failed → nothing tracked")
    check(SIG2_KEY not in state["alerts_sent"], "failed alert not marked as sent")
    check(resf["no_setup"] == 0 and len(sender.messages) == 1 and sender.count("NO SETUP FORMED") == 0,
          "a setup did form (send failed) → no 'no setup formed' notice")
    sender.fail = lambda text: False
    resr = scan_once(cfg, state, feed)
    check(resr["sent"] == 1 and resr["failed"] == 0 and len(state["open_setups"]) == 1, "retry sends it exactly once")
    check(resr["no_setup"] == 0 and len(sender.messages) == 2, "retry scan sends only the alert")
    resc = scan_once(cfg, state, feed)
    check(resc["sent"] == 0 and resc["no_setup"] == 1 and len(sender.messages) == 3,
          "no duplicate on the scan after the successful retry; quiet scan gets the notice")

    # ── 8) failed follow-up delivery → kept open and retried ────────────────
    print("[8] Telegram failure on TP follow-up → retried next scan")
    clock["now"] = t(6, 45)
    sender.fail = lambda text: "TAKE PROFIT" in text
    reso = scan_once(cfg, state, feed)
    check(reso["resolved"] == 0 and reso["open"] == 1 and state["stats"]["tp"] == 0,
          "undelivered TP keeps setup open, stats unchanged")
    check(sender.count("TAKE PROFIT HIT") == 0 and reso["no_setup"] == 1,
          "TP follow-up failed; quiet scan still sends its no-setup notice")
    sender.fail = lambda text: False
    clock["now"] = t(6, 46)
    resh = scan_once(cfg, state, feed)
    check(resh["resolved"] == 1 and resh["open"] == 0 and state["stats"]["tp"] == 1, "TP follow-up delivered on retry")
    check(resh["sent"] == 0 and sender.count("TAKE PROFIT HIT") == 1, "no duplicate setup alert from the outcome retry")

    # ── 9) max age: a setup older than the window is skipped and remembered ──
    print("[9] setups older than max-age are skipped")
    clock = {"now": t(4, 30)}
    feed = FakeFeed(LONG_ROWS)
    sender = FakeSender()
    cfg = make_cfg(sender, clock, max_alert_age_min=30)
    state = new_state()
    scan_once(cfg, state, feed)                                  # seed at 04:30
    clock["now"] = t(6, 15)
    feed.eurusd_rows = EXT_ROWS
    res_old = scan_once(cfg, state, feed)                        # alert time 06:15 UTC, scanned 30s later → sent
    check(res_old["sent"] == 1, "setup scanned 30s after its close is sent")
    clock["now"] = t(8, 30)                                      # pretend the bot was off until 08:30 UTC
    feed.eurusd_rows = EXT_ROWS + [
        (103.0, 97.2, 98.0),     # 21  07:15  sweep of the 97.40 low
        (104.6, 98.4, 104.3),    # 22  07:30  BOS up → setup #3 (closes 07:45 UTC; 45m old at 08:30)
    ] + flat_rows(5, 103.0, 99.0, 101.0)                         # 23..27  07:45..08:45 (no new signals)
    res_late = scan_once(cfg, state, feed)
    check(res_late["new"] == 1 and res_late["old"] == 1 and res_late["sent"] == 0 and res_late["failed"] == 0,
          f"late setup skipped (new={res_late['new']} old={res_late['old']} sent={res_late['sent']})")
    check(res_late["resolved"] == 1 and res_late["open"] == 0, "earlier sent setup still gets its TP follow-up")
    check(res_late["no_setup"] == 0, "scan that skipped a too-old setup does not claim 'no setup formed'")
    n_seen = len(state["alerts_sent"])
    res_late2 = scan_once(cfg, state, feed)
    check(res_late2["new"] == 0 and res_late2["old"] == 0 and len(state["alerts_sent"]) == n_seen,
          "skipped setup is remembered (not re-evaluated as new)")
    check(res_late2["no_setup"] == 1, "next genuinely quiet scan sends the no-setup notice")

    # ── 10) advance_outcome unit cases ───────────────────────────────────────
    print("[10] advance_outcome: SL same bar, Missed, Expired, Short TP")
    base = {"id": "x", "symbol": "EURUSD", "dir": 1, "entry": 98.95, "tp": 103.6, "sl": 97.4, "rr": 3.0,
            "created_bar_utc": SIG2_BAR.isoformat(),
            "expiry_bars": 60, "filled": False, "last_eval_bar_utc": None, "result": None}

    def rec_with(extra_rows, **over):
        r = dict(base)
        r.update(over)
        df = make_df(SIG2_ROWS + extra_rows, start=START)
        return r, df

    # SL hit on the same bar that fills the limit (conservative)
    r, df = rec_with([(99.5, 97.3, 98.0)])
    out = advance_outcome(r, df)
    check(out is not None and out[0] == "SL" and out[1] == df.index[17], f"same-bar fill+SL → SL at bar 17 (got {out})")

    # Missed: TP reached before the limit filled
    r, df = rec_with([(104.0, 99.5, 103.5)])
    out = advance_outcome(r, df)
    check(out is not None and out[0] == "Missed" and out[1] == df.index[17], f"TP before fill → Missed (got {out})")

    # Expired: no fill within expiry_bars
    r, df = rec_with([(100.0, 99.5, 99.8), (100.2, 99.6, 100.0), (100.3, 99.7, 100.1)], expiry_bars=3)
    out = advance_outcome(r, df)
    check(out is not None and out[0] == "Expired" and out[1] == df.index[19], f"3 bars unfilled → Expired at bar 19 (got {out})")

    # Pending → filled without result yet (scan sees bars through 06:30 only), then SL on a later bar
    r, df = rec_with([(100.5, 99.2, 100.0), (100.5, 98.5, 100.0), (100.2, 97.0, 97.5)])
    out1 = advance_outcome(r, df.iloc[:19])                      # bars 0..18
    check(out1 is None and r["filled"] is True and r["last_eval_bar_utc"] == df.index[18].isoformat(),
          "fill on bar 18: still pending, cursor saved")
    out2 = advance_outcome(r, df)                                # next scan includes bar 19
    check(out2 is not None and out2[0] == "SL" and out2[1] == df.index[19], f"SL on bar 19 after fill → SL (got {out2})")
    out3 = advance_outcome(r, df)
    check(out3 is not None and out3[0] == "SL", "resolved result is stable across calls (retry-safe)")

    # Short: fill on bar 17, TP on bar 18
    r, df = rec_with([(101.5, 100.0, 100.5), (102.0, 97.0, 97.5)], dir=-1, entry=101.3, sl=102.6, tp=97.4)
    check(advance_outcome(r, df.iloc[:18]) is None and r["filled"] is True, "short fills on bar 17")
    out = advance_outcome(r, df)
    check(out is not None and out[0] == "TP" and out[1] == df.index[18], f"short TP on bar 18 (got {out})")

    # Missing creation bar → Expired instead of crashing
    r, df = rec_with([(100.0, 99.0, 99.5)], created_bar_utc=pd.Timestamp("2026-12-28 06:01", tz="UTC").isoformat())
    out = advance_outcome(r, df)
    check(out is not None and out[0] == "Expired", "missing creation bar → Expired")

    # ── 11) scheduling / market hours / helpers ──────────────────────────────
    print("[11] scheduling, market hours, symbol selection")
    check(seconds_until_next_scan(t(5, 30, 10), 30) == 920.0, "05:30:10 + delay 30 → next scan 05:45:30 (920s)")
    check(seconds_until_next_scan(t(5, 44, 50), 30) == 40.0, "05:44:50 → 40s")
    check(seconds_until_next_scan(t(5, 45, 0), 30) == 930.0, "exactly 05:45:00.000 → next close 06:00 (+30s) = 930s")
    check(seconds_until_next_scan(t(5, 44, 59), 30) == 31.0, "05:44:59 → 05:45:30 (31s)")
    check(seconds_until_next_scan(t(5, 45, 40), 30) == 890.0, "after a scan finishes at 05:45:40 → next at 06:00:30 (890s)")
    check(market_open_approx(t(21, 10, 0, day=25)) is True, "Friday 21:10 UTC open")
    check(market_open_approx(t(22, 5, 0, day=25)) is False, "Friday 22:05 UTC closed")
    check(market_open_approx(t(12, 0, 0, day=26)) is False, "Saturday closed")
    check(market_open_approx(t(21, 30, 0, day=27)) is False, "Sunday 21:30 UTC closed")
    check(market_open_approx(t(22, 10, 0, day=27)) is True, "Sunday 22:10 UTC open")
    check(market_open_approx(t(5, 0, 0, day=28)) is True, "Monday open")
    check([s.code for s in selected_symbols("eurusd, gc")] == ["EURUSD", "GC"], "selected_symbols parses subset")
    check([s.code for s in selected_symbols("")] == [s.code for s in SYMBOLS] and len(SYMBOLS) == 15, "all 15 symbols")
    try:
        selected_symbols("EURUSD,XXX")
        check(False, "unknown symbol raises SystemExit")
    except SystemExit:
        check(True, "unknown symbol raises SystemExit")
    check(SYMBOL_BY_CODE["GBPUSD"].yahoo == "GBPUSD=X", "'GPBUSD' handled as GBPUSD")

    # ── 12) freshness retry when Yahoo lags behind the close ─────────────────
    print("[12] fetch_fresh: retries when newest 15m bar is missing, gives up outside window")
    clock = {"now": t(6, 15)}
    sender = FakeSender()
    cfg = make_cfg(sender, clock, freshness_retries=2, freshness_pause=0.0)
    stale_feed = FakeFeed(EXT_ROWS[:16])        # bars only up to 05:45 (missing the 06:00 bar)
    fresh_feed = FakeFeed(EXT_ROWS)
    calls = {"n": 0}

    def flaky(symbols):
        calls["n"] += 1
        return (stale_feed if calls["n"] == 1 else fresh_feed)(symbols)

    raw15, raw1h = fetch_fresh(cfg, pd.Timestamp(t(6, 15)), flaky)
    check(calls["n"] == 2, f"refetched once (calls={calls['n']})")
    newest = smc_bot.newest_completed_bar(raw15, cfg.symbols, 15, pd.Timestamp(t(6, 15, 35)))
    check(newest == pd.Timestamp("2026-12-28 06:00", tz="UTC"), f"fresh bar present after retry (newest {newest})")

    calls["n"] = 0                                  # never-fresh feed → bounded retries, still returns data
    raw15, raw1h = fetch_fresh(cfg, pd.Timestamp(t(6, 15)), lambda syms: (calls.__setitem__("n", calls["n"] + 1) or stale_feed(syms)))
    check(calls["n"] == 3, f"stops after 1 + 2 retries (calls={calls['n']})")

    calls["n"] = 0                                  # Saturday → no retries
    sat = pd.Timestamp(t(12, 0, 0, day=26))
    fetch_fresh(cfg, sat, lambda syms: (calls.__setitem__("n", calls["n"] + 1) or stale_feed(syms)))
    check(calls["n"] == 1, "weekend: no freshness retries")

    calls["n"] = 0                                  # 10 minutes after the close → not "just closed" → no wait
    fetch_fresh(cfg, pd.Timestamp(t(6, 40)), lambda syms: (calls.__setitem__("n", calls["n"] + 1) or stale_feed(syms)))
    check(calls["n"] == 1, "mid-candle: no retry")

    # ── 13) single-instance lock + --status report ───────────────────────────
    print("[13] single-instance lock and --status report")
    with tempfile.TemporaryDirectory() as td:
        sp = os.path.join(td, "state.json")
        l1 = smc_bot.InstanceLock(sp)
        check(l1.acquire() is True, "first lock acquired")
        check("pid" in l1.owner(), f"owner file written ({l1.owner()!r})")
        l2 = smc_bot.InstanceLock(sp)
        check(l2.acquire() is False, "second runner on the same state file is refused")
        check(smc_bot.acquire_instance_lock(sp, attempts=2, pause=0.01) is None, "helper gives up while lock is held")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = smc_bot.show_status(sp)
        out = buf.getvalue()
        check(rc == 0 and "RUNNING" in out and "NOT running" not in out, f"status reports RUNNING while lock held (rc={rc})")

        smc_bot.save_state(sp, {**new_state(), "initialized": True, "last_scan_utc": t(6, 45).isoformat(),
                                "stats": {"alerts": 2, "tp": 1, "sl": 0}})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            smc_bot.show_status(sp, delay_seconds=30.0)
        out = buf.getvalue()
        check("Last scan:" in out and "History:   alerts 2 · TP 1 · SL 0 · no-setup notices 0" in out
              and "Next scan:" in out,
              "status prints last scan, history (incl. no-setup notices) and next scan")

        l1.release()
        check(not os.path.exists(l1.owner_path), "owner file removed on release")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc2 = smc_bot.show_status(sp)
        check(rc2 == 1 and "NOT running" in buf.getvalue(), "status reports NOT running after release")
        l3 = smc_bot.InstanceLock(sp)
        check(l3.acquire() is True, "lock can be acquired again after release")
        l3.release()

        # stale owner/lock files from a dead process do not block a new runner
        with open(l1.owner_path, "w", encoding="utf-8") as f:
            f.write("pid 999999 · started yesterday\n")
        l4 = smc_bot.acquire_instance_lock(sp, attempts=1)
        check(l4 is not None, "stale lock/owner files do not block a new runner")
        l4.release()

    # ── 14) "no setup formed" notice: opt-out and send-failure handling ──────
    print("[14] NO SETUP FORMED notice: opt-out, failed delivery, summary")
    clock = {"now": t(4, 30)}
    feed = FakeFeed(LONG_ROWS)
    sender = FakeSender()
    cfg_off = make_cfg(sender, clock, notify_no_setup=False)
    state = new_state()
    scan_once(cfg_off, state, feed)                     # hello + seed
    clock["now"] = t(4, 31)
    res_off = scan_once(cfg_off, state, feed)
    check(res_off["new"] == 0 and res_off["no_setup"] == 0 and len(sender.messages) == 1,
          "notify_no_setup=False: quiet scan sends nothing")
    check(state["stats"]["no_setup"] == 0, "stats.no_setup stays 0 when disabled")

    sender2 = FakeSender()
    sender2.fail = lambda text: "NO SETUP FORMED" in text
    cfg_on = make_cfg(sender2, clock)
    state2 = new_state()
    scan_once(cfg_on, state2, feed)                     # hello + seed
    clock["now"] = t(4, 32)
    res_fail = scan_once(cfg_on, state2, feed)
    check(res_fail["new"] == 0 and res_fail["no_setup"] == 0 and state2["stats"]["no_setup"] == 0,
          "undelivered no-setup notice is not counted")
    check(state2["last_scan_utc"] == pd.Timestamp(t(4, 32)).isoformat(), "scan still completes and records last_scan_utc")
    sender2.fail = lambda text: False
    clock["now"] = t(4, 33)
    res_ok = scan_once(cfg_on, state2, feed)
    check(res_ok["no_setup"] == 1 and state2["stats"]["no_setup"] == 1 and "NO SETUP FORMED" in sender2.messages[-1],
          "next quiet scan delivers and counts the notice")
    check("no-setup notice sent" in smc_bot.scan_summary(res_ok)
          and "no-setup notice sent" not in smc_bot.scan_summary(res_fail),
          "scan_summary mentions the notice only when it was sent")
    clock["now"] = t(4, 34)                                      # same 04:30 slot again
    res_dup = scan_once(cfg_on, state2, feed)
    check(res_dup["new"] == 0 and res_dup["no_setup"] == 0 and sender2.count("NO SETUP FORMED") == 1,
          "duplicate scan in the same 15m slot does not resend the notice")
    clock["now"] = t(4, 46)                                      # next slot (04:45)
    res_next = scan_once(cfg_on, state2, feed)
    check(res_next["no_setup"] == 1 and sender2.count("NO SETUP FORMED") == 2
          and state2["stats"]["no_setup"] == 2, "next 15m slot sends a fresh no-setup notice")

    print("\nRESULT:", "ALL PASS" if ok else "SOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(run())
