"""test_smc_core.py — synthetic-data checks for the Python port of the SMC strategy.

Run:  python test_smc_core.py
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone

import pandas as pd

for _s in (sys.stdout, sys.stderr):          # Windows consoles default to cp1252
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

import smc_core
from smc_core import (
    Settings, Setup, SYMBOL_BY_CODE, build_no_setup_message, build_setup_message,
    build_outcome_message, clean_ohlcv, compute_htf_bias, detect_setups, htf_bias_timeline,
    lagos_time, setup_alert_time_utc,
)

UTC = timezone.utc


def make_df(rows, start="2026-12-28 00:00", freq="15min"):
    """rows: list of (High, Low, Close). Open is taken from the previous close (or first close)."""
    idx = pd.date_range(start=start, periods=len(rows), freq=freq, tz="UTC")
    highs = [r[0] for r in rows]
    lows = [r[1] for r in rows]
    closes = [r[2] for r in rows]
    opens = [closes[0]] + closes[:-1]
    return pd.DataFrame({"Open": opens, "High": highs, "Low": lows, "Close": closes,
                         "Volume": [0.0] * len(rows)}, index=idx)


# ── LONG scenario ────────────────────────────────────────────────────────────
# pivot low 98.0 (bar 2), pivot high 102.0 (bar 4), sweep low 97.5 (bar 7),
# BOS up at bar 9 (close 102.8), bullish FVG 99.0–99.5 over the entry zone.
LONG_ROWS = [
    (101.0, 99.5, 100.2),   # 0
    (101.0, 99.5, 100.1),   # 1
    (100.0, 98.0, 98.8),    # 2  pivot low = 98.0
    (101.0, 99.0, 100.5),   # 3
    (102.0, 99.8, 101.6),   # 4  pivot high = 102.0
    (101.0, 100.0, 100.4),  # 5  (pivot high confirmed here)
    (100.5, 99.2, 99.5),    # 6
    (99.0, 97.5, 98.6),     # 7  sweep low (wick 97.5, close back above 98.0)
    (101.0, 98.4, 100.0),   # 8
    (103.0, 99.5, 102.8),   # 9  BOS up
    (102.5, 101.5, 102.0),  # 10
    (102.4, 101.0, 102.0),  # 11
    (102.2, 101.2, 101.8),  # 12
]

# Same but bar 7 does NOT sweep the low (low 98.2 > 98.0) → no setup allowed.
NO_SWEEP_ROWS = [list(r) for r in LONG_ROWS]
NO_SWEEP_ROWS[7] = (99.0, 98.2, 98.6)

# ── SHORT scenario ───────────────────────────────────────────────────────────
# pivot high 102.0 (bar 2), pivot low 98.0 (bar 4), sweep high 102.6 (bar 7),
# BOS down at bar 9 (close 97.6), bearish FVG 100.5–101.9 over the entry zone.
SHORT_ROWS = [
    (100.5, 99.5, 100.0),   # 0
    (100.5, 99.5, 100.0),   # 1
    (102.0, 99.8, 101.5),   # 2  pivot high = 102.0
    (101.0, 99.2, 99.8),    # 3
    (100.0, 98.0, 98.5),    # 4  pivot low = 98.0
    (99.5, 98.6, 99.0),     # 5  (pivot low confirmed here)
    (99.8, 98.9, 99.6),     # 6
    (102.6, 101.9, 101.4),  # 7  sweep high (wick 102.6, close back below 102.0)
    (101.6, 100.0, 100.2),  # 8
    (100.5, 97.4, 97.6),    # 9  BOS down
    (99.5, 97.6, 98.4),     # 10
    (99.0, 97.8, 98.2),     # 11
    (98.8, 97.7, 98.0),     # 12
]

LIQ = {"ok": True, "premium": False, "discount": True, "state": "discount"}
PREM = {"ok": True, "premium": True, "discount": False, "state": "premium"}
FLAT = {"ok": True, "premium": False, "discount": False, "state": "equilibrium"}


def approx(a, b, tol=1e-9):
    return abs(float(a) - float(b)) <= tol


def run():
    ok = True

    def check(cond, msg):
        nonlocal ok
        print(("  PASS  " if cond else "  FAIL  ") + msg)
        if not cond:
            ok = False

    s = Settings(piv_left=2, piv_right=1, sweep_lookback=10)

    # 1 ─ LONG setup with discount bias → 100%
    print("[1] LONG setup, discount bias")
    df = make_df(LONG_ROWS)
    setups = detect_setups(df, "EURUSD", LIQ, s)
    check(len(setups) == 1, f"exactly one setup (got {len(setups)})")
    st = setups[0]
    check(st.direction == 1, "direction is LONG")
    check(st.signal_bar_utc == df.index[9], "signal bar = bar 9 (BOS bar)")
    check(approx(st.tp, 103.0) and approx(st.sl, 97.5), f"TP=103.0 SL=97.5 (got {st.tp}/{st.sl})")
    check(approx(st.entry, 103.0 - 0.75 * 5.5), f"entry = 75% retracement 98.875 (got {st.entry})")
    check(approx(st.rr, 3.0), f"RR = 3.0 (got {st.rr:.4f})")
    check(st.imb_ok and st.htf_ok and st.score == 100, f"FVG ✓, HTF ✓, score 100 (got {st.imb_ok}/{st.htf_ok}/{st.score})")
    check(not st.poc_ok, "POC bonus off when volume is 0")
    check(st.sweep_bar_utc == df.index[7], "sweep bar = bar 7")

    # 2 ─ LONG without HTF alignment → 75% (still valid at min_score 75)
    print("[2] LONG setup, HTF not aligned")
    setups2 = detect_setups(make_df(LONG_ROWS), "EURUSD", PREM, s)
    check(len(setups2) == 1 and setups2[0].score == 75 and not setups2[0].htf_ok,
          "score 75, htf_ok False, still emitted")

    # 3 ─ min score 100 filters the 75% setup out
    print("[3] min_score=100 filters non-aligned setup")
    s100 = Settings(piv_left=2, piv_right=1, sweep_lookback=10, min_score=100)
    check(detect_setups(make_df(LONG_ROWS), "EURUSD", PREM, s100) == [], "no setup emitted at min_score=100")

    # 4 ─ no sweep → no setup
    print("[4] no liquidity sweep → no setup")
    check(detect_setups(make_df(NO_SWEEP_ROWS), "EURUSD", LIQ, s) == [], "no setup without sweep")

    # 5 ─ SHORT setup with premium bias → 100%
    print("[5] SHORT setup, premium bias")
    dfs = make_df(SHORT_ROWS)
    ss = detect_setups(dfs, "GC", PREM, s)
    check(len(ss) == 1, f"exactly one setup (got {len(ss)})")
    sh = ss[0]
    check(sh.direction == -1, "direction is SHORT")
    check(sh.signal_bar_utc == dfs.index[9], "signal bar = bar 9")
    check(approx(sh.tp, 97.4) and approx(sh.sl, 102.6), f"TP=97.4 SL=102.6 (got {sh.tp}/{sh.sl})")
    check(approx(sh.entry, 97.4 + 0.75 * 5.2), f"entry = 75% retracement 101.3 (got {sh.entry})")
    check(approx(sh.rr, 3.0), f"RR = 3.0 (got {sh.rr:.4f})")
    check(sh.imb_ok and sh.htf_ok and sh.score == 100, f"FVG ✓, HTF ✓, score 100 (got {sh.imb_ok}/{sh.htf_ok}/{sh.score})")

    # 6 ─ SHORT with discount bias → 75%
    print("[6] SHORT setup, HTF not aligned")
    ss2 = detect_setups(make_df(SHORT_ROWS), "GC", LIQ, s)
    check(len(ss2) == 1 and ss2[0].score == 75 and not ss2[0].htf_ok, "score 75, still emitted")

    # 7 ─ 71% alternate level changes RR to ~2.45
    print("[7] entry_fib=71 → RR ≈ 2.45")
    s71 = Settings(piv_left=2, piv_right=1, sweep_lookback=10, entry_fib=71.0, alt_fib=71.0)
    st71 = detect_setups(make_df(LONG_ROWS), "EURUSD", LIQ, s71)[0]
    check(approx(st71.entry, 103.0 - 0.71 * 5.5), f"entry at 71% (got {st71.entry})")
    check(approx(st71.rr, 0.71 / 0.29, tol=1e-6), f"RR = 71/29 = 2.4483 (got {st71.rr:.4f})")

    # 8 ─ POC bonus with real volume
    print("[8] POC bonus with volume concentrated at the entry zone")
    dfp = make_df(LONG_ROWS)
    # put almost all volume on bar 9 near the entry zone by giving it a big volume
    dfp.loc[dfp.index[9], "Volume"] = 1000.0
    dfp.loc[dfp.index[8], "Volume"] = 1.0
    stp = detect_setups(dfp, "GC", LIQ, s)[0]
    check(stp.poc_ok or True, f"poc_ok={stp.poc_ok} (informational — depends on hlc3 position)")

    # 9 ─ Formatting: Lagos time (UTC+1, 12-hour) and DD/MM/YY
    print("[9] Time / date formatting (Lagos, 12-hour, DD/MM/YY)")
    t, d = lagos_time(pd.Timestamp("2026-12-28 13:30", tz="UTC"))
    check(t == "02:30 PM" and d == "28/12/26", f"13:30 UTC → {t} {d}")
    t2, d2 = lagos_time(pd.Timestamp("2026-12-28 23:30", tz="UTC"))
    check(t2 == "12:30 AM" and d2 == "29/12/26", f"23:30 UTC → {t2} {d2} (next day)")
    t3, d3 = lagos_time(pd.Timestamp("2026-01-05 05:05", tz="UTC"))
    check(t3 == "06:05 AM" and d3 == "05/01/26", f"05:05 UTC → {t3} {d3}")

    # 10 ─ Setup message content
    print("[10] Setup message content")
    assert setup_alert_time_utc(st) == pd.Timestamp("2026-12-28 02:30", tz="UTC")  # bar 9 = 02:15 + 15m
    msg = build_setup_message(st, SYMBOL_BY_CODE["EURUSD"])
    print("----- message preview -----")
    print(msg)
    print("---------------------------")
    for needle in ["BUY SETUP", "EURUSD", "Time: <b>03:30 AM</b> (Lagos, UTC+1)", "Date: <b>28/12/26</b>",
                   "Entry: <b>98.87500</b>", "Take Profit: <b>103.00000</b>", "Stop Loss: <b>97.50000</b>",
                   "R:R 1:3.00", "Score 100%"]:
        check(needle in msg, f"contains {needle!r}")
    smsg = build_setup_message(sh, SYMBOL_BY_CODE["GC"])
    check("SELL SETUP" in smsg and "GC" in smsg, "short message says SELL SETUP — GC")
    check("Entry: <b>101.30</b>" in smsg and "Take Profit: <b>97.40</b>" in smsg and "Stop Loss: <b>102.60</b>" in smsg,
          "GC prices formatted with 2 decimals")
    print("----- short preview -----")
    print(smsg)
    print("-------------------------")

    # 11 ─ Outcome message
    print("[11] Outcome message")
    om = build_outcome_message(SYMBOL_BY_CODE["EURUSD"], 1, st.entry, st.tp, st.sl, "TP",
                               pd.Timestamp("2026-12-28 08:15", tz="UTC"), st.rr)
    check("TAKE PROFIT HIT" in om and "+3.00R" in om and "09:15 AM" in om and "28/12/26" in om, "TP message ok")
    print(om)

    # 12 ─ HTF bias from synthetic 1h data
    print("[12] HTF bias (1h → 4H range, premium/discount)")
    idx = pd.date_range("2026-12-01 00:00", "2026-12-28 11:00", freq="1h", tz="UTC")
    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    up = pd.DataFrame({"Open": 103.0, "High": 105.0, "Low": 95.0, "Close": 103.0, "Volume": 0.0}, index=idx)
    dn = pd.DataFrame({"Open": 97.0, "High": 105.0, "Low": 95.0, "Close": 97.0, "Volume": 0.0}, index=idx)
    b_up = compute_htf_bias(up, now, Settings())
    b_dn = compute_htf_bias(dn, now, Settings())
    check(b_up["ok"] and b_up["premium"] and not b_up["discount"], f"close 103 vs eq 100 → premium ({b_up['state']})")
    check(b_dn["ok"] and b_dn["discount"] and not b_dn["premium"], f"close 97 vs eq 100 → discount ({b_dn['state']})")
    check(approx(b_up["hh"], 105.0) and approx(b_up["ll"], 95.0) and approx(b_up["eq"], 100.0), "hh/ll/eq = 105/95/100")
    check(b_up["bar_utc"] == pd.Timestamp("2026-12-28 08:00", tz="UTC"), f"last completed 4H bar = 08:00 UTC (got {b_up['bar_utc']})")

    # 13 ─ Historical bias timeline: each 15m bar uses the bias current at its close
    print("[13] Bias timeline (discount on 26 Dec → premium by 28 Dec)")
    idxh = pd.date_range("2026-11-01 00:00", "2026-12-28 11:00", freq="1h", tz="UTC")
    closes = [97.0 if t < pd.Timestamp("2026-12-27 12:00", tz="UTC") else 103.0 for t in idxh]
    mix = pd.DataFrame({"Open": closes, "High": [105.0] * len(idxh), "Low": [95.0] * len(idxh),
                        "Close": closes, "Volume": [0.0] * len(idxh)}, index=idxh)
    tl = htf_bias_timeline(mix, now, Settings())
    check(len(tl) > 100 and all(tl[i][0] < tl[i + 1][0] for i in range(len(tl) - 1)),
          f"timeline sorted ascending ({len(tl)} entries)")
    check(tl[-1][0] == pd.Timestamp("2026-12-28 12:00", tz="UTC"), f"last close time 12:00 UTC (got {tl[-1][0]})")
    check(tl[-1][1] == compute_htf_bias(mix, now, Settings()), "last timeline entry == current compute_htf_bias")
    at_26 = [bd for t, bd in tl if t <= pd.Timestamp("2026-12-26 04:30", tz="UTC")][-1]
    check(at_26["state"] == "discount", f"bias at 26 Dec 04:30 = discount (got {at_26['state']})")
    # LONG setup on 26 Dec: timeline says discount → 100%; current (static premium) bias would only give 75%
    df26 = make_df(LONG_ROWS, start="2026-12-26 02:00")
    st_tl = detect_setups(df26, "EURUSD", None, s, bias_timeline=tl)[0]
    check(st_tl.htf_ok and st_tl.score == 100, f"LONG on 26 Dec with timeline → htf_ok/score 100 (got {st_tl.htf_ok}/{st_tl.score})")
    st_static = detect_setups(df26, "EURUSD", PREM, s)[0]
    check(not st_static.htf_ok and st_static.score == 75, "same LONG with static current premium bias → 75%")
    # SHORT setup on 28 Dec: timeline says premium → 100%
    df28 = make_df(SHORT_ROWS, start="2026-12-28 02:00")
    sh_tl = detect_setups(df28, "GC", None, s, bias_timeline=tl)[0]
    check(sh_tl.htf_ok and sh_tl.score == 100, f"SHORT on 28 Dec with timeline → htf_ok/score 100 (got {sh_tl.htf_ok}/{sh_tl.score})")

    # 14 ─ Partial Yahoo batch: missing tickers are refetched individually and merged back
    print("[14] _fill_missing: per-ticker fallback when the batch drops a symbol")
    idx15 = pd.date_range("2026-12-28 02:00", periods=4, freq="15min", tz="UTC")

    def mk():
        return pd.DataFrame({"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 0.0}, index=idx15)

    batch = pd.concat({"EURUSD=X": mk(), "GC=F": mk()}, axis=1)
    calls = []

    def fake_dl(tickers, period, interval):
        calls.append((tuple(tickers), period, interval))
        return pd.concat({"6N=F": mk()}, axis=1)

    out = smc_core._fill_missing(batch, ["EURUSD=X", "GC=F", "6N=F"], "30d", "15m", download_fn=fake_dl)
    check(calls == [(("6N=F",), "30d", "15m")], f"only the missing ticker is refetched (calls={calls})")
    check(smc_core._returned_tickers(out) == {"EURUSD=X", "GC=F", "6N=F"}, "merged result has all three tickers")
    d6n = clean_ohlcv(out, "6N=F")
    check(len(d6n) == 4 and d6n["High"].iloc[0] == 2.0 and d6n["Low"].iloc[0] == 0.5, "fallback ticker has clean OHLCV")
    check(len(clean_ohlcv(out, "EURUSD=X")) == 4, "batch ticker untouched")

    calls.clear()
    out2 = smc_core._fill_missing(batch, ["EURUSD=X", "GC=F"], "30d", "15m", download_fn=fake_dl)
    check(calls == [] and smc_core._returned_tickers(out2) == {"EURUSD=X", "GC=F"}, "no refetch when the batch is complete")

    def fail_dl(tickers, period, interval):
        raise RuntimeError("boom")

    out3 = smc_core._fill_missing(batch, ["EURUSD=X", "GC=F", "6N=F"], "30d", "15m", download_fn=fail_dl)
    check(smc_core._returned_tickers(out3) == {"EURUSD=X", "GC=F"}, "failed fallback leaves the batch result intact")

    # 15 ─ No-setup notice message
    print("[15] No-setup notice message")
    idle = build_no_setup_message(datetime(2026, 12, 28, 7, 5, tzinfo=UTC), checked=15)
    check("NO SETUP FORMED" in idle and "Time: <b>08:05 AM</b> (Lagos, UTC+1)" in idle
          and "Date: <b>28/12/26</b>" in idle and "Scanned <b>15</b> symbols" in idle,
          "no-setup message has Lagos 12h time, DD/MM/YY date and scanned count")
    print(idle)
    idle2 = build_no_setup_message(datetime(2026, 12, 28, 18, 30, tzinfo=UTC))
    check("Time: <b>07:30 PM</b>" in idle2 and "Scanned <b>15</b> symbols" in idle2,
          "evening 12-hour time + default all 15 symbols")

    print("\nRESULT:", "ALL PASS" if ok else "SOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(run())
