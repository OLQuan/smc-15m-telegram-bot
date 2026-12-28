"""smc_core.py — data + strategy + message formatting for the 15m SMC Telegram bot.

Pure logic only: no Telegram calls, no state files. This is a Python port of
smc_15m_strategy.pine (Pine Script v6 indicator).

Strategy (from "The ONLY 15 Minute Trading Strategy You Need in 2026"):
  - HTF (4H) bias: close above/below the 50% of the 30-bar 4H range = premium/discount.
  - 15m: liquidity sweep (wick beyond last confirmed swing, close back inside)
    followed within N bars by a BOS (close beyond the opposite swing).
  - Entry: limit at the 75% retracement of the leg from sweep bar to BOS bar.
  - SL: leg extreme. TP: opposite extreme of the leg (1:3 RR at 75%).
  - Score: 50 (sweep + BOS) + 25 (HTF alignment) + 25 (FVG overlapping entry zone).
  - Bonus (not scored): approximate POC of the leg sits inside the entry zone.
"""
from __future__ import annotations

import os
import time as _time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

import numpy as np
import pandas as pd

try:  # allows importing the module for unit tests even if yfinance is missing
    import yfinance as yf
except Exception:  # pragma: no cover
    yf = None

# Lagos (WAT) is UTC+1 all year round — no DST.
LAGOS_TZ = timezone(timedelta(hours=1), "WAT")
BAR_MINUTES = 15


# ───────────────────────────── Symbols ──────────────────────────────────────
@dataclass(frozen=True)
class SymbolDef:
    code: str       # display / state code
    yahoo: str      # Yahoo Finance ticker
    name: str       # human name
    decimals: int   # price display precision


SYMBOLS: tuple[SymbolDef, ...] = (
    # ── Forex majors (Yahoo FX feed; volume is 0 → POC bonus unavailable) ──
    SymbolDef("EURUSD", "EURUSD=X", "EUR/USD", 5),
    SymbolDef("GBPUSD", "GBPUSD=X", "GBP/USD", 5),
    SymbolDef("USDJPY", "USDJPY=X", "USD/JPY", 3),
    SymbolDef("USDCHF", "USDCHF=X", "USD/CHF", 5),
    SymbolDef("USDCAD", "USDCAD=X", "USD/CAD", 5),
    SymbolDef("AUDUSD", "AUDUSD=X", "AUD/USD", 5),
    SymbolDef("NZDUSD", "NZDUSD=X", "NZD/USD", 5),
    # ── CME futures (continuous front month on Yahoo) ──
    SymbolDef("GC", "GC=F", "Gold Futures (GC)", 2),
    SymbolDef("6E", "6E=F", "Euro FX Futures (6E)", 5),
    SymbolDef("6B", "6B=F", "British Pound Futures (6B)", 5),
    SymbolDef("6J", "6J=F", "Japanese Yen Futures (6J)", 7),
    SymbolDef("6A", "6A=F", "Australian Dollar Futures (6A)", 5),
    SymbolDef("6C", "6C=F", "Canadian Dollar Futures (6C)", 5),
    SymbolDef("6S", "6S=F", "Swiss Franc Futures (6S)", 5),
    SymbolDef("6N", "6N=F", "New Zealand Dollar Futures (6N)", 5),
)
SYMBOL_BY_CODE = {s.code: s for s in SYMBOLS}


