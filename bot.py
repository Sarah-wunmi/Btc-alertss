"""Paper-trading alerts for BTC/USD on 3-minute candles. It CANNOT place orders."""
import csv, json, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
import pandas as pd
import backtester as bt

TF = 3
LAGOS = timezone(timedelta(hours=1))


def get_json(url):
    with urllib.request.urlopen(url, timeout=20) as r:
        return json.load(r)


def fetch(now, days=3, unfinished=False):
    """1-minute Bitstamp prices; only finished minutes in which a trade happened."""
    end, rows = int(now), {}
    for _ in range(days * 1440 // 1000 + 1):
        q = urllib.parse.urlencode({"step": 60, "limit": 1000, "end": end})
        data = get_json(f"https://www.bitstamp.net/api/v2/ohlc/btcusd/?{q}")["data"]["ohlc"]
        if not data:
            break
        for x in data:
            rows[int(x["timestamp"])] = [float(x[k]) for k in ("open", "high", "low", "close", "volume")]
        end = min(rows) - 60
    d = pd.DataFrame.from_dict(rows, orient="index", columns=["open", "high", "low", "close", "volume"])
    d = d.sort_index().rename_axis("timestamp").reset_index()
    return d[(d.volume > 0) & (d.timestamp + (0 if unfinished else 60) <= now)].reset_index(drop=True)


def clock(t):
    return datetime.fromtimestamp(t, LAGOS).strftime("%d %b %H:%M")


def events(m1):
    """Every entry and exit as (time, key, message, trade)."""
    out = []
    for t in bt.backtest(m1, TF, keep_open=True).to_dict("records"):
        out.append((t["entry_time"], f"in{t['entry_time']}",
                    f"PAPER {t['side']} entry, {clock(t['entry_time'])}\nPrice {t['entry']:,.0f}\n"
                    f"Stop {t['stop']:,.0f}\nTarget {t['target']:,.0f}", None))
        if t["result"] != "open":
            out.append((int(t["exit_time"]), f"out{t['entry_time']}",
                        f"PAPER exit, {clock(t['exit_time'])}\nPrice {t['exit']:,.0f} ({t['result']})\n"
                        f"Result after estimated costs: ${t['net']:.2f}", t))
    return sorted(out, key=lambda e: e[0])


def setup(m1, close_at):
    """Signal on the 3-minute candle that closes at close_at: (side, stop, price) or None."""
    d = m1[m1.timestamp < close_at]
    c = bt.candles(d, TF)
    if len(c) == 0 or c.index[-1] != close_at - TF * 60:
        return None
    last = bt.signals(c).iloc[-1]
    price = c.close.iloc[-1]
    if last.side == 0 or (price - last.stop) * last.side <= 0:
        return None
    return ("BUY" if last.side == 1 else "SELL"), last.stop, price


def steps(m1, close_at):
    """How far the setup has got on closed candles: (side, number of steps met)."""
    c = bt.candles(m1[m1.timestamp < close_at], TF)
    if len(c) < 200:
        return None
    x = bt.signals(c).iloc[-1]
    side = 1 if c.close.iloc[-1] > x.ema else -1
    met = 1
    if bt.supertrend(c)[0][-1] == side:
        met = 2
        k = bt.signals(c).k.iloc[-5:]                   # Stochastic reached 20 (or 80), not yet crossed 30 (70)
        if (side == 1 and k.min() <= 20 and k.iloc[-1] < 30) or (side == -1 and k.max() >= 80 and k.iloc[-1] > 70):
            met = 3
    return side, met


def step_message(side, met, when):
    buy = side == 1
    done = [f"1. Price is {'above' if buy else 'below'} the EMA 200",
            f"2. Supertrend says {'BUY' if buy else 'SELL'}",
            f"3. Stochastic reached {20 if buy else 80}"]
    wait = ["Waiting for Supertrend.", f"Waiting for Stochastic to reach {20 if buy else 80}.",
            f"Waiting for Stochastic to cross {30 if buy else 70}."]
    return (f"{'BUY' if buy else 'SELL'} setup, {clock(when)}: {met} of 4 steps\n"
            + "\n".join("✅ " + d for d in done[:met]) + "\n⏳ " + wait[met - 1])


def send(text):
    body = json.dumps({"content": text}).encode()
    req = urllib.request.Request(os.environ["DISCORD_WEBHOOK_URL"].strip(), body,
                                 {"Content-Type": "application/json", "User-Agent": "btc-alerts/1.0"})
    urllib.request.urlopen(req, timeout=20).read()


def journal(start, end, title, path="trades.csv"):
    """Messages summarising trades entered from start to end (both dates included)."""
    rows = []
    if os.path.exists(path):
        with open(path, newline="") as f:
            rows = [r for r in csv.DictReader(f) if str(start) <= r["entry_time"][:10] <= str(end)]
    head = f"JOURNAL: {title} ({start} to {end})\nPaper trades only, 0.01 BTC.\n"
    if not rows:
        return [head + "No completed trades recorded."]
    net = [float(r["net_usd"]) for r in rows]
    wins = sum(n > 0 for n in net)
    head += (f"Trades: {len(rows)}  Wins: {wins}  Losses: {len(rows) - wins}  Win rate: {100 * wins / len(rows):.0f}%\n"
             f"Result after estimated costs: ${sum(net):.2f}\nBest: ${max(net):.2f}  Worst: ${min(net):.2f}")
    out = [head]
    for r, n in zip(rows, net):
        line = (f"{r['entry_time']} {r['side']}\n  in {float(r['entry']):,.0f}, stop {float(r['stop']):,.0f}, "
                f"target {float(r['target']):,.0f}\n  out {float(r['exit']):,.0f} at {r['exit_time'][-5:]} "
                f"({r['result']}), ${n:.2f}\n  why: {r['reason']}")
        if len(out[-1]) + len(line) > 1800:
            out.append(line)
        else:
            out[-1] += "\n\n" + line
    return out


def reports(day, preview=False):
    """Week report on Sundays, month and year reports on their last day. preview = all three so far."""
    tomorrow = day + timedelta(days=1)
    due = [(preview or day.weekday() == 6, day - timedelta(days=day.weekday()), "Week"),
           (preview or tomorrow.month != day.month, day.replace(day=1), "Month"),
           (preview or tomorrow.year != day.year, day.replace(month=1, day=1), "Year")]
    for wanted, start, title in due:
        if wanted:
            for text in journal(start, day, title):
                send(text)
                time.sleep(1)


def record(t, path="trades.csv"):
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["entry_time", "side", "entry", "stop", "target", "exit_time", "exit", "result", "net_usd", "reason"])
        full = lambda x: datetime.fromtimestamp(x, LAGOS).strftime("%Y-%m-%d %H:%M")
        why = ("Above EMA 200, Supertrend buy, Stochastic rose 20 to 30" if t["side"] == "BUY"
               else "Below EMA 200, Supertrend sell, Stochastic fell 80 to 70")
        w.writerow([full(t["entry_time"]), t["side"], t["entry"], t["stop"], t["target"],
                    full(t["exit_time"]), t["exit"], t["result"], round(t["net"], 2), why])


