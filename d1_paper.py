#!/usr/bin/env python3
"""D1-시장체온 (d1-market-temp) paper trader. Virtual only: no orders, no API keys, no account.

Commands
  python3 d1_paper.py --daily      # 00:05 UTC (09:05 KST): close the day, judge regime, fill today's open, daily report
  python3 d1_paper.py --hourly     # every hour at :05: same catch-up, then 1h stop/trail checks and a short status
  python3 d1_paper.py --backtest 2024-01-01   # sanity backtest from that date to now (touches no state)
  python3 d1_paper.py --reset      # delete state and logs, start again at START_EQUITY
Both live modes are idempotent: running them twice in the same hour changes nothing.
Lines starting with "ALERT:" mark major events. Exit code 2 = data fetch failed (state untouched).

Data: DATA_SOURCE=bybit (default): Bybit v5 public endpoints, daily and 1h klines and funding.
      DATA_SOURCE=okx: OKX USDT swaps (UTC daily bars), OKX funding for about the last 3 months and
      Binance's public monthly funding archive before that. GitHub's US runners can't reach Bybit.
Files (next to this script): state.json, daily_log.csv, hourly_log.csv

Rules (REPORT_N4, with REPORT_N6's 1.5x per-coin cap)
 1. Judged on completed daily candles (00:00 UTC close). Breadth = share of 12 coins with close > EMA50.
    Up   = breadth > 60% and BTC close > EMA50 and BTC EMA50 > EMA50 five days earlier.
    Down = breadth < 40% and BTC close < EMA50 and BTC EMA50 < EMA50 five days earlier.
    If BTC closes on the other side of EMA20 from the position, exit all and stay flat until a new signal.
 2. Up: long BTC ETH BNB XRP SOL. Down: short all five. Fill at the next daily open.
 3. Stop = entry -/+ 1.5 x ATR14. Notional = equity x 4% / (1.5 x ATR%), cap 1.5x per coin, 5x total.
 4. Trail: once open profit > 3 x stop distance, stop = best price -/+ 2 x stop distance, never loosened.
 5. A stopped coin does not re-enter until the regime direction changes.
 Costs: 11bp fee + 3bp slippage per side; funding from Bybit funding history, charged at each daily close.

Interpretations (not spelled out in the report, chosen here):
 - "New signal" after an EMA20 exit = the regime is (still or again) in a direction AND BTC closes on
   that direction's side of EMA20. A regime of the opposite direction flips the book at the next open.
 - A neutral regime (40-60%) keeps open positions; only stops and the EMA20 rule close them.
 - Stops: live modes check every completed 1h candle; the backtest (and live, if 1h data is missing)
   uses the day's high/low. Within one bar the stop that stood at the bar's open is checked first,
   then the best price and trail are updated with that bar's extreme (conservative). Gaps fill at the open.
 - ATR14 is Wilder's; EMAs use adjust=False. Sizing uses equity marked at the signal close.
"""
import argparse, csv, io, json, os, sys, time, urllib.parse, urllib.request, zipfile

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state.json")
LOG = os.path.join(HERE, "daily_log.csv")
HLOG = os.path.join(HERE, "hourly_log.csv")
DASH = os.path.join(HERE, "dashboard.json")
BASE = "https://api.bybit.com"
OKX = "https://www.okx.com"
BINANCE_ARCHIVE = "https://data.binance.vision/data/futures/um/monthly/fundingRate"
# bybit: Bybit v5 (blocked from US servers such as GitHub Actions); okx: OKX USDT swaps, UTC-aligned bars
SOURCE = os.environ.get("DATA_SOURCE", "bybit").lower()

UNIVERSE = ["BTC", "ETH", "BNB", "XRP", "SOL", "DOGE", "ADA", "LINK", "AVAX", "LTC", "DOT", "BCH"]
TRADE = ["BTC", "ETH", "BNB", "XRP", "SOL"]
START_EQUITY = 10_000.0
RISK = 0.04
STOP_ATR = 1.5
TRAIL_TRIGGER = 3.0
TRAIL_DIST = 2.0
CAP_COIN = float(os.environ.get("D1_CAP_COIN", "1.5"))  # REPORT_N6 1.5; REPORT_N4 had 2.5 (env override for comparison runs)
CAP_TOTAL = 5.0
FEE = 0.0011
SLIP = 0.0003
UP_TH, DN_TH = 0.60, 0.40
DAY_DROP_ALERT = -0.10
DD_LEVELS = (-0.20, -0.30, -0.40)
DAY = pd.Timedelta(days=1)
HOUR = pd.Timedelta(hours=1)
NOW = None  # set in main; overridable for tests