# ───────────────────────────── Settings ─────────────────────────────────────
@dataclass
class Settings:
    htf_hours: int = 4          # HTF anchor (4H)
    htf_lookback: int = 30      # HTF bars in the HTF range
    piv_left: int = 5           # swing pivot left bars
    piv_right: int = 3          # swing pivot right bars
    sweep_lookback: int = 20    # max bars from sweep to BOS
    min_score: int = 75         # minimum trade score (%)
    entry_fib: float = 75.0     # entry retracement level (%)
    alt_fib: float = 71.0       # secondary level (%)
    use_alt_fib: bool = True
    imb_tol_pct: float = 0.0    # FVG overlap tolerance (% of leg range)
    poc_tol_pct: float = 10.0   # POC proximity to entry zone (% of leg range)
    expiry_bars: int = 60       # cancel pending setup after N bars
    poc_bins: int = 24

    @classmethod
    def from_env(cls) -> "Settings":
        e = os.environ.get

        def num(name: str, default, cast):
            try:
                return cast(str(e(name, default)).strip())
            except Exception:
                return cast(default)

        def flag(name: str, default: str = "1") -> bool:
            return str(e(name, default)).strip().lower() not in ("0", "false", "no", "off", "")

        return cls(
            htf_hours=num("HTF_HOURS", 4, int),
            htf_lookback=num("HTF_LOOKBACK", 30, int),
            piv_left=num("PIV_LEFT", 5, int),
            piv_right=num("PIV_RIGHT", 3, int),
            sweep_lookback=num("SWEEP_LOOKBACK", 20, int),
            min_score=num("MIN_SCORE", 75, int),
            entry_fib=num("ENTRY_FIB", 75.0, float),
            alt_fib=num("ALT_FIB", 71.0, float),
            use_alt_fib=flag("USE_ALT_FIB", "1"),
            imb_tol_pct=num("IMB_TOL_PCT", 0.0, float),
            poc_tol_pct=num("POC_TOL_PCT", 10.0, float),
            expiry_bars=num("EXPIRY_BARS", 60, int),
        )


@dataclass
class Setup:
    symbol: str
    direction: int                  # 1 = long (BUY), -1 = short (SELL)
    signal_bar_utc: pd.Timestamp    # bar START time (UTC) of the BOS bar
    entry: float
    sl: float
    tp: float
    score: int
    htf_ok: bool
    imb_ok: bool
    poc_ok: bool
    rr: float
    sweep_bar_utc: Optional[pd.Timestamp] = None
    sweep_px: Optional[float] = None


# ───────────────────────────── Data helpers ─────────────────────────────────
OHLCV = ["Open", "High", "Low", "Close", "Volume"]


def clean_ohlcv(raw, ticker: str) -> pd.DataFrame:
    """Extract one ticker from a yf.download() result → UTC-indexed, sorted, deduped OHLCV."""
    empty = pd.DataFrame(columns=OHLCV)
    if raw is None or len(raw) == 0:
        return empty
    df = raw
    if isinstance(df.columns, pd.MultiIndex):
        if ticker not in df.columns.get_level_values(0):
            return empty
        df = df[ticker].copy()
    df = df.dropna(how="all")
    for c in ("Open", "High", "Low", "Close"):
        if c not in df.columns:
            return empty
    keep = ["Open", "High", "Low", "Close"] + (["Volume"] if "Volume" in df.columns else [])
    df = df[keep].copy()
    for c in keep:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    if "Volume" not in df.columns:
        df["Volume"] = 0.0
    else:
        df["Volume"] = df["Volume"].fillna(0.0)
    df = df.dropna(subset=["Open", "High", "Low", "Close"])
    df.index = pd.to_datetime(df.index, utc=True)
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df


def completed_bars(df: pd.DataFrame, bar_minutes: int, now_utc: datetime) -> pd.DataFrame:
    """Keep only bars whose full interval has closed by now_utc (bar index = bar open time)."""
    if df is None or df.empty:
        return pd.DataFrame(columns=OHLCV)
    cutoff = pd.Timestamp(now_utc).tz_convert("UTC") - pd.Timedelta(minutes=bar_minutes)
    return df[df.index <= cutoff]


