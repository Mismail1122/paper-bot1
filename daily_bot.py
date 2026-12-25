"""Daily trend bot, PAPER ONLY. It decides by itself. No exchange keys, no orders.
Reads public Hyperliquid prices. Runs once a day on GitHub Actions.

THE RULE (do not edit while testing)
  Long : daily close above the previous 20 days' high, BTC above its 50-day average
  Short: daily close below the previous 20 days' low,  BTC below its 50-day average
  Entry: next day's open
  Stop : 2 x average daily range (14 days)
  Exit : daily close beyond the previous 10 days' low (long) or high (short)

THE $30 PAPER ACCOUNT
  One trade at a time, $20 position at 1x, $10 kept in reserve.
  If several signals come on one day it takes the coin with the most money traded.

Files it writes: index.html (dashboard), report.md, trades.csv, bot_memory.json (do not edit).
"""
import csv
import datetime as dt
import json
import os
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
COINS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "HYPE", "ZEC", "NEAR",
         "ENA", "WLD", "ONDO", "PUMP"]
COST = 0.0019                 # fees + slippage, round trip
DAY = 86_400_000
POSITION = 20.0               # paper dollars per trade, 1x
START_CASH = 30.0


def date(t):
    return dt.datetime.fromtimestamp(t / 1000, dt.timezone.utc).date().isoformat()


