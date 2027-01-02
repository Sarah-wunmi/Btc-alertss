"""Strategy rules and backtester for BTC/USD and EUR/USD on 3-minute candles."""
import glob
import numpy as np
import pandas as pd

TF = 3
NAIRA_PER_USD = 1395.0        # your Exness rate
START_NAIRA = 30_000.0
STOCH_WINDOW = 1              # candles between the 20/80 touch and everything agreeing
LOT_AFTER_FALL = None         # after reaching 90,000 and falling below: 0.01 or 0.02 (your choice)
MARKETS = {  # units for 0.01 lot, commission and slippage per side (estimates)
    "BTCUSD": dict(units=0.01, commission=0.001, slippage=0.0002, digits=0),
    "EURUSD": dict(units=1000, commission=0.00003, slippage=0.00004, digits=5),
}
# Sessions in UTC minutes of the day. Lagos is UTC+1.
SESSIONS = {"night": (22 * 60 + 45, 1 * 60), "morning": (7 * 60, 11 * 60)}  # 23:45-02:00, 08:00-12:00


def session_of(ts):
    """(name, id) of the session a UTC timestamp falls in, else None."""
    m = (ts % 86400) // 60
    a, b = SESSIONS["morning"]
    if a <= m < b:
        return "morning", f"{ts // 86400}m"
    a, b = SESSIONS["night"]
    if m >= a:
        return "night", f"{ts // 86400}n"
    if m < b:
        return "night", f"{ts // 86400 - 1}n"
    return None