def download(tickers, period: str, interval: str, retries: int = 3, pause: float = 4.0):
    """yf.download with retries, single-threaded.

    threads=False is deliberate: yfinance keeps its cookie cache in a SQLite DB, and its
    multi-threaded download occasionally crashed one ticker with ``OperationalError:
    database is locked`` on a fresh GitHub Actions runner. Sequential fetching is ~20 s for
    all 15 symbols (vs ~5 s) and never drops a symbol.
    Returns the raw (possibly MultiIndex) DataFrame.
    """
    if yf is None:
        raise RuntimeError("yfinance is not installed — run: pip install -r requirements.txt")
    tickers = list(tickers)
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            raw = yf.download(
                tickers, period=period, interval=interval,
                auto_adjust=False, progress=False, group_by="ticker", threads=False,
            )
            if raw is not None and len(raw) > 0:
                return raw
            last_err = RuntimeError(f"empty response for interval={interval}")
        except Exception as ex:  # noqa: BLE001
            last_err = ex
        if attempt < retries:
            _time.sleep(pause * attempt)
    raise RuntimeError(f"Yahoo Finance download failed (interval={interval}): {last_err}")


def _returned_tickers(raw) -> set[str]:
    """Ticker names actually present in a yf.download(group_by='ticker') result."""
    if raw is None or len(raw) == 0 or not isinstance(raw.columns, pd.MultiIndex):
        return set()
    return set(raw.columns.get_level_values(0))


def _fill_missing(raw, tickers, period: str, interval: str, download_fn=download):
    """Refetch individually (and merge back) any ticker missing from the batch result."""
    missing = [t for t in tickers if t not in _returned_tickers(raw)]
    for ticker in missing:
        try:
            one = download_fn([ticker], period, interval)
        except Exception:  # noqa: BLE001 — scan_once reports any symbol still missing
            continue
        if ticker in _returned_tickers(one):
            one = one.loc[:, one.columns.get_level_values(0) == ticker]
            raw = pd.concat([raw, one], axis=1)
    if missing and raw is not None and len(raw.columns) > 0:
        raw = raw.sort_index(axis=1)
    return raw


def fetch_data(symbols, period_15m: str = "30d", period_1h: str = "60d"):
    """Return (raw_15m, raw_1h) from Yahoo Finance.

    One batched request per interval; any symbol that the batch failed to return is
    fetched on its own and merged in, so a single flaky ticker never costs a scan.
    """
    tickers = [s.yahoo for s in symbols]
    raw15 = _fill_missing(download(tickers, period_15m, "15m"), tickers, period_15m, "15m")
    raw1h = _fill_missing(download(tickers, period_1h, "60m"), tickers, period_1h, "60m")
    return raw15, raw1h


# ───────────────────────────── HTF bias (4H premium / discount) ────────────
def _unknown_bias() -> dict:
    return {"ok": False, "premium": False, "discount": False, "state": "unknown",
            "hh": None, "ll": None, "eq": None, "close": None, "bar_utc": None}


def _completed_htf_bars(df_1h: pd.DataFrame, now_utc: datetime, s: Settings):
    """Resample completed 1h bars into HTF (4H) bars that have fully closed by now_utc."""
    if df_1h is None or df_1h.empty:
        return None
    d = completed_bars(df_1h, 60, now_utc)
    if d.empty:
        return None
    rule = f"{s.htf_hours}h"
    htf = (
        d.resample(rule, origin="epoch", label="left", closed="left")
        .agg({"Open": "first", "High": "max", "Low": "min", "Close": "last"})
        .dropna(subset=["Open", "High", "Low", "Close"])
    )
    return htf[htf.index + pd.Timedelta(hours=s.htf_hours) <= pd.Timestamp(now_utc)]


def _bias_at_htf_bar(htf: pd.DataFrame, i: int, lookback: int) -> dict:
    """Premium/discount of the last closed HTF bar `i` measured against the trailing `lookback` range."""
    win = htf.iloc[i - lookback + 1:i + 1]
    hh = float(win["High"].max())
    ll = float(win["Low"].min())
    close = float(htf["Close"].iloc[i])
    eq = (hh + ll) / 2.0
    state = "premium" if close > eq else "discount" if close < eq else "equilibrium"
    return {"ok": True, "premium": close > eq, "discount": close < eq, "state": state,
            "hh": hh, "ll": ll, "eq": eq, "close": close, "bar_utc": htf.index[i]}