def post(body):
    for attempt in range(6):
        try:
            req = urllib.request.Request(
                "https://api.hyperliquid.xyz/info", data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception as e:
            print("  retrying (%s)" % e)
            time.sleep(5 * (attempt + 1))
    raise SystemExit("Could not reach Hyperliquid. Run again later.")


def candles(coin, start, now):
    k = post({"type": "candleSnapshot",
              "req": {"coin": coin, "interval": "1d", "startTime": start, "endTime": now}})
    time.sleep(0.3)
    return [(x["t"], float(x["o"]), float(x["h"]), float(x["l"]), float(x["c"]), float(x["v"]))
            for x in k if float(x["v"]) > 0]


def funding(coin, start, end):
    """Sum of funding rates a LONG would pay between two times."""
    total = 0.0
    while start < end:
        page = post({"type": "fundingHistory", "coin": coin, "startTime": start, "endTime": end})
        time.sleep(1.0)
        if not page:
            break
        total += sum(float(x["fundingRate"]) for x in page)
        start = page[-1]["time"] + 1
        if len(page) < 500:
            break
    return total


def regimes(btc):
    """{day: +1 if BTC closed above its 50-day average, else -1}"""
    out = {}
    for i in range(50, len(btc)):
        avg = sum(x[4] for x in btc[i - 49:i + 1]) / 50
        out[btc[i][0]] = 1 if btc[i][4] > avg else -1
    return out


def replay(k, reg, first_signal, today):
    """Apply the rule to one coin. k may end with today's unfinished candle."""
    trades, pos, atr = [], None, None
    for i in range(1, len(k)):
        t, o, h, l, c, _ = k[i]
        done = t < today                       # is this candle finished?
        tr = max(h - l, abs(h - k[i - 1][4]), abs(l - k[i - 1][4]))
        if pos:
            s = pos["side"]
            px, why = None, None
            if s * ((l if s > 0 else h) - pos["stop"]) <= 0:
                px, why = (o if s * (o - pos["stop"]) <= 0 else pos["stop"]), "stop"
            elif done and i > pos["i"] and (
                    (s > 0 and c < min(x[3] for x in k[i - 10:i])) or
                    (s < 0 and c > max(x[2] for x in k[i - 10:i]))):
                px, why = c, "10-day exit"
            if px is not None:
                pos.update(exit=px, exit_time=t, why=why)
                trades.append(pos)
                pos = None
        if not done:
            break
        atr = tr if atr is None else atr + (tr - atr) * 2 / 15
        if not pos and i >= 20 and t >= first_signal:
            s = 1 if c > max(x[2] for x in k[i - 20:i]) else -1 if c < min(x[3] for x in k[i - 20:i]) else 0
            if s and reg.get(t) == s:
                entry = k[i + 1][1] if i + 1 < len(k) else c
                pos = {"side": s, "signal": t, "entry": entry, "entry_time": t + DAY,
                       "stop": entry - s * 2 * atr, "i": i + 1, "exit": None}
    if pos:
        trades.append(pos)                     # still open
    return trades


def result(trade, price, fund=0.0):
    s = trade["side"]
    return s * (price / trade["entry"] - 1) - COST - s * fund


def stats(trades):
    v = [t["result"] for t in trades]
    if not v:
        return "none yet"
    return "%d closed, %d winners, average %+.2f%%, total $%+.2f on $%.0f each" % (
        len(v), sum(x > 0 for x in v), sum(v) / len(v) * 100, sum(v) * POSITION, POSITION)


def account(rows, seen):
    """The bot's own choices, in order. Only signals it saw on time count."""
    cash, free_from, taken = START_CASH, 0, []
    for t in sorted(rows, key=lambda x: (x["signal"], -x["volume"], x["coin"])):
        if seen.get(t["key"]) != "on time" or t["signal"] < free_from:
            continue
        if cash < POSITION / 2:               # account too small to go on
            break
        size = min(POSITION, cash)
        t["size"] = size
        taken.append(t)
        if t["exit"] is None:
            break
        cash += size * t["result"]
        free_from = t["exit_time"]
    return cash, taken


def notify(title, body):
    """Open a GitHub issue so that GitHub can email you."""
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not repo or not token:
        return
    req = urllib.request.Request(
        "https://api.github.com/repos/%s/issues" % repo,
        data=json.dumps({"title": title, "body": body}).encode(),
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=30).close()
    except Exception as e:
        print("could not send the alert: %s" % e)


def side_name(t):
    return "LONG" if t["side"] > 0 else "SHORT"


def chart(cid, title, points, fmt_prefix):
    """One line, one axis. points = [(day_ms, value)]."""
    box = '<section class="card"><h2>%s</h2>' % title
    if len(points) < 2:
        return box + '<p class="muted">The chart appears after the first closed trade.</p></section>'
    W, H, L, R, T, B = 640, 220, 52, 14, 12, 26
    vals = [v for _, v in points]
    lo, hi = min(vals), max(vals)
    pad = (hi - lo) * 0.1 or 1.0
    lo, hi = lo - pad, hi + pad
    x0, x1 = points[0][0], points[-1][0]
    X = lambda t: L + (W - L - R) * ((t - x0) / (x1 - x0) if x1 > x0 else 0)
    Y = lambda v: T + (H - T - B) * (hi - v) / (hi - lo)
    g = ""
    for i in range(4):
        v = lo + (hi - lo) * i / 3
        g += ('<line class="grid" x1="%d" x2="%d" y1="%.1f" y2="%.1f"/><text x="%d" y="%.1f" '
              'text-anchor="end">%s%.0f</text>' % (L, W - R, Y(v), Y(v), L - 6, Y(v) + 4, fmt_prefix, v))
    g += '<text x="%d" y="%d">%s</text><text x="%d" y="%d" text-anchor="end">%s</text>' % (
        L, H - 6, date(x0), W - R, H - 6, date(x1))
    path = "M" + " L".join("%.1f %.1f" % (X(t), Y(v)) for t, v in points)
    hover = json.dumps([[round(X(t), 1), round(Y(v), 1), "%s  %s%.2f" % (date(t), fmt_prefix, v)]
                        for t, v in points])
    return (box + '<div class="plot" data-p=\'%s\'><svg viewBox="0 0 %d %d" role="img" aria-label="%s">'
            '%s<path class="line" d="%s"/><circle class="dot" r="4" cx="-9" cy="-9"/></svg>'
            '<div class="tip"></div></div></section>' % (hover, W, H, title, g, path))


def table(title, head, body, empty):
    out = '<section class="card"><h2>%s</h2>' % title
    if not body:
        return out + '<p class="muted">%s</p></section>' % empty
    out += '<div class="scroll"><table><tr>%s</tr>' % "".join("<th>%s</th>" % h for h in head)
    for row in body:
        out += "<tr>%s</tr>" % "".join("<td>%s</td>" % c for c in row)
    return out + "</table></div></section>"


def pct(v):
    return '<span class="%s">%s %.1f%%</span>' % (
        "up" if v >= 0 else "down", "&#9650;" if v >= 0 else "&#9660;", abs(v * 100))


def dashboard(now, day, btc_close, avg50, up, data, today, rows, cash, taken, news):
    closed = sorted((t for t in rows if t["exit"] is not None), key=lambda t: t["exit_time"])
    mine = [t for t in taken if t["exit"] is not None]
    held = [t for t in taken if t["exit"] is None]

    acc, value = [], START_CASH
    if mine:
        acc.append((min(t["entry_time"] for t in mine), value))
    for t in mine:
        value += t["size"] * t["result"]
        acc.append((t["exit_time"], value))
    total, allp = 0.0, []
    if closed:
        allp.append((min(t["entry_time"] for t in closed), 0.0))
    for t in closed:
        total += POSITION * t["result"]
        allp.append((t["exit_time"], total))

    wins = sum(t["result"] > 0 for t in closed)
    holding = "Nothing"
    if held:
        t = held[0]
        holding = "%s %s %s" % (side_name(t), t["coin"], pct(t["result"]))
    tiles = [("Regime", "Longs only" if up else "Shorts only",
              "BTC %.0f, %s 50-day average %.0f" % (btc_close, "above" if up else "below", avg50)),
             ("Paper account", "$%.2f" % cash, "started at $%.0f, closed trades only" % START_CASH),
             ("Holding", holding, "one trade at a time"),
             ("All closed signals", "%d" % len(closed),
              "%d winners" % wins if closed else "none yet")]

    watch = []
    open_coins = {t["coin"] for t in rows if t["exit"] is None}
    for coin in COINS:
        k = [x for x in data[coin] if x[0] < today]
        if coin in open_coins or len(k) < 21:
            continue
        price = data[coin][-1][4]
        level = max(x[2] for x in k[-20:]) if up else min(x[3] for x in k[-20:])
        gap = (level / price - 1) * (1 if up else -1)
        if gap <= 0.05:
            watch.append((gap, [coin, "%.6g" % price,
                                "daily close %s %.6g" % ("above" if up else "below", level),
                                "%.1f%%" % (max(gap, 0) * 100)]))

    opens = [[t["coin"], side_name(t), date(t["entry_time"]), "%.6g" % t["entry"],
              "%.6g" % t["price"], "%.6g" % t["stop"], pct(t["result"]),
              "yes" if t in held else "no"] for t in rows if t["exit"] is None]
    done = [[t["coin"], side_name(t), date(t["entry_time"]), date(t["exit_time"]), t["why"],
             pct(t["result"]), "yes" if t in mine else "no"] for t in reversed(closed[-50:])]

    body = "".join('<div class="card tile"><span class="muted">%s</span><b>%s</b>'
                   '<span class="muted">%s</span></div>' % x for x in tiles)
    body = '<div class="tiles">%s</div>' % body
    body += table("Today", ["Action"], [[n] for n in news], "Nothing to do.")
    body += chart("a", "Paper account value", acc, "$")
    body += chart("b", "Every signal: total profit at $%.0f each" % POSITION, allp, "$")
    body += table("Open signals", ["Coin", "Side", "Since", "Entry", "Now", "Stop", "Result",
                                   "In account"], opens, "No open signals.")
    body += table("Close to a signal (within 5%)", ["Coin", "Price", "Needs", "Distance"],
                  [r for _, r in sorted(watch, key=lambda x: x[0])], "Nothing close.")
    body += table("Closed trades (latest 50)", ["Coin", "Side", "Opened", "Closed", "Why",
                                                "Result", "In account"], done, "None yet.")
    return (PAGE.replace("__UPDATED__", str(now)).replace("__DAY__", day)
            .replace("__BODY__", body))


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Paper bot</title><style>
:root{color-scheme:light dark;--page:#f9f9f7;--card:#fcfcfb;--ink:#0b0b0b;--muted:#52514e;--grid:#e1e0d9;--line:#2a78d6;--up:#006300;--down:#b42323}
@media (prefers-color-scheme:dark){:root{--page:#0d0d0d;--card:#1a1a19;--ink:#fff;--muted:#c3c2b7;--grid:#2c2c2a;--line:#3987e5;--up:#0ca30c;--down:#e66767}}
body{margin:0 auto;max-width:900px;padding:16px;background:var(--page);color:var(--ink);font:14px/1.45 system-ui,sans-serif}
h1{font-size:20px;margin:0 0 2px}h2{font-size:14px;margin:0 0 8px}
.card{background:var(--card);border:1px solid var(--grid);border-radius:10px;padding:12px;margin:12px 0}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin:12px 0}
.tile{margin:0;display:flex;flex-direction:column}.tile b{font-size:22px}
.muted{color:var(--muted)}.up{color:var(--up)}.down{color:var(--down)}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:5px 10px 5px 0;border-bottom:1px solid var(--grid);white-space:nowrap}th{color:var(--muted);font-weight:500}
svg{width:100%;height:auto;display:block}svg text{fill:var(--muted);font-size:11px}
.grid{stroke:var(--grid)}.line{fill:none;stroke:var(--line);stroke-width:2;stroke-linejoin:round}.dot{fill:var(--line)}
.plot{position:relative}.tip{position:absolute;display:none;pointer-events:none;background:var(--card);border:1px solid var(--grid);border-radius:6px;padding:3px 8px;white-space:pre}
#stale{display:none;border-color:var(--down);color:var(--down)}
</style></head><body>
<h1>Daily trend bot &mdash; paper only</h1>
<div class="muted">Day checked: __DAY__ &middot; updated <span id="when"></span></div>
<div class="card" id="stale">&#9888; Not updated for over 36 hours. Check the Actions tab on GitHub.</div>
__BODY__
<script>
var u=__UPDATED__;document.getElementById('when').textContent=new Date(u).toLocaleString();
if(Date.now()-u>36*3600e3)document.getElementById('stale').style.display='block';
document.querySelectorAll('.plot').forEach(function(el){
 var p=JSON.parse(el.dataset.p),s=el.querySelector('svg'),d=el.querySelector('.dot'),t=el.querySelector('.tip');
 el.onpointermove=function(e){var r=s.getBoundingClientRect(),k=r.width/640,x=(e.clientX-r.left)/k,b=p[0];
  p.forEach(function(q){if(Math.abs(q[0]-x)<Math.abs(b[0]-x))b=q});
  d.setAttribute('cx',b[0]);d.setAttribute('cy',b[1]);t.textContent=b[2];t.style.display='block';
  t.style.left=Math.max(0,Math.min(b[0]*k-60,r.width-150))+'px';t.style.top=Math.max(0,b[1]*k-34)+'px';};
 el.onpointerleave=function(){t.style.display='none';d.setAttribute('cx',-9)};
});
</script></body></html>
"""


def main():
    now = int(time.time() * 1000)
    today = now - now % DAY
    mem_file = HERE / "bot_memory.json"
    mem = json.loads(mem_file.read_text()) if mem_file.exists() else {
        "start": today - DAY, "seen": {}, "closed": [], "announced": []}

    begin = mem["start"] - 150 * DAY
    data = {c: candles(c, begin, now) for c in COINS}
    btc = [x for x in data["BTC"] if x[0] < today]
    reg = regimes(btc)
    avg50 = sum(x[4] for x in btc[-50:]) / 50
    up = reg[btc[-1][0]] == 1

    rows = []
    for coin in COINS:
        k = data[coin]
        for t in replay(k, reg, mem["start"], today):
            key = "%s|%s" % (coin, date(t["signal"]))
            last20 = [x for x in k if x[0] <= t["signal"]][-20:]
            t.update(coin=coin, key=key,
                     volume=sum(x[4] * x[5] for x in last20) / len(last20))
            if key not in mem["seen"]:
                on_time = t["signal"] == today - DAY and t["exit"] is None
                mem["seen"][key] = "on time" if on_time else "late"
            end = now if t["exit"] is None else min(t["exit_time"] + DAY, now)
            last = k[-1][4] if t["exit"] is None else t["exit"]
            t["result"] = result(t, last, funding(coin, t["entry_time"], end))
            t["price"] = k[-1][4]
            rows.append(t)

    cash, taken = account(rows, mem["seen"])
    news = []
    for t in taken:
        if t["key"] not in mem["announced"]:
            mem["announced"].append(t["key"])
            news.append("OPEN %s %s: entry %.6g, stop %.6g" % (
                side_name(t), t["coin"], t["entry"], t["stop"]))
        if t["exit"] is not None and t["key"] not in mem["closed"]:
            mem["closed"].append(t["key"])
            news.append("CLOSE %s %s (%s): %+.1f%%, $%+.2f" % (
                side_name(t), t["coin"], t["why"], t["result"] * 100, t["result"] * t["size"]))

    held = [t for t in taken if t["exit"] is None]
    lines = ["# Daily bot (paper only)", "",
             "Day checked: %s" % date(btc[-1][0]), "",
             "**Regime:** BTC %.0f is %s its 50-day average %.0f, so **%s only**." % (
                 btc[-1][4], "above" if up else "below", avg50, "longs" if up else "shorts"),
             "", "## Today"] + (["- " + n for n in news] or ["- Nothing to do."])
    lines += ["", "## The $30 paper account",
              "Cash after closed trades: **$%.2f**" % cash]
    if held:
        t = held[0]
        lines.append("Holding: %s %s since %s, entry %.6g, now %.6g, stop %.6g, **%+.1f%%**" % (
            side_name(t), t["coin"], date(t["entry_time"]), t["entry"], t["price"],
            t["stop"], t["result"] * 100))
    else:
        lines.append("Holding: nothing")
    lines.append("Its closed trades: " + stats([t for t in taken if t["exit"] is not None]))
    lines += ["", "## Every signal (the rule with no limit)",
              stats([t for t in rows if t["exit"] is not None]), "",
              "| Coin | Side | Signal day | Entry | Stop | State | Result |",
              "|---|---|---|---|---|---|---|"]
    for t in sorted(rows, key=lambda x: -x["signal"])[:30]:
        lines.append("| %s | %s | %s | %.6g | %.6g | %s | %+.1f%% |" % (
            t["coin"], side_name(t), date(t["signal"]), t["entry"], t["stop"],
            "open" if t["exit"] is None else t["why"], t["result"] * 100))

    mem_tmp = HERE / "bot_memory.tmp"
    mem_tmp.write_text(json.dumps(mem, indent=1))
    mem_tmp.replace(mem_file)
    (HERE / "report.md").write_text("\n".join(lines) + "\n")
    with open(HERE / "trades.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["coin", "side", "signal_day", "entry", "stop", "exit_day", "exit",
                    "why", "result_pct", "seen", "in_account"])
        mine = {t["key"] for t in taken}
        for t in sorted(rows, key=lambda x: x["signal"]):
            done = t["exit"] is not None
            w.writerow([t["coin"], side_name(t).lower(), date(t["signal"]), t["entry"],
                        round(t["stop"], 8), date(t["exit_time"]) if done else "",
                        t["exit"] if done else "", t.get("why", "open"),
                        round(t["result"] * 100, 3), mem["seen"][t["key"]],
                        "yes" if t["key"] in mine else "no"])
    (HERE / "index.html").write_text(dashboard(
        now, date(btc[-1][0]), btc[-1][4], avg50, up, data, today, rows, cash, taken, news),
        encoding="utf-8")
    print("\n".join(lines))
    if news:
        notify("Paper bot: " + news[0].split(":")[0], "\n".join(news) + "\n\nSee report.md")


if __name__ == "__main__":
    main()
