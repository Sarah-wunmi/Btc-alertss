"""Paper-trading alerts for BTC/USD and EUR/USD. It CANNOT place orders."""
import csv, json, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
import pandas as pd
import backtester as bt

LAGOS = timezone(timedelta(hours=1))
STEP = bt.TF * 60
DAYS = 15                       # history needed for the 4H trend
FIELDS = ["entry_time", "pair", "session", "side", "entry", "stop", "target",
          "exit_time", "exit", "result", "lot", "net_naira", "balance_naira", "setup", "reason"]
SETUP = "EMA200 + Supertrend + Stochastic, 1H trend, clear path"
COLS = ["timestamp", "open", "high", "low", "close"]


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "btc-alerts/2.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def bitstamp(end):
    q = urllib.parse.urlencode({"step": 60, "limit": 1000, "end": end})
    data = get_json(f"https://www.bitstamp.net/api/v2/ohlc/btcusd/?{q}")["data"]["ohlc"]
    return [[int(x["timestamp"])] + [float(x[k]) for k in COLS[1:]] for x in data if float(x["volume"]) > 0]


def twelvedata(end):
    q = urllib.parse.urlencode({"symbol": "EUR/USD", "interval": "1min", "outputsize": 5000, "timezone": "UTC",
                                "end_date": datetime.fromtimestamp(end, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                                "apikey": os.environ["TWELVEDATA_KEY"].strip()})
    data = get_json(f"https://api.twelvedata.com/time_series?{q}")
    if data.get("status") != "ok":
        raise RuntimeError(data.get("message", "no data"))
    at = lambda s: int(datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
    return [[at(x["datetime"])] + [float(x[k]) for k in COLS[1:]] for x in data["values"]]


SOURCES = {"BTCUSD": bitstamp, "EURUSD": twelvedata}
cache = {}


def fetch(market, now):
    """1-minute prices including the running minute. Keeps history so later calls are small."""
    old = cache.get(market)
    first = int(now) - DAYS * 86400 if old is None else int(old.timestamp.iloc[-1]) - 600
    rows, end = [], int(now)
    for _ in range(30):
        part = SOURCES[market](end)
        if not part:
            break
        rows += part
        oldest = min(r[0] for r in part)
        if oldest <= first:
            break
        end = oldest - 60
    d = pd.DataFrame(rows, columns=COLS)
    if old is not None:
        d = pd.concat([old, d])
    d = d.drop_duplicates("timestamp", keep="last").sort_values("timestamp")
    d = d[d.timestamp >= int(now) - (DAYS + 1) * 86400].reset_index(drop=True)
    cache[market] = d
    return d


def clock(t):
    return datetime.fromtimestamp(t, LAGOS).strftime("%d %b %H:%M")


def send(text):
    body = json.dumps({"content": text}).encode()
    req = urllib.request.Request(os.environ["DISCORD_WEBHOOK_URL"].strip(), body,
                                 {"Content-Type": "application/json", "User-Agent": "btc-alerts/2.0"})
    urllib.request.urlopen(req, timeout=20).read()


def fmt(market, x):
    return f"{x:,.{bt.MARKETS[market]['digits']}f}"


def load_state():
    try:
        with open("state.json") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"open": [], "used": [], "balance": bt.START_NAIRA}


def save_state(state):
    state["used"] = state["used"][-20:]
    with open("state.json", "w") as f:
        json.dump(state, f)


def record(t):
    new = not os.path.exists("journal.csv")
    with open("journal.csv", "a", newline="") as f:
        w = csv.DictWriter(f, FIELDS)
        if new:
            w.writeheader()
        w.writerow(t)


def check_exits(state, market, m1, upto):
    """Report trades that hit stop or target in minutes that finished by 'upto'."""
    for t in [t for t in state["open"] if t["pair"] == market]:
        side = 1 if t["side"] == "BUY" else -1
        for r in m1[(m1.timestamp >= t["ts"]) & (m1.timestamp + 60 <= upto)].itertuples():
            hit = bt.exit_fill(side, t["stop"], t["target"], r.open, r.high, r.low)
            if not hit:
                continue
            net = bt.pnl(market, side, t["entry"], hit[0], t["lot"])[2]
            state["balance"] += net
            full = lambda x: datetime.fromtimestamp(x, LAGOS).strftime("%Y-%m-%d %H:%M")
            send(f"PAPER exit {market}, {clock(r.timestamp)}\nPrice {fmt(market, hit[0])} ({hit[1]})\n"
                 f"{'PROFIT' if net > 0 else 'LOSS'} after estimated costs: N{net:,.0f}\n"
                 f"Paper balance: N{state['balance']:,.0f}")
            record(dict(entry_time=full(t["ts"]), pair=market, session=t["session"], side=t["side"],
                        entry=t["entry"], stop=t["stop"], target=t["target"], exit_time=full(r.timestamp),
                        exit=hit[0], result=hit[1], lot=t["lot"], net_naira=round(net),
                        balance_naira=round(state["balance"]), setup=SETUP, reason=t["reason"]))
            state["open"].remove(t)
            save_state(state)
            break


def structure(market, m1, close_at):
    """1H market structure, for information only. It never allows or blocks a trade."""
    d = m1[m1.timestamp < close_at]
    h = bt.candles(d, 60)
    h = h[h.index + 3600 <= close_at]          # closed 1H candles only
    sw = bt.swings(d, 60)
    hi, lo = sw["hi"][sw["hi"].known <= close_at], sw["lo"][sw["lo"].known <= close_at]
    if len(h) < 2 or len(hi) < 2 or len(lo) < 2:
        return "Structure: not enough history."
    (ph, res), (pl, sup) = hi.hi.iloc[-2:], lo.lo.iloc[-2:]
    last, prev, price = h.iloc[-1], h.close.iloc[-2], d.close.iloc[-1]
    trend = 1 if res > ph and sup > pl else -1 if res < ph and sup < pl else 0
    notes = [{1: "Uptrend (HH, HL)", -1: "Downtrend (LH, LL)", 0: "Ranging / no clear trend"}[trend]]
    up, down = last.close > res >= prev, last.close < sup <= prev
    if up:
        notes.append("Breakout above resistance" + (": BOS" if trend == 1 else ": CHoCH/MSS" if trend == -1 else ""))
    if down:
        notes.append("Breakdown below support" + (": BOS" if trend == -1 else ": CHoCH/MSS" if trend == 1 else ""))
    if last.high > res >= last.close:
        notes.append("Resistance rejection")
    if last.low < sup <= last.close:
        notes.append("Support rejection")
    near = price * 0.001
    if abs(res - ph) <= price * 0.0003:
        notes.append("Equal highs (EQH)")
    if abs(sup - pl) <= price * 0.0003:
        notes.append("Equal lows (EQL)")
    if price > res and abs(price - res) <= near:
        notes.append("Retest: old resistance may now be support")
    if price < sup and abs(price - sup) <= near:
        notes.append("Retest: old support may now be resistance")
    return ("1H structure (information only): " + "; ".join(notes)
            + f"\nResistance {fmt(market, res)} (distance {fmt(market, res - price)}), "
              f"support {fmt(market, sup)} (distance {fmt(market, price - sup)})")


def candle_row(m1, close_at):
    """Conditions on the candle that closes at close_at, or None if there is no data for it."""
    t = bt.table(m1[m1.timestamp < close_at])
    if len(t) < 200 or t.index[-1] != close_at - STEP:
        return None
    return t.iloc[-1]


def signal_text(kind, market, row, when, lot):
    price = row.close
    return (f"{kind}: PAPER {'BUY' if row.side == 1 else 'SELL'} {market}, {clock(when)}\n"
            f"Entry about {fmt(market, price)}\nStop {fmt(market, row.stop)}\n"
            f"Target {fmt(market, 2 * price - row.stop)}\nLot {lot}")


def progress(m1, row, close_at):
    """(side, steps met) and the checklist message."""
    side = 1 if row.close > row.ema else -1
    k = bt.table(m1[m1.timestamp < close_at]).k.iloc[-1]
    level = 20 if side == 1 else 80
    checks = [(f"Price {'above' if side == 1 else 'below'} EMA 200", True),
              (f"Supertrend says {'BUY' if side == 1 else 'SELL'}", row.st == side),
              (f"1H trend is {'up' if side == 1 else 'down'}", row.htf == side),
              (f"Stochastic touched {level} (next candle must qualify)", k <= 20 if side == 1 else k >= 80)]
    met = 0
    while met < len(checks) and checks[met][1]:
        met += 1
    lines = [("✅ " if i < met else "⏳ ") + name for i, (name, _) in enumerate(checks[:met + 1])]
    return (side, met), "\n".join(lines)


def best(found):
    """Pick the pair with more room to the next level; BTCUSD if exactly equal."""
    return max(found, key=lambda x: (x[1].room, x[0] == "BTCUSD")) if found else None


def current_session(now):
    """(name, id, start, end) of the session running now or starting within 90 minutes."""
    day = int(now) // 86400 * 86400
    for d in (day - 86400, day, day + 86400):
        for name, (a, b) in bt.SESSIONS.items():
            start, end = d + a * 60, d + b * 60 + (86400 if b < a else 0)
            if start - 5400 <= now < end:
                return name, bt.session_of(start)[1], start, end
    return None


def journal(start, end, title):
    rows = []
    if os.path.exists("journal.csv"):
        with open("journal.csv", newline="") as f:
            rows = [r for r in csv.DictReader(f) if str(start) <= r["entry_time"][:10] <= str(end)]
    head = f"JOURNAL: {title} ({start} to {end})\nPaper trades, in naira."
    if not rows:
        return [head + "\nNo completed trades recorded."]

    def line(label, rs):
        net = [float(r["net_naira"]) for r in rs]
        return (f"{label}: {len(rs)} trades, {sum(n > 0 for n in net)} wins, "
                f"{sum(n <= 0 for n in net)} losses, P/L N{sum(net):,.0f}")

    head += "\n" + line("TOTAL", rows)
    for key in ("pair", "session", "setup"):
        for value in sorted({r[key] for r in rows}):
            head += "\n" + line(value, [r for r in rows if r[key] == value])
    out = [head]
    for r in rows:
        text = (f"{r['entry_time']} {r['pair']} {r['side']} ({r['session']})\n"
                f"  in {float(r['entry']):.5g}, out {float(r['exit']):.5g} at {r['exit_time'][-5:]} "
                f"({r['result']}), lot {r['lot']}, N{float(r['net_naira']):,.0f}\n  why: {r['reason']}")
        if len(out[-1]) + len(text) > 1800:
            out.append(text)
        else:
            out[-1] += "\n" + text
    return out


def reports(day, preview=False):
    tomorrow = day + timedelta(days=1)
    for wanted, start, title in ((preview or day.weekday() == 6, day - timedelta(days=day.weekday()), "Week"),
                                 (preview or tomorrow.month != day.month, day.replace(day=1), "Month"),
                                 (preview or tomorrow.year != day.year, day.replace(month=1, day=1), "Year")):
        if wanted:
            for text in journal(start, day, title):
                send(text)
                time.sleep(1)


def run(now_fn=time.time, sleep=time.sleep):
    state = load_state()
    session = current_session(now_fn())
    markets = [m for m in bt.MARKETS if m != "EURUSD" or os.environ.get("TWELVEDATA_KEY")]
    errors = {}

    def read(market):
        try:
            m1 = fetch(market, now_fn())
            errors[market] = 0
            return m1
        except Exception as e:
            print("error:", market, type(e).__name__)
            errors[market] = errors.get(market, 0) + 1
            if errors[market] == 5:
                send(f"Warning: 5 failures in a row reading {market}.")

    if session:
        name, sid, start, end = session
        while now_fn() < start:
            sleep(min(60, start - now_fn()))
    # results from earlier sessions come first
    for market in {t["pair"] for t in state["open"]} & set(markets):
        m1 = read(market)
        if m1 is not None:
            check_exits(state, market, m1, now_fn())
    if not session:
        save_state(state)
        send("Started outside your sessions, so no new trades.")
        return
    send(f"Watching {' and '.join(markets)} for the {name} session (paper only). "
         f"Balance N{state['balance']:,.0f}."
         + ("" if "EURUSD" in markets else "\nEUR/USD is OFF: add the TWELVEDATA_KEY secret."))
    lot = bt.lot_for(state)
    if lot is None:
        send("The balance fell below N90,000 after tripling. New signals are paused until you choose 0.01 or 0.02.")
    if state["balance"] <= 0:
        send("The paper account is empty. No new signals.")
    told, warned, last_close = {}, {}, None

    while True:
        now = now_fn()
        active = now < end and sid not in state["used"] and state["balance"] > 0 and lot is not None
        close_at = int(now) // STEP * STEP
        next_close = close_at + STEP
        preview = active and not state["open"] and next_close - 30 <= now < next_close and start <= next_close < end
        fresh = active and close_at != last_close and start <= close_at < end and now - close_at < 60
        found, data = [], {}
        for market in markets:
            if not (active or any(t["pair"] == market for t in state["open"])):
                continue
            m1 = read(market)
            if m1 is None:
                continue
            check_exits(state, market, m1, min(now, end))
            if not (preview or fresh):
                continue
            when = next_close if preview else close_at
            row = candle_row(m1, when)
            if row is None:
                continue
            data[market] = (m1, row)
            if row.side != 0 and bt.allowed(row, row.close):
                found.append((market, row))
        pick = best(found)
        if not state["open"]:
            lot = bt.lot_for(state)
        if preview and pick:
            warned[pick[0]] = next_close
            send(signal_text("GET READY (not confirmed)", pick[0], pick[1], next_close, lot))
        elif fresh and pick and not state["open"] and lot and state["balance"] > 0:
            market, row = pick
            send(signal_text("ENTER NOW", market, row, close_at, lot) + "\n\n"
                 + structure(market, data[market][0], close_at))
            side = "BUY" if row.side == 1 else "SELL"
            reason = (f"{side}: price {'above' if row.side == 1 else 'below'} EMA200, Supertrend {side}, "
                      f"Stochastic from {20 if row.side == 1 else 80}, 1H trend agrees, no level before target")
            state["open"].append(dict(pair=market, session=name, ts=close_at, side=side, lot=lot, reason=reason,
                                      entry=float(row.close), stop=float(row.stop),
                                      target=float(2 * row.close - row.stop)))
            state["used"].append(sid)
            save_state(state)
        elif fresh:
            for market, (m1, row) in data.items():
                if warned.pop(market, None) == close_at:
                    send(f"CANCELLED {market}: the signal did not hold. No trade.")
                key, text = progress(m1, row, close_at)
                old = told.get(market, (0, 0))
                if key[1] >= 3 and (key[0] != old[0] or key[1] > old[1]):
                    send(f"{market} setup, {clock(close_at)}\n{text}")
                    told[market] = key
        if fresh:
            last_close = close_at
        now = now_fn()
        if now >= end:
            for market in markets:
                if any(t["pair"] == market for t in state["open"]):
                    m1 = read(market)
                    if m1 is not None:
                        check_exits(state, market, m1, end)
            break
        nc = int(now) // STEP * STEP + STEP
        wakes = [now - now % 60 + 65, nc - 30, nc + 3, end + 5]
        sleep(max(1, min(w for w in wakes if w > now + 0.5) - now))
    save_state(state)
    send("Finished." + (" A trade is still open; its result comes first at your next session." if state["open"] else ""))
    if session[0] == "morning":
        reports(datetime.fromtimestamp(now_fn(), LAGOS).date())


if __name__ == "__main__":
    if "report" in sys.argv:
        reports(datetime.now(LAGOS).date(), preview=True)
    elif "test" in sys.argv:
        lines = []
        for m in bt.MARKETS:
            try:
                lines.append(f"{m}: OK, {len(fetch(m, time.time()))} minutes of prices")
            except Exception as e:
                lines.append(f"{m}: NOT working ({'no TWELVEDATA_KEY secret' if isinstance(e, KeyError) else type(e).__name__})")
        send("Test\n" + "\n".join(lines))
    else:
        run()