def compute_htf_bias(df_1h: pd.DataFrame, now_utc: datetime, s: Settings) -> dict:
    """Current 4H premium/discount bias (uses only HTF bars closed by now_utc)."""
    htf = _completed_htf_bars(df_1h, now_utc, s)
    if htf is None or len(htf) < s.htf_lookback:
        return _unknown_bias()
    return _bias_at_htf_bar(htf, len(htf) - 1, s.htf_lookback)


def htf_bias_timeline(df_1h: pd.DataFrame, now_utc: datetime, s: Settings) -> list[tuple[pd.Timestamp, dict]]:
    """Historical bias: [(htf_close_time_utc, bias_dict), ...] ascending by close time.

    Entry k is the bias a 15m bar saw if its close lies in
    [timeline[k][0], timeline[k+1][0]). Each entry only uses HTF bars that had
    already closed at that time (no lookahead), so historical setups in the
    detection window are scored with the bias that was current back then.
    """
    htf = _completed_htf_bars(df_1h, now_utc, s)
    if htf is None or len(htf) < s.htf_lookback:
        return []
    lb = s.htf_lookback
    step = pd.Timedelta(hours=s.htf_hours)
    return [(htf.index[i] + step, _bias_at_htf_bar(htf, i, lb))
            for i in range(lb - 1, len(htf))]


# ───────────────────────────── Structure helpers ────────────────────────────
def _pivot_high(h: np.ndarray, p: int, L: int, R: int) -> bool:
    hp = h[p]
    if L > 0 and hp < h[p - L:p].max():
        return False
    if R > 0 and hp <= h[p + 1:p + 1 + R].max():
        return False
    return True


def _pivot_low(l: np.ndarray, p: int, L: int, R: int) -> bool:
    lp = l[p]
    if L > 0 and lp > l[p - L:p].min():
        return False
    if R > 0 and lp >= l[p + 1:p + 1 + R].min():
        return False
    return True


def find_fvg(h, l, start_bar: int, b: int, zone_lo: float, zone_hi: float, direction: int, tol: float):
    """Newest 3-candle gap in bars [start_bar..b] overlapping [zone_lo, zone_hi]."""
    max_i = b - start_bar
    for i in range(0, max_i - 1):
        k = b - i
        if direction == 1:          # bullish FVG: low[k] > high[k-2]
            g_top, g_bot = float(l[k]), float(h[k - 2])
            if g_top > g_bot and g_top >= zone_lo - tol and g_bot <= zone_hi + tol:
                return True, g_top, g_bot, k - 2
        else:                        # bearish FVG: high[k] < low[k-2]
            g_top, g_bot = float(l[k - 2]), float(h[k])
            if g_top > g_bot and g_top >= zone_lo - tol and g_bot <= zone_hi + tol:
                return True, g_top, g_bot, k - 2
    return False, None, None, None


def compute_poc(h, l, c, vol, start_bar: int, b: int, r_lo: float, r_hi: float, bins: int):
    """Approximate volume-profile POC over bars [start_bar..b] (hlc3 × volume, equal bins)."""
    span = r_hi - r_lo
    if span <= 0 or b < start_bar:
        return None, 0.0
    typ = (h[start_bar:b + 1] + l[start_bar:b + 1] + c[start_bar:b + 1]) / 3.0
    v = np.nan_to_num(np.asarray(vol[start_bar:b + 1], dtype=float), nan=0.0, posinf=0.0, neginf=0.0)
    if float(v.sum()) <= 0.0:
        return None, 0.0
    idxs = np.floor((typ - r_lo) / span * bins).astype(int)
    idxs = np.clip(idxs, 0, bins - 1)
    totals = np.bincount(idxs, weights=v, minlength=bins)
    best = int(np.argmax(totals))
    if float(totals[best]) <= 0.0:
        return None, 0.0
    return float(r_lo + (best + 0.5) / bins * span), float(totals[best])