class DataError(Exception):
    pass


# ---------------------------------------------------------------- data
def _get(path, params, retries=4):
    url = BASE + path + "?" + urllib.parse.urlencode(params)
    last = None
    for i in range(retries):
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                d = json.loads(r.read())
            if d.get("retCode") == 0:
                return d["result"]
            last = f"Bybit error {d.get('retCode')}: {d.get('retMsg')}"
        except Exception as e:  # network or proxy refusal
            last = repr(e)
        time.sleep(1.5 * (i + 1))
    raise DataError(f"{BASE}{path} {params.get('symbol', '')}: {last}")


def klines_bybit(sym, start, interval="D"):
    start_ms = int(pd.Timestamp(start).timestamp() * 1000)
    end_ms = int(NOW.timestamp() * 1000)
    rows = []
    while end_ms > start_ms:
        lst = _get("/v5/market/kline", dict(category="linear", symbol=sym + "USDT", interval=interval,
                                            start=start_ms, end=end_ms, limit=1000)).get("list", [])
        if not lst:
            break
        rows += lst
        oldest = int(lst[-1][0])
        if oldest <= start_ms or len(lst) < 1000:
            break
        end_ms = oldest - 1
        time.sleep(0.1)
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume", "turnover"]).astype(float)
    df = df.drop_duplicates("ts").sort_values("ts")
    df.index = pd.to_datetime(df["ts"].astype("int64"), unit="ms", utc=True)
    return df[["open", "high", "low", "close"]]


def funding_bybit(sym, start):
    start_ms = int(pd.Timestamp(start).timestamp() * 1000)
    end_ms = int(NOW.timestamp() * 1000)
    rows = []
    while True:
        lst = _get("/v5/market/funding/history", dict(category="linear", symbol=sym + "USDT",
                                                      endTime=end_ms, limit=200)).get("list", [])
        if not lst:
            break
        rows += lst
        oldest = int(lst[-1]["fundingRateTimestamp"])
        if oldest <= start_ms or len(lst) < 200:
            break
        end_ms = oldest - 1
        time.sleep(0.1)
    if not rows:
        return pd.Series(dtype=float)
    df = pd.DataFrame(rows)
    t = pd.to_datetime(df["fundingRateTimestamp"].astype("int64"), unit="ms", utc=True)
    s = pd.Series(df["fundingRate"].astype(float).values, index=t).sort_index()
    s = s[~s.index.duplicated()]
    # a stamp at 00:00 settles the day that just ended
    return s.groupby((s.index - pd.Timedelta(milliseconds=1)).floor("D")).sum()


def _get_okx(path, params, retries=4):
    url = OKX + path + "?" + urllib.parse.urlencode(params)
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "d1-paper/1.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                d = json.loads(r.read())
            if d.get("code") == "0":
                return d["data"]
            last = f"OKX error {d.get('code')}: {d.get('msg')}"
        except Exception as e:
            last = repr(e)
        time.sleep(1.5 * (i + 1))
    raise DataError(f"{OKX}{path} {params.get('instId', '')}: {last}")


def klines_okx(sym, start, interval="D"):
    bar = {"D": "1Dutc", "60": "1H"}[interval]
    inst = sym + "-USDT-SWAP"
    start_ms = int(pd.Timestamp(start).timestamp() * 1000)
    rows = _get_okx("/api/v5/market/candles", dict(instId=inst, bar=bar, limit=300))
    while rows and int(rows[-1][0]) > start_ms:
        more = _get_okx("/api/v5/market/history-candles", dict(instId=inst, bar=bar, after=rows[-1][0], limit=100))
        if not more:
            break
        rows += more
        time.sleep(0.12)
    df = pd.DataFrame([r[:5] for r in rows], columns=["ts", "open", "high", "low", "close"]).astype(float)
    df = df.drop_duplicates("ts").sort_values("ts")
    df = df[df["ts"] >= start_ms]
    df.index = pd.to_datetime(df["ts"].astype("int64"), unit="ms", utc=True)
    return df[["open", "high", "low", "close"]]