def candles(m1, tf):
    g = m1.groupby(m1.timestamp // (tf * 60) * (tf * 60))
    return g.agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"))


def supertrend(c, period=12, mult=2.0):
    pc = c.close.shift()
    tr = pd.concat([c.high - c.low, (c.high - pc).abs(), (c.low - pc).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean().to_numpy()
    src, close = c.low.to_numpy(), c.close.to_numpy()
    n = len(c)
    line, trend = np.full(n, np.nan), np.zeros(n, int)
    up = dn = np.nan
    t = 1
    for i in range(n):
        if np.isnan(atr[i]):
            continue
        nu, nd = src[i] - mult * atr[i], src[i] + mult * atr[i]
        pu, pd_ = (nu if np.isnan(up) else up), (nd if np.isnan(dn) else dn)
        up = max(nu, pu) if i and close[i - 1] > pu else nu
        dn = min(nd, pd_) if i and close[i - 1] < pd_ else nd
        if t == -1 and close[i] > pd_:
            t = 1
        elif t == 1 and close[i] < pu:
            t = -1
        trend[i], line[i] = t, up if t == 1 else dn
    return trend, line


def swings(m1, tf):
    """Swing highs/lows on a higher timeframe. A swing needs 2 candles on each side,
    so it only becomes known when the 2nd candle after it has closed."""
    c = candles(m1, tf)
    out = {}
    for name, col, roll in (("hi", c.high, c.high.rolling(5).max()), ("lo", c.low, c.low.rolling(5).min())):
        s = col.shift(2).where(col.shift(2) == roll).dropna()
        d = pd.DataFrame({name: s, name + "_prev": s.shift()})
        d["known"] = d.index.to_numpy() + tf * 60
        out[name] = d
    return out


def table(m1):
    """One row per 3-minute candle with every condition. Uses only closed candles."""
    c = candles(m1, TF)
    ema = c.high.ewm(span=200, adjust=False, min_periods=200).mean()
    lo, hi = c.low.rolling(16).min(), c.high.rolling(16).max()
    k = (100 * (c.close - lo) / (hi - lo).replace(0, np.nan)).rolling(3).mean()
    trend, line = supertrend(c)
    t = pd.DataFrame({"close": c.close, "ema": ema, "k": k, "st": trend, "stop": line})
    buy = (t.close > ema) & (t.st == 1) & ((k.shift().rolling(STOCH_WINDOW).min() <= 20)) & (k >= 30) & (k > k.shift())
    sell = (t.close < ema) & (t.st == -1) & ((k.shift().rolling(STOCH_WINDOW).max() >= 80)) & (k <= 70) & (k < k.shift())
    raw = pd.Series(np.where(buy, 1, np.where(sell, -1, 0)), index=t.index)
    t["side"] = raw.where(raw != raw.shift(), 0)          # only the first candle where all agree

    close_time = pd.DataFrame({"known": t.index.to_numpy() + TF * 60})
    res, sup = {}, {}
    for tf in (60, 120, 240):
        sw = swings(m1, tf)
        h = pd.merge_asof(close_time, sw["hi"], on="known")
        l = pd.merge_asof(close_time, sw["lo"], on="known")
        res[tf], sup[tf] = h.hi.to_numpy(), l.lo.to_numpy()
        if tf == 60:                                      # 1H market structure
            up = (h.hi > h.hi_prev) & (l.lo > l.lo_prev)  # higher high and higher low
            down = (h.hi < h.hi_prev) & (l.lo < l.lo_prev)
            t["htf"] = np.where(up, 1, np.where(down, -1, 0))
    price, target = t.close.to_numpy(), 2 * t.close.to_numpy() - t.stop.to_numpy()
    blocked = np.zeros(len(t), bool)
    for tf in res:   # a level between entry and target is in the way
        blocked |= (t.side.to_numpy() == 1) & (res[tf] > price) & (res[tf] < target)
        blocked |= (t.side.to_numpy() == -1) & (sup[tf] < price) & (sup[tf] > target)
    t["clear"] = ~blocked
    side = t.side.to_numpy()
    room = np.full(len(t), np.inf)    # distance from target to the next level, in units of risk
    for tf in res:
        for values, want in ((res[tf], 1), (sup[tf], -1)):
            gap = (values - target) * want / np.abs(price - t.stop.to_numpy())
            room = np.where((side == want) & (gap >= 0), np.minimum(room, gap), room)
    t["room"] = room
    return t


def allowed(row, price):
    """1H trend agrees and no 1H/2H/4H level sits before the target."""
    return bool(row.htf == row.side and row.clear and (price - row.stop) * row.side > 0)


def lot_for(state):
    """0.01 until the money triples, then 0.02. None = you still have to choose."""
    if state["balance"] >= 3 * START_NAIRA:
        state["tripled"] = True
        return 0.02
    return LOT_AFTER_FALL if state.get("tripled") else 0.01


def exit_fill(side, stop, target, o, h, l):
    """Stop is checked first: if both are touched in one minute we count the loss."""
    if side == 1:
        if o <= stop: return o, "stop (gap)"
        if l <= stop: return stop, "stop"
        if l <= target < h: return target, "target"
    else:
        if o >= stop: return o, "stop (gap)"
        if h >= stop: return stop, "stop"
        if l < target <= h: return target, "target"
    return None


def pnl(market, side, entry, exit_price, lot=0.01):
    p = MARKETS[market]
    units = p["units"] * lot / 0.01
    gross = side * (exit_price - entry) * units * NAIRA_PER_USD
    cost = (p["commission"] + p["slippage"]) * (entry + exit_price) * units * NAIRA_PER_USD
    return gross, cost, gross - cost


def candidates(market, m1, t):
    """Every moment this market meets all rules during a session (before choosing between pairs)."""
    ts, o = m1.timestamp.to_numpy(), m1.open.to_numpy()
    out = []
    for row in t[t.side != 0].itertuples():
        ready = row.Index + TF * 60
        i = np.searchsorted(ts, ready)
        if i >= len(ts) or ts[i] - ready >= TF * 60:
            continue
        s = session_of(int(ts[i]))
        if s and allowed(row, o[i]):
            out.append((ready, -row.room, 0 if market == "BTCUSD" else 1, market, int(i), s, row.side, row.stop))
    return out


def simulate(data, cands, fall_back=0.01):
    """One trade per session across both pairs. Returns trades, with naira balance."""
    state = {"balance": START_NAIRA}
    trades, used, free_at = [], set(), 0
    for ready, _, _, market, i, s, side, stop in sorted(cands):
        m1 = data[market]
        ts, o, h, l = (m1[x].to_numpy() for x in ("timestamp", "open", "high", "low"))
        if s[1] in used or ts[i] < free_at:
            continue
        lot = lot_for(state) or fall_back
        entry = o[i]
        target = 2 * entry - stop
        for j in range(i, len(ts)):
            hit = exit_fill(side, stop, target, o[j], h[j], l[j])
            if hit:
                break
        else:
            continue
        gross, cost, net = pnl(market, side, entry, hit[0], lot)
        state["balance"] += net
        trades.append(dict(market=market, session=s[0], session_id=s[1], entry_time=int(ts[i]),
                           exit_time=int(ts[j]), side="BUY" if side == 1 else "SELL", lot=lot, entry=entry,
                           stop=stop, target=target, exit=hit[0], result=hit[1], gross=gross, costs=cost,
                           net=net, balance=state["balance"]))
        used.add(s[1])
        free_at = ts[j] + 60
    return pd.DataFrame(trades)


def load_btc(path):
    d = pd.read_csv(path, usecols=["timestamp", "open", "high", "low", "close", "volume"])
    return d[d.volume > 0].drop(columns="volume").reset_index(drop=True)


def load_eur(folder):
    files = sorted(glob.glob(f"{folder}/DAT_ASCII_EURUSD_M1_20[12]*.csv"))
    d = pd.concat(pd.read_csv(f, sep=";", header=None, names=["t", "open", "high", "low", "close", "v"])
                  for f in files)
    # HistData times are US Eastern Standard Time without daylight saving (UTC-5).
    when = pd.to_datetime(d.t, format="%Y%m%d %H%M%S") + pd.Timedelta(hours=5)
    d["timestamp"] = when.to_numpy().astype("datetime64[s]").astype("int64")
    return d.drop(columns=["t", "v"]).drop_duplicates("timestamp").sort_values("timestamp").reset_index(drop=True)