# ───────────────────────────── Setup detection ──────────────────────────────
def detect_setups(df: pd.DataFrame, symbol: str, bias: Optional[dict], s: Settings,
                  bias_timeline: Optional[list] = None) -> list[Setup]:
    """Run the SMC state machine over completed 15m bars; returns every setup found.

    `bias` is a static bias dict (used for every bar) — or pass `bias_timeline`
    from htf_bias_timeline(): each bar then uses the bias whose HTF bar had
    closed by that 15m bar's close time (the live behaviour).
    """
    if df is None or len(df) < (s.piv_left + s.piv_right + 2):
        return []
    h = df["High"].to_numpy(dtype=float)
    l = df["Low"].to_numpy(dtype=float)
    c = df["Close"].to_numpy(dtype=float)
    vol = df["Volume"].to_numpy(dtype=float) if "Volume" in df.columns else np.zeros(len(df))
    idx = df.index
    n = len(df)
    L, R = s.piv_left, s.piv_right
    f_entry = s.entry_fib / 100.0
    f_alt = s.alt_fib / 100.0
    static_prem = bool(bias and bias.get("premium"))
    static_disc = bool(bias and bias.get("discount"))
    use_timeline = bool(bias_timeline)
    tl_times = [t for t, _ in bias_timeline] if use_timeline else []
    tl_biases = [bd for _, bd in bias_timeline] if use_timeline else []
    ti = -1
    bar_step = pd.Timedelta(minutes=BAR_MINUTES)

    setups: list[Setup] = []
    last_sh = None
    last_sl = None
    sweep_hi_bar = None
    sweep_hi_px = None
    sweep_lo_bar = None
    sweep_lo_px = None
    last_long_bar = None
    last_short_bar = None

    for b in range(n):
        prev_sh, prev_sl = last_sh, last_sl
        p = b - R
        if p - L >= 0:
            if _pivot_high(h, p, L, R):
                last_sh = float(h[p])
            if _pivot_low(l, p, L, R):
                last_sl = float(l[p])

        if last_sh is not None and h[b] > last_sh and c[b] < last_sh:
            sweep_hi_bar = b
            sweep_hi_px = float(h[b])
        if last_sl is not None and l[b] < last_sl and c[b] > last_sl:
            sweep_lo_bar = b
            sweep_lo_px = float(l[b])

        if b == 0:
            continue
        if use_timeline:
            bar_close = idx[b] + bar_step
            while ti + 1 < len(tl_times) and tl_times[ti + 1] <= bar_close:
                ti += 1
            cur = tl_biases[ti] if ti >= 0 else None
            prem_b = bool(cur and cur.get("premium"))
            disc_b = bool(cur and cur.get("discount"))
        else:
            prem_b, disc_b = static_prem, static_disc
        bos_up = last_sh is not None and prev_sh is not None and c[b] > last_sh and c[b - 1] <= prev_sh
        bos_down = last_sl is not None and prev_sl is not None and c[b] < last_sl and c[b - 1] >= prev_sl

        # ── LONG: sweep low → BOS up, leg = lowest low to highest high since sweep ──
        if bos_up and sweep_lo_bar is not None and last_sl is not None:
            if (b - sweep_lo_bar) <= s.sweep_lookback and (last_long_bar is None or sweep_lo_bar > last_long_bar):
                leg_hi = float(h[sweep_lo_bar:b + 1].max())
                leg_lo = float(l[sweep_lo_bar:b + 1].min())
                rng = leg_hi - leg_lo
                if rng > 0:
                    e1 = leg_hi - f_entry * rng
                    e2 = leg_hi - f_alt * rng
                    if e1 < c[b] and e1 > leg_lo:
                        z_lo = min(e1, e2) if s.use_alt_fib else e1 - 0.02 * rng
                        z_hi = max(e1, e2) if s.use_alt_fib else e1 + 0.02 * rng
                        imb, _, _, _ = find_fvg(h, l, sweep_lo_bar, b, z_lo, z_hi, 1, s.imb_tol_pct / 100.0 * rng)
                        htf_ok = disc_b
                        score = 50 + (25 if htf_ok else 0) + (25 if imb else 0)
                        if score >= s.min_score:
                            poc, _ = compute_poc(h, l, c, vol, sweep_lo_bar, b, leg_lo, leg_hi, s.poc_bins)
                            ptol = s.poc_tol_pct / 100.0 * rng
                            poc_ok = poc is not None and (z_lo - ptol) <= poc <= (z_hi + ptol)
                            setups.append(Setup(
                                symbol=symbol, direction=1, signal_bar_utc=idx[b],
                                entry=float(e1), sl=float(leg_lo), tp=float(leg_hi),
                                score=int(score), htf_ok=bool(htf_ok), imb_ok=bool(imb), poc_ok=bool(poc_ok),
                                rr=float((leg_hi - e1) / (e1 - leg_lo)),
                                sweep_bar_utc=idx[sweep_lo_bar], sweep_px=float(sweep_lo_px),
                            ))
                            last_long_bar = b

        # ── SHORT: sweep high → BOS down, leg = highest high to lowest low since sweep ──
        if bos_down and sweep_hi_bar is not None and last_sh is not None:
            if (b - sweep_hi_bar) <= s.sweep_lookback and (last_short_bar is None or sweep_hi_bar > last_short_bar):
                leg_hi = float(h[sweep_hi_bar:b + 1].max())
                leg_lo = float(l[sweep_hi_bar:b + 1].min())
                rng = leg_hi - leg_lo
                if rng > 0:
                    e1 = leg_lo + f_entry * rng
                    e2 = leg_lo + f_alt * rng
                    if e1 > c[b] and e1 < leg_hi:
                        z_lo = min(e1, e2) if s.use_alt_fib else e1 - 0.02 * rng
                        z_hi = max(e1, e2) if s.use_alt_fib else e1 + 0.02 * rng
                        imb, _, _, _ = find_fvg(h, l, sweep_hi_bar, b, z_lo, z_hi, -1, s.imb_tol_pct / 100.0 * rng)
                        htf_ok = prem_b
                        score = 50 + (25 if htf_ok else 0) + (25 if imb else 0)
                        if score >= s.min_score:
                            poc, _ = compute_poc(h, l, c, vol, sweep_hi_bar, b, leg_lo, leg_hi, s.poc_bins)
                            ptol = s.poc_tol_pct / 100.0 * rng
                            poc_ok = poc is not None and (z_lo - ptol) <= poc <= (z_hi + ptol)
                            setups.append(Setup(
                                symbol=symbol, direction=-1, signal_bar_utc=idx[b],
                                entry=float(e1), sl=float(leg_hi), tp=float(leg_lo),
                                score=int(score), htf_ok=bool(htf_ok), imb_ok=bool(imb), poc_ok=bool(poc_ok),
                                rr=float((e1 - leg_lo) / (leg_hi - e1)),
                                sweep_bar_utc=idx[sweep_hi_bar], sweep_px=float(sweep_hi_px),
                            ))
                            last_short_bar = b
    return setups