def run(now_fn=time.time, sleep=time.sleep):
    today = datetime.fromtimestamp(now_fn(), timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    at = lambda h, m=0: (today + timedelta(hours=h, minutes=m)).timestamp()
    start, noon, hard_stop = at(7), at(11), at(11, 45)     # 08:00, 12:00, 12:45 in Lagos
    since = hard_stop - 86400                              # already reported before this
    sent, errors, still_open = set(), 0, False
    while now_fn() < start:
        sleep(min(60, start - now_fn()))
    send("Watching BTC/USD (paper only).")
    ev_last = []
    told = (0, 0)                                          # side and highest step already sent
    warned = None                                          # candle we sent GET READY for
    while True:
        try:
            m1 = fetch(now_fn())
            ev = ev_last = events(m1)
            for when, key, text, trade in ev:
                if when > since and key not in sent:
                    send(text)
                    sent.add(key)
                    if trade:
                        record(trade)
            errors = 0
            traded = any(k.startswith("in") and w >= start for w, k, _, _ in ev)
            closed = int(now_fn()) // (TF * 60) * (TF * 60)
            if start <= closed < noon and not traded:
                now_at = steps(m1, closed)
                if now_at and (now_at[0] != told[0] or now_at[1] > told[1]):
                    send(step_message(*now_at, closed))
                    told = now_at
            still_open = sum(k.startswith("in") for _, k, _, _ in ev) > sum(k.startswith("out") for _, k, _, _ in ev)
            if now_fn() >= hard_stop or (now_fn() >= noon + 180 and not still_open):
                break
        except Exception as e:
            errors += 1
            print("error:", type(e).__name__)
            if errors == 5:
                send("Warning: I have failed 5 times in a row. Check the program.")
            if now_fn() >= hard_stop:
                break
        now = now_fn()
        step = TF * 60
        close_at = (int(now) // step + 1) * step
        wake = now - now % 60 + 65                         # normal check, once a minute
        traded = any(k.startswith("in") and w >= start for w, k, _, _ in ev_last)
        if start <= close_at < noon and not traded:
            if now < close_at - 30 <= wake:                # 30 seconds before the close
                sleep(close_at - 30 - now)
                try:
                    found = setup(fetch(now_fn(), unfinished=True), close_at)
                    if found:
                        warned = close_at
                        send(f"GET READY: possible PAPER {found[0]} at {clock(close_at)}\n"
                             f"Price now {found[2]:,.0f}\nNot confirmed yet. Wait.")
                except Exception as e:
                    print("error:", type(e).__name__)
                wake = close_at + 3
            if warned == close_at and close_at + 3 <= wake:
                sleep(max(0, close_at + 3 - now_fn()))
                try:
                    found = setup(fetch(now_fn(), unfinished=True), close_at)
                    send(f"CONFIRMED: PAPER {found[0]} now\nPrice about {found[2]:,.0f}" if found
                         else "CANCELLED: the signal did not hold. No trade.")
                    warned = None
                except Exception as e:
                    print("error:", type(e).__name__)
        sleep(max(1, wake - now_fn()))
    send("Finished for today." + (" A trade is still open; I will report it next run." if still_open else ""))
    reports(today.date())


if __name__ == "__main__":
    if "report" in sys.argv:
        reports(datetime.now(LAGOS).date(), preview=True)
    elif "test" in sys.argv:
        n = len(fetch(time.time()))
        send(f"Test OK. I received {n} minutes of prices.")
    else:
        run()