def _binance_funding(sym, start, end):
    """Monthly funding archive from data.binance.vision, used where OKX history (about 3 months) ends."""
    out = []
    for mth in pd.period_range(pd.Timestamp(start).tz_localize(None), pd.Timestamp(end).tz_localize(None), freq="M"):
        url = f"{BINANCE_ARCHIVE}/{sym}USDT/{sym}USDT-fundingRate-{mth}.zip"
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                z = zipfile.ZipFile(io.BytesIO(r.read()))
            df = pd.read_csv(z.open(z.namelist()[0]))
        except Exception:
            continue  # month not published yet
        t = pd.to_datetime(df["calc_time"].astype("int64"), unit="ms", utc=True)
        out.append(pd.Series(df["last_funding_rate"].astype(float).values, index=t))
    return pd.concat(out) if out else pd.Series(dtype=float)


def funding_okx(sym, start):
    inst = sym + "-USDT-SWAP"
    start_ms = int(pd.Timestamp(start).timestamp() * 1000)
    rows, after = [], None
    while True:
        p = dict(instId=inst, limit=100)
        if after:
            p["after"] = after
        lst = _get_okx("/api/v5/public/funding-rate-history", p)
        if not lst:
            break
        rows += lst
        after = lst[-1]["fundingTime"]
        if int(after) <= start_ms or len(lst) < 100:
            break
        time.sleep(0.12)
    s = pd.Series({pd.Timestamp(int(r["fundingTime"]), unit="ms", tz="UTC"): float(r.get("realizedRate") or r["fundingRate"])
                   for r in rows}, dtype=float).sort_index()
    first = s.index[0] if len(s) else NOW
    if pd.Timestamp(start) < first - pd.Timedelta(days=1):
        old = _binance_funding(sym, start, first)
        s = pd.concat([old[old.index < first], s]).sort_index()
    s = s[~s.index.duplicated()]
    s = s[s.index >= pd.Timestamp(start)]
    if s.empty:
        return s
    return s.groupby((s.index - pd.Timedelta(milliseconds=1)).floor("D")).sum()


def klines(sym, start, interval="D"):
    return klines_okx(sym, start, interval) if SOURCE == "okx" else klines_bybit(sym, start, interval)


def funding(sym, start):
    return funding_okx(sym, start) if SOURCE == "okx" else funding_bybit(sym, start)


def load_market(start, fund_start=None, hourly_start=None):
    bars = {c: klines(c, start) for c in UNIVERSE}
    idx = sorted(set().union(*[b.index for b in bars.values()]))
    m = {k: pd.DataFrame({c: bars[c][k] for c in UNIVERSE}).reindex(idx) for k in ("open", "high", "low", "close")}
    fund = pd.DataFrame({c: funding(c, fund_start or start) for c in TRADE}).reindex(idx).fillna(0.0)
    hourly = None
    if hourly_start is not None:
        hb = {c: klines(c, hourly_start, "60") for c in TRADE}
        hidx = sorted(set().union(*[b.index for b in hb.values()]))
        hourly = {k: pd.DataFrame({c: hb[c][k] for c in TRADE}).reindex(hidx) for k in ("open", "high", "low", "close")}
    return m, fund, hourly


# ---------------------------------------------------------------- indicators
def indicators(m):
    c, h, l = m["close"], m["high"], m["low"]
    ema50 = c.ewm(span=50, adjust=False).mean()
    btc = c["BTC"]
    ema20_btc = btc.ewm(span=20, adjust=False).mean()
    pc = c.shift()
    tr = np.maximum(h - l, np.maximum((h - pc).abs(), (l - pc).abs()))
    atr = tr.ewm(alpha=1 / 14, adjust=False).mean()
    valid = c.notna()
    above = (c > ema50) & valid
    breadth = above.sum(axis=1) / valid.sum(axis=1).replace(0, np.nan)
    e50 = ema50["BTC"]
    up = (breadth > UP_TH) & (btc > e50) & (e50 > e50.shift(5))
    dn = (breadth < DN_TH) & (btc < e50) & (e50 < e50.shift(5))
    regime = pd.Series(0, index=c.index)
    regime[up] = 1
    regime[dn] = -1
    return dict(breadth=breadth, regime=regime, ema50_btc=e50, ema20_btc=ema20_btc, atr=atr)