# ───────────────────────────── Message formatting ───────────────────────────
def lagos_time(dt_utc) -> tuple[str, str]:
    """Return (time 'hh:mm AM/PM', date 'DD/MM/YY') in Lagos (UTC+1, 12-hour clock)."""
    t = pd.Timestamp(dt_utc)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    t = t.tz_convert("UTC").to_pydatetime().astimezone(LAGOS_TZ)
    return t.strftime("%I:%M %p"), t.strftime("%d/%m/%y")


def setup_alert_time_utc(st: Setup) -> pd.Timestamp:
    """Alert time = close of the signal (BOS) 15m bar (bar index = bar open time)."""
    return pd.Timestamp(st.signal_bar_utc) + pd.Timedelta(minutes=BAR_MINUTES)


def build_setup_message(st: Setup, sym: Optional[SymbolDef] = None) -> str:
    sym = sym or SYMBOL_BY_CODE[st.symbol]
    p = sym.decimals
    t_txt, d_txt = lagos_time(setup_alert_time_utc(st))
    is_buy = st.direction == 1
    head = "⚠️ <b>BUY SETUP</b>" if is_buy else "⚠️ <b>SELL SETUP</b>"
    bias_txt = "Discount ✓" if (is_buy and st.htf_ok) else "Premium ✓" if (not is_buy and st.htf_ok) else "Not aligned"
    extras = f"R:R 1:{st.rr:.2f} · Score {st.score}%" + (" · POC ★" if st.poc_ok else "")
    lines = [
        f"{head} — <b>{sym.code}</b>",
        f"Time: <b>{t_txt}</b> (Lagos, UTC+1)",
        f"Date: <b>{d_txt}</b>",
        "",
        f"Entry: <b>{st.entry:.{p}f}</b>",
        f"Take Profit: <b>{st.tp:.{p}f}</b>",
        f"Stop Loss: <b>{st.sl:.{p}f}</b>",
        "",
        extras,
        f"4H: {bias_txt} · FVG: {'✓' if st.imb_ok else '✗'} · {sym.name}",
    ]
    return "\n".join(lines)