# ---------------------------------------------------------------- engine
REG_NAME = {1: "up", -1: "down", 0: "neutral", None: "-"}


def new_state():
    return dict(version=2, start_equity=START_EQUITY, cash=START_EQUITY, equity=START_EQUITY,
                peak=START_EQUITY, dd_alerted=[], day_drop_alerted=None,
                book_dir=0, signal_dir=0, stopped=[], positions={}, pending=None,
                last_closed=None, last_open_filled=None, last_hour=None, last_hour_run=None,
                regime=None, breadth=None, trades=[])


def equity_at(st, px):
    return st["cash"] + sum(p["qty"] * px[s] for s, p in st["positions"].items())


def _close(st, sym, px, when, reason, alerts):
    p = st["positions"].pop(sym)
    cost = abs(p["qty"]) * px * FEE
    st["cash"] += p["qty"] * px - cost
    pnl = p["qty"] * (px - p["entry"]) - cost - p["entry_cost"] - p.get("funding", 0.0)
    st["trades"].append(dict(time=when, sym=sym, side=p["side"], action="exit", reason=reason,
                             entry=p["entry"], exit=round(px, 6), qty=p["qty"], pnl=round(pnl, 2)))
    alerts.append(f"{sym} {p['side']} closed ({reason}) at {px:.6g}, PnL {pnl:+,.2f} USDT")


def fill_open(st, day, o, alerts):
    """Execute pending orders at the open of `day`."""
    pend = st.get("pending")
    if not pend or st.get("last_open_filled") == day:
        return
    for sym in list(st["positions"]):
        if sym in pend["close"]:
            q = st["positions"][sym]["qty"]
            _close(st, sym, o[sym] * (1 - SLIP * np.sign(q)), day, pend["reason"], alerts)
    for sym, spec in pend["open"].items():
        if pd.isna(o[sym]):
            continue
        side = spec["side"]
        px = o[sym] * (1 + SLIP * side)
        qty = side * spec["notional"] / px
        cost = abs(qty) * px * FEE
        st["cash"] -= qty * px + cost
        sd = spec["stop_dist"]
        name = "long" if side > 0 else "short"
        st["positions"][sym] = dict(side=name, qty=qty, entry=round(px, 6), entry_date=day, stop_dist=sd,
                                    stop=px - side * sd, best=px, notional=round(spec["notional"], 2),
                                    lev=spec["lev"], entry_cost=cost, funding=0.0)
        st["trades"].append(dict(time=day, sym=sym, side=name, action="entry", reason=pend["reason"],
                                 entry=round(px, 6), stop=round(px - side * sd, 6),
                                 notional=round(spec["notional"], 2), lev=spec["lev"]))
        alerts.append(f"{sym} {name} opened at {px:.6g}, stop {px - side * sd:.6g}, "
                      f"notional {spec['notional']:,.0f} ({spec['lev']:.2f}x)")
    st["pending"] = None
    st["last_open_filled"] = day


def check_bar(st, when, o, h, l, alerts):
    """Stops and trails for one bar (1h or 1d) for every open position."""
    for sym in list(st["positions"]):
        if pd.isna(h.get(sym, np.nan)):
            continue
        p = st["positions"][sym]
        side = 1 if p["qty"] > 0 else -1
        stop = p["stop"]
        kind = "trail" if side * (stop - p["entry"]) > 0 else "stop"
        if side > 0 and l[sym] <= stop:
            _close(st, sym, min(o[sym], stop) * (1 - SLIP), when, kind, alerts)
            st["stopped"].append(sym)
            continue
        if side < 0 and h[sym] >= stop:
            _close(st, sym, max(o[sym], stop) * (1 + SLIP), when, kind, alerts)
            st["stopped"].append(sym)
            continue
        p["best"] = max(p["best"], h[sym]) if side > 0 else min(p["best"], l[sym])
        sd = p["stop_dist"]
        if side * (p["best"] - p["entry"]) > TRAIL_TRIGGER * sd:
            trail = p["best"] - side * TRAIL_DIST * sd
            new = max(stop, trail) if side > 0 else min(stop, trail)
            if new != stop:
                p["stop"] = new
                alerts.append(f"{sym} trail stop raised to {new:.6g} (was {stop:.6g})")