STATUS_META = {
    "TP": ("✅", "TAKE PROFIT HIT"),
    "SL": ("🛑", "STOP LOSS HIT"),
    "Expired": ("⌛", "SETUP EXPIRED (not filled)"),
    "Missed": ("⏭️", "SETUP MISSED (TP before entry)"),
}


def build_outcome_message(sym: SymbolDef, direction: int, entry: float, tp: float, sl: float,
                          status: str, when_utc, rr: float = 3.0) -> str:
    """Follow-up message when a sent setup fills and hits TP/SL, expires or is missed."""
    icon, title = STATUS_META.get(status, ("ℹ️", status.upper()))
    t_txt, d_txt = lagos_time(when_utc)
    p = sym.decimals
    if status == "TP":
        detail = f"Entry {entry:.{p}f} → TP {tp:.{p}f} (+{rr:.2f}R)"
    elif status == "SL":
        detail = f"Entry {entry:.{p}f} → SL {sl:.{p}f} (-1.00R)"
    elif status == "Missed":
        detail = f"TP {tp:.{p}f} reached before limit {entry:.{p}f} filled"
    else:
        detail = f"Limit {entry:.{p}f} not filled in time"
    return "\n".join([
        f"{icon} <b>{title}</b> — <b>{sym.code}</b>",
        f"Time: <b>{t_txt}</b> (Lagos, UTC+1)",
        f"Date: <b>{d_txt}</b>",
        detail,
    ])


def build_no_setup_message(now_utc: Optional[datetime] = None, symbols=None,
                            checked: Optional[int] = None) -> str:
    """Message sent after a scan that produced no new setup alert ("bot is alive" notice)."""
    now_utc = now_utc or datetime.now(timezone.utc)
    syms = list(symbols) if symbols is not None else list(SYMBOLS)
    n = int(checked) if checked is not None else len(syms)
    t_txt, d_txt = lagos_time(now_utc)
    return (
        "💤 <b>NO SETUP FORMED</b>\n"
        f"Time: <b>{t_txt}</b> (Lagos, UTC+1)\n"
        f"Date: <b>{d_txt}</b>\n"
        f"Scanned <b>{n}</b> symbols — no valid SMC setup formed on this scan."
    )


def build_test_message(now_utc: Optional[datetime] = None, symbols=None) -> str:
    now_utc = now_utc or datetime.now(timezone.utc)
    syms = list(symbols) if symbols is not None else list(SYMBOLS)
    t_txt, d_txt = lagos_time(now_utc)
    return (
        "🤖 <b>SMC 15m bot connected</b>\n"
        f"Time: <b>{t_txt}</b> (Lagos, UTC+1)\n"
        f"Date: <b>{d_txt}</b>\n"
        f"Monitoring {len(syms)} symbols: " + ", ".join(s.code for s in syms)
    )