def hourly_checks(st, hourly, t0, t1, alerts):
    """Check completed 1h bars with open time in [t0, t1) after last_hour. Returns True if covered."""
    if hourly is None:
        return False
    hidx = hourly["close"].index
    sel = hidx[(hidx >= t0) & (hidx < t1)]
    if st["last_hour"]:
        sel = sel[sel > pd.Timestamp(st["last_hour"])]
    expected = int((t1 - max(t0, pd.Timestamp(st["last_hour"]) + HOUR if st["last_hour"] else t0)) / HOUR)
    if expected > 0 and len(sel) < expected:
        return False  # gap in hourly data: caller falls back to daily high/low
    for ht in sel:
        check_bar(st, ht.strftime("%Y-%m-%d %H:%M"), hourly["open"].loc[ht], hourly["high"].loc[ht],
                  hourly["low"].loc[ht], alerts)
        st["last_hour"] = ht.isoformat()
    return True


def decide(st, day, ind, c, eq, alerts):
    """At the close of `day`, set orders for the next open."""
    reg = int(ind["regime"].loc[day])
    btc, e20 = c["BTC"], ind["ema20_btc"].loc[day]
    side_ok = {1: btc > e20, -1: btc < e20}
    if st["regime"] is not None and reg != st["regime"]:
        alerts.append(f"regime changed {REG_NAME[st['regime']]} -> {REG_NAME[reg]} "
                      f"(breadth {ind['breadth'].loc[day] * 100:.0f}%)")
    st["regime"], st["breadth"] = reg, round(float(ind["breadth"].loc[day]), 4)
    book = st["book_dir"]
    if reg != 0 and reg != st["signal_dir"]:
        st["signal_dir"] = reg
        st["stopped"] = []
    target, reason = book, None
    if book != 0 and not side_ok[book]:
        target, reason = 0, "ema20_exit"
    if reg != 0 and reg != book and side_ok[reg]:
        target, reason = reg, "flip" if book != 0 else "signal"
    close = list(st["positions"]) if target != book else []
    opens = {}
    if target != 0 and target != book:
        atr = ind["atr"].loc[day]
        raw = {}
        for s in TRADE:
            if s in st["stopped"] or pd.isna(c[s]) or pd.isna(atr[s]):
                continue
            raw[s] = min(eq * RISK / (STOP_ATR * atr[s] / c[s]), CAP_COIN * eq)
        tot = sum(raw.values())
        k = min(1.0, CAP_TOTAL * eq / tot) if tot > 0 else 1.0
        for s, n in raw.items():
            opens[s] = dict(side=target, notional=n * k, lev=round(n * k / eq, 3), stop_dist=STOP_ATR * atr[s])
    if reason == "ema20_exit":
        alerts.append(f"BTC closed {'below' if book > 0 else 'above'} EMA20: exit all at next open, then flat")
    elif reason:
        alerts.append(f"new {REG_NAME[target]} signal: {'flip, ' if reason == 'flip' else ''}"
                      f"{'long' if target > 0 else 'short'} {', '.join(opens) or 'nothing'} at next open")
    st["book_dir"] = target
    st["pending"] = dict(close=close, open=opens, reason=reason, decided=day) if (close or opens) else None
    return reg, reason


def risk_alerts(st, eq, ref_eq, day_key, alerts):
    if ref_eq and eq / ref_eq - 1 <= DAY_DROP_ALERT and st.get("day_drop_alerted") != day_key:
        alerts.append(f"equity down {(eq / ref_eq - 1) * 100:.1f}% since the last daily close")
        st["day_drop_alerted"] = day_key
    if eq > st["peak"]:
        st["peak"], st["dd_alerted"] = eq, []
    dd = eq / st["peak"] - 1
    for lv in DD_LEVELS:
        if dd <= lv and lv not in st["dd_alerted"]:
            alerts.append(f"drawdown {dd * 100:.1f}% from peak {st['peak']:,.0f} (past {lv * 100:.0f}%)")
            st["dd_alerted"].append(lv)


def step(st, m, fund, ind, hourly=None, log_rows=None, alerts=None, now=None):
    """Process everything not yet processed. Idempotent via last_closed / last_open_filled / last_hour."""
    alerts = [] if alerts is None else alerts
    now = now or NOW
    for t in m["close"].index:
        day = t.strftime("%Y-%m-%d")
        if st["last_closed"] is not None and day <= st["last_closed"]:
            continue
        o, h, l, c = (m[k].loc[t] for k in ("open", "high", "low", "close"))
        fill_open(st, day, o, alerts)
        if t + DAY > now:  # today's candle, still open
            hourly_checks(st, hourly, t, now.floor("h"), alerts)
            break
        prev_eq = st["equity"]
        if not hourly_checks(st, hourly, t, t + DAY, alerts):
            check_bar(st, day, o, h, l, alerts)
            st["last_hour"] = (t + DAY - HOUR).isoformat() if hourly is not None else st["last_hour"]
        for sym, p in st["positions"].items():
            fp = p["qty"] * c[sym] * fund.loc[t].get(sym, 0.0)
            st["cash"] -= fp
            p["funding"] = p.get("funding", 0.0) + fp
        eq = equity_at(st, c)
        risk_alerts(st, eq, prev_eq, day, alerts)
        reg, reason = decide(st, day, ind, c, eq, alerts)
        st["equity"] = round(eq, 2)
        st["last_closed"] = day
        if log_rows is not None:
            gross = sum(abs(p["qty"]) * c[s] for s, p in st["positions"].items())
            log_rows.append(dict(date=day, regime=REG_NAME[reg], breadth=round(float(ind["breadth"].loc[t]) * 100, 1),
                                 btc_close=round(c["BTC"], 2), btc_ema20=round(ind["ema20_btc"].loc[t], 2),
                                 btc_ema50=round(ind["ema50_btc"].loc[t], 2), equity=round(eq, 2),
                                 day_pnl_pct=round((eq / prev_eq - 1) * 100, 3) if prev_eq else 0,
                                 drawdown_pct=round((eq / st["peak"] - 1) * 100, 2),
                                 open_positions=len(st["positions"]), gross_lev=round(gross / eq, 3) if eq else 0,
                                 next_open_action=reason or ""))
    return st


# ---------------------------------------------------------------- live run
def save(st):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(st, fh, indent=1, default=float)
    os.replace(tmp, STATE)


def append_csv(path, rows):
    if not rows:
        return
    new = not os.path.exists(path)
    with open(path, "a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        if new:
            w.writeheader()
        w.writerows(rows)


def cmd_live(mode):
    st = json.load(open(STATE)) if os.path.exists(STATE) else new_state()
    hour_key = NOW.floor("h").isoformat()
    first = st["last_closed"] is None
    today0 = NOW.floor("D")
    if first:
        st["last_closed"] = (today0 - 2 * DAY).strftime("%Y-%m-%d")  # judge yesterday's close first
        st["last_open_filled"] = st["last_closed"]
        st["last_hour"] = (today0 - HOUR).isoformat()
    since = pd.Timestamp(st["last_closed"], tz="UTC")
    hstart = min(pd.Timestamp(st["last_hour"]) if st["last_hour"] else since, since + DAY)
    try:
        m, fund, hourly = load_market(today0 - pd.Timedelta(days=400), fund_start=since,
                                      hourly_start=max(hstart, NOW - pd.Timedelta(days=40)))
    except DataError as e:
        print(f"ALERT: data fetch failed, nothing changed: {e}")
        sys.exit(2)
    ind = indicators(m)
    alerts, rows = [], []
    before_closed = st["last_closed"]
    step(st, m, fund, ind, hourly, rows, alerts)
    px = hourly["close"].iloc[-1] if hourly is not None and len(hourly["close"]) else m["close"].iloc[-1]
    px = px.fillna(m["close"].iloc[-1][TRADE])
    eq_now = equity_at(st, px)
    risk_alerts(st, eq_now, st["equity"], st["last_closed"], alerts)
    ran_this_hour = st.get("last_hour_run") == hour_key
    st["last_hour_run"] = hour_key
    append_csv(LOG, rows)
    if not ran_this_hour:
        append_csv(HLOG, [dict(time=NOW.strftime("%Y-%m-%d %H:%M"), equity=round(eq_now, 2),
                           day_pnl_pct=round((eq_now / st["equity"] - 1) * 100, 3),
                           drawdown_pct=round((eq_now / st["peak"] - 1) * 100, 2),
                           open_positions=len(st["positions"]), alerts=len(alerts))])
    stamp = NOW.strftime("%Y-%m-%d %H:%M")
    st.setdefault("alerts", []).extend(dict(time=stamp, text=a) for a in alerts)
    st["alerts"] = st["alerts"][-100:]
    save(st)
    write_dashboard(st, ind, eq_now, px)
    for a in alerts:
        print("ALERT:", a)
    if mode == "daily" or st["last_closed"] != before_closed:
        daily_report(st, m, ind, eq_now, px)
    else:
        hourly_report(st, eq_now, px)


def _pos_lines(st, px):
    out = []
    for s, p in st["positions"].items():
        side = 1 if p["qty"] > 0 else -1
        upnl = p["qty"] * (px[s] - p["entry"])
        dist = side * (px[s] - p["stop"]) / px[s] * 100
        out.append(f"  {s:4s} {p['side']:5s} entry {p['entry']:<10.6g} now {px[s]:<10.6g} "
                   f"uPnL {upnl:+9,.2f} ({side * (px[s] / p['entry'] - 1) * 100:+.1f}%)  "
                   f"stop {p['stop']:<10.6g} ({dist:.1f}% away)  {p['notional']:,.0f} USDT {p['lev']:.2f}x")
    return out


def hourly_report(st, eq, px):
    print(f"[hourly {NOW:%Y-%m-%d %H:%M} UTC] equity {eq:,.2f} USDT  day {(eq / st['equity'] - 1) * 100:+.2f}%  "
          f"total {(eq / st['start_equity'] - 1) * 100:+.2f}%  DD {(eq / st['peak'] - 1) * 100:.1f}%  "
          f"regime {REG_NAME[st['regime']]}")
    print("\n".join(_pos_lines(st, px)) or "  no open positions")


def daily_report(st, m, ind, eq, px):
    d = st["last_closed"]
    print(f"[daily {NOW:%Y-%m-%d %H:%M} UTC] judged close of {d}")
    print(f"regime {REG_NAME[st['regime']]}  breadth {st['breadth'] * 100:.1f}% (12 coins above EMA50)  "
          f"BTC {m['close']['BTC'].loc[d]:,.1f} vs EMA20 {ind['ema20_btc'].loc[d]:,.1f} / "
          f"EMA50 {ind['ema50_btc'].loc[d]:,.1f}")
    print(f"equity {eq:,.2f} USDT  total {(eq / st['start_equity'] - 1) * 100:+.2f}%  "
          f"peak {st['peak']:,.0f}  DD {(eq / st['peak'] - 1) * 100:.1f}%")
    print("\n".join(_pos_lines(st, px)) or "  no open positions")
    if st["pending"]:
        print("pending for next open:", st["pending"]["reason"])
    if st["stopped"]:
        print("blocked until the regime direction changes:", ", ".join(st["stopped"]))


def write_dashboard(st, ind, eq, px):
    daily = pd.read_csv(LOG) if os.path.exists(LOG) else pd.DataFrame()
    hourly = pd.read_csv(HLOG) if os.path.exists(HLOG) else pd.DataFrame()
    monthly = []
    if len(daily):
        e = pd.Series(daily["equity"].values, index=pd.to_datetime(daily["date"]))
        e = pd.concat([pd.Series({e.index[0] - DAY: st["start_equity"]}), e])
        me = e.resample("ME").last()
        monthly = [dict(month=t.strftime("%Y-%m"), return_pct=round(r * 100, 2))
                   for t, r in me.pct_change().dropna().items()]
    positions = []
    for s, p in st["positions"].items():
        side = 1 if p["qty"] > 0 else -1
        positions.append(dict(sym=s, side=p["side"], entry=p["entry"], entry_date=p["entry_date"],
                              price=round(float(px[s]), 6), stop=round(p["stop"], 6),
                              stop_distance_pct=round(side * (px[s] - p["stop"]) / px[s] * 100, 2),
                              notional=p["notional"], leverage=p["lev"],
                              upnl=round(float(p["qty"] * (px[s] - p["entry"])), 2),
                              upnl_pct=round(float(side * (px[s] / p["entry"] - 1) * 100), 2)))
    d = dict(strategy="D1-시장체온 (d1-market-temp)", mode="paper", data_source=SOURCE, updated_utc=NOW.strftime("%Y-%m-%d %H:%M"),
             start_equity=st["start_equity"], equity=round(eq, 2),
             total_return_pct=round((eq / st["start_equity"] - 1) * 100, 2),
             day_pnl_pct=round((eq / st["equity"] - 1) * 100, 2), peak=round(st["peak"], 2),
             drawdown_pct=round((eq / st["peak"] - 1) * 100, 2),
             regime=REG_NAME[st["regime"]], breadth_pct=round((st["breadth"] or 0) * 100, 1),
             book=REG_NAME[st["book_dir"]], last_daily_close=st["last_closed"],
             positions=positions, pending=st["pending"], blocked=st["stopped"],
             equity_daily=daily[["date", "equity"]].to_dict("records") if len(daily) else [],
             equity_hourly=hourly[["time", "equity"]].tail(24 * 14).to_dict("records") if len(hourly) else [],
             daily_log=daily.tail(60).to_dict("records") if len(daily) else [],
             monthly=monthly, trades=st["trades"][-50:], alerts=st.get("alerts", [])[-50:],
             settings=dict(risk=RISK, stop_atr=STOP_ATR, cap_coin=CAP_COIN, cap_total=CAP_TOTAL,
                           fee_bp=FEE * 1e4, slip_bp=SLIP * 1e4, universe=UNIVERSE, traded=TRADE))
    tmp = DASH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(d, fh, indent=1, ensure_ascii=False, default=float)
    os.replace(tmp, DASH)


# ---------------------------------------------------------------- backtest
def cmd_backtest(start):
    s0 = pd.Timestamp(start, tz="UTC")
    try:
        m, fund, _ = load_market(s0 - pd.Timedelta(days=120))
    except DataError as e:
        print(f"ALERT: data fetch failed: {e}")
        sys.exit(2)
    return backtest(m, fund, s0)


def backtest(m, fund, s0, quiet=False):
    ind = indicators(m)
    st = new_state()
    st["last_closed"] = (s0 - DAY).strftime("%Y-%m-%d")
    st["last_open_filled"] = st["last_closed"]
    rows = []
    step(st, m, fund, ind, None, rows, [])
    e = pd.Series({pd.Timestamp(r["date"]): r["equity"] for r in rows})
    me = pd.concat([pd.Series({e.index[0] - DAY: START_EQUITY}), e]).resample("ME").last()
    mr = me.pct_change().dropna()
    dd = (e / e.cummax() - 1).min()
    n_exit = sum(1 for t in st["trades"] if t["action"] == "exit")
    if not quiet:
        print(f"Backtest {s0:%Y-%m-%d} .. {e.index[-1]:%Y-%m-%d}: final {e.iloc[-1]:,.0f} USDT "
              f"({e.iloc[-1] / START_EQUITY:.2f}x), daily-bar stops")
        print(f"monthly mean {mr.mean() * 100:+.1f}%  median {mr.median() * 100:+.1f}%  geo "
              f"{((e.iloc[-1] / START_EQUITY) ** (1 / len(mr)) - 1) * 100:+.1f}%  MDD {dd * 100:.1f}%  "
              f"months {len(mr)}  closed trades {n_exit}")
        print((mr * 100).round(1).to_string())
    return mr, e, st


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--daily", action="store_true")
    g.add_argument("--hourly", action="store_true")
    g.add_argument("--backtest", metavar="START")
    g.add_argument("--reset", action="store_true")
    a = ap.parse_args()
    NOW = pd.Timestamp.now(tz="UTC")
    if a.reset:
        for p in (STATE, LOG, HLOG):
            if os.path.exists(p):
                os.remove(p)
        print("state and logs removed")
    elif a.backtest:
        cmd_backtest(a.backtest)
    else:
        cmd_live("hourly" if a.hourly else "daily")
