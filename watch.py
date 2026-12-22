"""Wise FX Watch - reads Wise rates, updates the online dashboard, emails buy/sell signals.

GitHub Actions runs this every hour (see .github/workflows/watch.yml).
Local use:  python watch.py            one check
            python watch.py --loop     check every hour until you stop it
            python watch.py --demo --dry-run   simulated rates, emails saved to out/ instead of sent
"""

# =============================== SETTINGS ====================================
CURRENCIES = ["USD", "EUR", "GBP", "AUD", "JPY", "MYR", "INR", "LKR"]
SEND_ONLY = ["INR", "LKR"]          # Wise can't hold these, so only "good day to send" alerts
AMOUNT_SGD = 20
LOOKBACK_DAYS = 90
BUY_RANK = 0.85                     # buy signal when today's rate beats 85% of the last LOOKBACK_DAYS
TAKE_PROFIT_PCT = 0.5               # sell signal when converting back gains this much after both fees
STOP_LOSS_PCT = None                # e.g. 2.0 -> warning when a holding is down 2% after fees
MAX_HOLD_DAYS = 60                  # reminder to review a holding after this many days
TARGETS = {}                        # buy alerts: units per 1 SGD, managed from the dashboard
SELL_TARGETS = {}                   # sell alerts: SGD you would get back for 1 unit, after the fee
HOLDINGS = []                       # normally managed from the dashboard (saved in wallet.json); used only if wallet.json is missing
FEE_PCT = {"USD": .45, "EUR": .45, "GBP": .45, "AUD": .45, "JPY": .5, "MYR": .6, "INR": .7, "LKR": 1.0}
METALS = ["XAU", "XAG", "XPT"]      # gold, silver, platinum (XPD = palladium). [] switches metals off.
METAL_ALERTS = False                # metals stay on the dashboard but never trigger an email
METAL_SPREAD_PCT = 2.0              # what your metal dealer charges each way. Wise does NOT sell metals.
PLAN_DAYS = 28                      # how far ahead the plan looks
PLAN_MIN_GAIN_PCT = 0.3             # only suggest a plan that beats doing nothing by this much
PLAN_HOP_MARGIN_PCT = 0.15          # a hop must beat holding by this much, so the plan ignores noise
PAIR_FEES_PER_RUN = 6               # how many A->B fee quotes to refresh each run
SWITCH_GAIN_PCT = 1.0               # alert when moving a holding straight into another currency looks this
                                    # much better than its own average, after the one conversion fee
ALERT_MODE = "proven"               # "proven": only alert when a model beat a random walk out of sample
                                    # "all": also send the old percentile alerts, which have no proven edge
MODEL_REFRESH_HOURS = 24            # how often to refit and re-score the forecasting models
PREDICT_MIN_VERSION = 5             # the predict.py this watch.py expects; older means no per-day forecast
COOLDOWN_HOURS = 24                 # don't repeat the same signal more often than this
SUMMARY_HOUR_SGT = 8                # daily summary email around 8am Singapore time (None = off)
# =============================================================================

import argparse, csv, json, math, os, random, re, smtplib, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

try:
    import predict
except Exception:
    predict = None
ROOT = Path(__file__).parent
DATA, DOCS, OUT = ROOT / "data", ROOT / "site", ROOT / "out"
BASE, DAY_MS, SGT = "SGD", 86400000, timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
DEMO = DRY = False


# ------------------------------------------------------------------ fetching
def get(url, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            err = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"{url.split('?')[0]}: {err}")


def to_ms(t):
    if isinstance(t, (int, float)):
        return int(t * 1000 if t < 1e12 else t)
    try:
        d = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
        return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp() * 1000)
    except ValueError:
        return None


def by_day(pts):
    d = {}
    for t, v in sorted(pts):
        d[t // DAY_MS] = [t, v]
    return [d[k] for k in sorted(d)]


def wise_history(c):
    raw = get(f"https://wise.com/rates/history+live?source={BASE}&target={c}&length=1&resolution=daily&unit=year")
    return by_day([[to_ms(p["time"]), float(p["value"])] for p in raw if p.get("value")])


def wise_live(c):
    raw = get(f"https://wise.com/rates/live?source={BASE}&target={c}")
    raw = raw[-1] if isinstance(raw, list) else raw
    return [to_ms(raw.get("time")) or int(time.time() * 1000), float(raw["value"])]


def wise_fee(s, t, amount):
    for v in ("v3", "v1"):
        try:
            raw = get(f"https://wise.com/gateway/{v}/price?sourceAmount={amount}&sourceCurrency={s}&targetCurrency={t}", 1)
        except RuntimeError:
            continue
        for o in (raw if isinstance(raw, list) else raw.get("prices", [raw])):
            if str(o.get("payInMethod")).upper() == "BALANCE" and o.get("total") is not None:
                return float(o["total"]) / float(o.get("sourceAmount") or amount) * 100
    return None


def ecb_history(c):  # fallback only: ECB reference rates, close to Wise but not Wise
    end, start = date.today(), date.today() - timedelta(days=366)
    try:
        raw = get(f"https://api.frankfurter.dev/v1/{start}..{end}?from={BASE}&to={c}", 2)
    except RuntimeError:
        raw = get(f"https://api.frankfurter.app/{start}..{end}?from={BASE}&to={c}", 2)
    return by_day([[to_ms(d), float(r[c])] for d, r in raw["rates"].items() if c in r])


OZ_G = 31.1034768                   # grams in a troy ounce
METAL_SYM = {"XAU": ("xauusd", "GC=F"), "XAG": ("xagusd", "SI=F"),
             "XPT": ("xptusd", "PL=F"), "XPD": ("xpdusd", "PA=F")}
METAL_NAME = {"XAU": "Gold", "XAG": "Silver", "XPT": "Platinum", "XPD": "Palladium"}


def get_text(url, tries=2):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/csv,text/plain,*/*"})
            with urllib.request.urlopen(req, timeout=25) as r:
                return r.read().decode("utf-8", "ignore")
        except Exception as e:
            err = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"{url.split('?')[0]}: {err}")


def stooq_usd(sym):                 # USD per troy ounce, daily
    d2, d1 = date.today(), date.today() - timedelta(days=400)
    txt = get_text(f"https://stooq.com/q/d/l/?s={sym}&i=d&d1={d1:%Y%m%d}&d2={d2:%Y%m%d}")
    pts = []
    for row in txt.splitlines()[1:]:
        f = row.split(",")
        if len(f) > 4:
            try:
                pts.append([to_ms(f[0]), float(f[4])])
            except (ValueError, TypeError):
                pass
    if len(pts) < 30:
        raise RuntimeError("stooq gave too little data")
    return by_day(pts)


def yahoo_usd(sym):                 # fallback: Yahoo futures close
    j = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=1y&interval=1d", 2)
    r = j["chart"]["result"][0]
    pts = [[int(t) * 1000, float(v)] for t, v in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]) if v]
    if len(pts) < 30:
        raise RuntimeError("yahoo gave too little data")
    return by_day(pts)


def metal_history(m, usd):
    """Grams of metal per 1 SGD, daily - so the same maths as a currency applies."""
    oz, err = None, None
    for fn, sym in ((stooq_usd, METAL_SYM[m][0]), (yahoo_usd, METAL_SYM[m][1])):
        try:
            oz = fn(sym)
            break
        except Exception as e:
            err = e
    if not oz:
        raise RuntimeError(f"no metal price source worked ({err})")
    umap = {t // DAY_MS: v for t, v in usd}
    last, out = None, []
    for t, usd_oz in oz:
        last = umap.get(t // DAY_MS, last)
        if last and usd_oz > 0:
            out.append([t, last * OZ_G / usd_oz])
    if len(out) < 60:
        raise RuntimeError("not enough overlap with the SGD/USD history")
    return out


def load_metal(m, usd):
    if DEMO:
        h = demo_history(m)
        return {"hist": h, "live": [int(time.time() * 1000), h[-1][1]], "src": "demo", "kind": "metal"}
    h = metal_history(m, usd)
    return {"hist": h, "live": h[-1], "src": "metal", "kind": "metal"}


DEMO_LEVEL = {"USD": .776, "EUR": .668, "GBP": .579, "AUD": 1.18, "JPY": 115.2, "MYR": 3.29, "INR": 67.4, "LKR": 232.5,
              "XAU": .00871, "XAG": .7184, "XPT": .01764}


def demo_history(c):
    rnd, x, xs = random.Random(c + str(date.today())), 0.0, []
    for _ in range(366):
        x = x * 0.992 + 0.0035 * rnd.gauss(0, 1)
        xs.append(x)
    today = int(time.time() * 1000) // DAY_MS * DAY_MS
    return [[today - (365 - i) * DAY_MS, DEMO_LEVEL.get(c, 1) * math.exp(v - xs[-1])] for i, v in enumerate(xs)]


def load(c):
    if DEMO:
        h = demo_history(c)
        return {"hist": h, "live": [int(time.time() * 1000), h[-1][1]], "src": "demo"}
    try:
        h = wise_history(c)
        try:
            live = wise_live(c)
        except RuntimeError:
            live = h[-1]
        return {"hist": h, "live": live, "src": "wise"}
    except RuntimeError as e:
        print(f"  {c}: Wise failed ({e}), trying ECB fallback")
        h = ecb_history(c)
        return {"hist": h, "live": h[-1], "src": "ecb"}


# ------------------------------------------------------------------ analysis
def mean(a):
    return sum(a) / len(a)


def std(a):
    m = mean(a)
    return math.sqrt(sum((x - m) ** 2 for x in a) / (len(a) - 1))


def phi(z):
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def p_touch(up, sigma, n):
    return 1.0 if up <= 0 else min(1.0, 2 * (1 - phi(math.log(1 + up) / (sigma * math.sqrt(n))))) if sigma > 0 else 0.0


def slope(v):
    n = len(v)
    xs, ys = range(n), [math.log(x) for x in v]
    mx, my = (n - 1) / 2, mean(ys)
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)


def accuracy(v, h=7):
    mom = mr = n = 0
    for t in range(20, len(v) - h):
        act = math.copysign(1, v[t + h] - v[t]) if v[t + h] != v[t] else 0
        trend = slope(v[t - 13:t + 1])
        rev = mean(v[t - 19:t + 1]) - v[t]
        if act and trend and rev:
            n += 1
            mom += math.copysign(1, trend) == act
            mr += math.copysign(1, rev) == act
    return (mom / n, mr / n) if n > 30 else (None, None)


def analyze(c, d, f, fb):
    v = [p[1] for p in d["hist"]]
    cur = d["live"][1]
    win = v[-LOOKBACK_DAYS:]
    rank = sum(x < cur for x in win) / len(win)
    sigma = std([math.log(v[i] / v[i - 1]) for i in range(max(1, len(v) - 180), len(v))])
    s14 = slope(v[-14:] + [cur])
    mom, mr = accuracy(v)
    model = "trend" if mom and mom >= 0.55 else "average" if mr and mr >= 0.55 else "random walk"
    fc7 = cur * math.exp(7 * s14) if model == "trend" else (cur + (mean(v[-20:]) - cur) * 0.5 if model == "average" else cur)
    sd7, sdn = sigma * math.sqrt(7), sigma * math.sqrt(14)
    kind = d.get("kind", "currency")
    return {"ccy": c, "kind": kind, "unit": "g" if kind == "metal" else c, "inv": 1 / cur if cur else None,
            "name": METAL_NAME.get(c, c), "cur": cur, "rank": rank, "lo": min(win), "hi": max(win), "ma30": mean(v[-30:]), "sigma": sigma,
            "trend_wk": math.exp(7 * s14) - 1, "model": model, "mom_acc": mom, "mr_acc": mr, "fc7": fc7,
            "r7": [fc7 * math.exp(-sd7), fc7 * math.exp(sd7)], "p_up": p_touch(0.005, sigma, 14),
            "f": f, "fb": fb, "be": 1 / ((1 - f / 100) * (1 - fb / 100)) - 1 if fb else None,
            "get": AMOUNT_SGD * (1 - f / 100) * cur, "send_only": c in SEND_ONLY and kind != "metal", "src": d["src"],
            "verdict": "good" if rank >= BUY_RANK else "weak" if rank <= 1 - BUY_RANK else "average"}


def fmt(v):
    return f"{v:,.{4 if v < 10 else 3 if v < 100 else 2}f}"


def both_ways(a):
    """Rates in both directions - what 1 SGD buys, and what one unit sells back for."""
    c = a["ccy"]
    if a["kind"] == "metal":
        return (f"1 g of {a['name'].lower()} costs S${a['inv']:,.2f} (1 oz S${a['inv'] * OZ_G:,.0f}); "
                f"S${AMOUNT_SGD:g} buys {a['get']:,.3f} g")
    return f"1 SGD = {fmt(a['cur'])} {c}, and 1 {c} = S${a['inv']:,.4f}"


# ------------------------------------------------------------------ forecasts, scored out of sample
MODEL = ROOT / "data" / "model.json"
def demo_ref(c, n=3000):
    rnd, lg = random.Random(c + "ref"), [0.0]
    for _ in range(n - 1):
        lg.append(lg[-1] + rnd.gauss(0, 0.0045))
    lvl, end = DEMO_LEVEL.get(c, 1.0), lg[-1]
    d, ds = date.today() - timedelta(days=int(n * 1.45)), []
    while len(ds) < n:
        if d.weekday() < 5:
            ds.append(d.isoformat())
        d += timedelta(days=1)
    return ds, [lvl * math.exp(x - end) for x in lg]
def model_cache(data, an):
    """Refit and re-score at most once a day; hourly runs reuse the stored scorecard."""
    if predict is None:
        return {"error": "predict.py is missing", "pairs": {}}
    cached = jload(MODEL, {})
    if (time.time() - cached.get("savedAt", 0) < MODEL_REFRESH_HOURS * 3600
            and cached.get("pairs") and cached.get("v") == getattr(predict, "VERSION", 1)):
        return cached
    pv = getattr(predict, "VERSION", 1)
    if pv < PREDICT_MIN_VERSION:
        print(f"  WARNING: predict.py is version {pv}, this watch.py expects {PREDICT_MIN_VERSION}. "
              f"The day-by-day forecast is switched off until predict.py is updated.")
    out = {"savedAt": time.time(), "v": pv, "needV": PREDICT_MIN_VERSION, "refYears": predict.REF_YEARS,
           "horizons": list(predict.HORIZONS), "pairs": {}}
    for c, d in data.items():
        if d.get("kind") == "metal" or c not in an:
            continue
        try:
            ds, vs = demo_ref(c) if DEMO else predict.ref_history(BASE, c)
        except Exception as e:
            out["pairs"][c] = {"error": str(e)[:140]}
            print(f"  {c} model: no reference history ({str(e)[:70]})")
            continue
        cost = (an[c]["f"] + (an[c]["fb"] or an[c]["f"])) / 100
        try:
            f = predict.forecast(c, vs, ds, cost)
            f["gap"] = predict.gap_vs_reference(d["hist"], ds, vs)
        except Exception as e:
            out["pairs"][c] = {"error": str(e)[:140]}
            continue
        f["refDays"] = len(vs)
        out["pairs"][c] = f
        g, sk = f.get("gap"), f.get("error", "")
        if "h" in f:
            sk = ", ".join(f"{h}d " + (f["h"][h]["model"] if f["h"][h]["trusted"] else "no skill") for h in predict.HORIZONS)
        print(f"  {c} model: {sk}" + (f" | Wise vs ECB median {g['median']:+.3f}%" if g else ""))
    MODEL.parent.mkdir(exist_ok=True)
    MODEL.write_text(json.dumps(out), encoding="utf-8")
    return out
def fc_of(models, c, h=28):
    f = (models.get("pairs") or {}).get(c) or {}
    hs = f.get("h") or {}
    return hs.get(h) or hs.get(str(h))
# ------------------------------------------------------------------ what each hop really costs, each way
PAIRFEES = ROOT / "data" / "fees.json"
PAIRF = {}
def pair_fees(an, wanted):
    """Wise's own fee for each direction. A->B is not the mirror of B->A, so both are measured."""
    global PAIRF
    PAIRF = jload(PAIRFEES, {})
    if DEMO:
        return PAIRF
    now, done = time.time(), 0
    for k in wanted:
        if done >= PAIR_FEES_PER_RUN:
            break
        if k in PAIRF and now - PAIRF[k].get("at", 0) < 7 * 86400:
            continue
        a, b = k.split(">")
        if a not in an and a != BASE:
            continue
        amt = AMOUNT_SGD if a == BASE else round(AMOUNT_SGD * an[a]["cur"], 2)
        q = wise_fee(a, b, max(1.0, amt))
        done += 1
        if q is not None:
            PAIRF[k] = {"pct": q, "at": now}
    if done:
        PAIRFEES.parent.mkdir(exist_ok=True)
        PAIRFEES.write_text(json.dumps(PAIRF, indent=1), encoding="utf-8")
    return PAIRF
def fee_ab(a, b, an):
    """Percent charged to turn a into b, measured where possible."""
    if a == b:
        return 0.0
    k = PAIRF.get(f"{a}>{b}")
    if k:
        return k["pct"]
    if a == BASE:
        return an[b]["f"]
    if b == BASE:
        return an[a]["fb"] or an[a]["f"]
    return max(an[a]["fb"] or an[a]["f"], an[b]["f"])
def fee_measured(a, b):
    return f"{a}>{b}" in PAIRF
# ------------------------------------------------------------------ a 28-day plan across every route
def rate_path(c, an, models, days):
    """Expected units of c per 1 SGD for each day ahead."""
    if c == BASE:
        return [1.0] * (days + 1)
    cur = an[c]["cur"]
    f = (models.get("pairs") or {}).get(c) or {}
    pth = f.get("path") or []
    if not pth:
        return [cur] * (days + 1)
    by = {int(p["d"]): float(p["v"]) for p in pth}
    out, last = [], cur
    for d in range(days + 1):
        last = by.get(d, last)
        out.append(last)
    return out
def plan_route(start, amount, an, models, days=PLAN_DAYS, flat=False):
    """Best sequence of conversions to hold the most SGD at the end. Backwards induction."""
    codes = [BASE] + [c for c in an if an[c]["kind"] != "metal" and not an[c]["send_only"]]
    codes = list(dict.fromkeys(codes))
    r = {c: ([1.0] * (days + 1) if c == BASE else
             ([an[c]["cur"]] * (days + 1) if flat else rate_path(c, an, models, days))) for c in codes}
    fee = {(a, b): fee_ab(a, b, an) / 100 for a in codes for b in codes if a != b}
    V = {c: (1.0 if c == BASE else (1 - fee[(c, BASE)]) / r[c][days]) for c in codes}
    act = [{} for _ in range(days + 1)]
    for d in range(days - 1, -1, -1):
        nv = {}
        for c in codes:
            best, who = V[c], None
            for b in codes:
                if b == c:
                    continue
                got = (1 - fee[(c, b)]) * r[b][d] / r[c][d] * V[b]
                if got > best * (1 + PLAN_HOP_MARGIN_PCT / 100):
                    best, who = got, b
            nv[c], act[d][c] = best, who
        V = nv
    steps, c, amt, today = [], start, amount, datetime.now(SGT).date()
    for d in range(days):
        b = act[d].get(c)
        if b and b != c:
            got = amt * (1 - fee[(c, b)]) * r[b][d] / r[c][d]
            steps.append({"day": d, "date": (today + timedelta(days=d)).isoformat(), "from": c, "to": b,
                          "fee": fee[(c, b)] * 100, "measured": fee_measured(c, b),
                          "amount": round(amt, 4), "gets": round(got, 4),
                          "rate": r[b][d] / r[c][d], "sgd": round(got / r[b][d], 2)})
            amt, c = got, b
    end_sgd = amt * (1 - (fee[(c, BASE)] if c != BASE else 0)) / r[c][days]
    return {"start": start, "amount": amount, "steps": steps, "end_sgd": end_sgd, "ccy_end": c}
def replay_flat(p, an):
    """The same hops, if rates never move: what the plan costs in fees alone."""
    amt, c = p["amount"], p["start"]
    rate_of = lambda x: 1.0 if x == BASE else an[x]["cur"]
    for st in p["steps"]:
        b = st["to"]
        amt = amt * (1 - fee_ab(c, b, an) / 100) * rate_of(b) / rate_of(c)
        c = b
    return amt * (1 - (fee_ab(c, BASE, an) / 100 if c != BASE else 0)) / rate_of(c)
def make_plans(an, models):
    held = [(h["ccy"], h["amount"]) for h in HOLDINGS
            if h["ccy"] in an and an[h["ccy"]]["kind"] != "metal"] or [(BASE, float(AMOUNT_SGD))]
    out = []
    for c, amount in held:
        if c != BASE and c not in an:
            continue
        p = plan_route(c, amount, an, models)
        now_sgd = amount * (1 - (fee_ab(c, BASE, an) / 100 if c != BASE else 0)) / (1 if c == BASE else an[c]["cur"])
        do_nothing = amount * (1 - (fee_ab(c, BASE, an) / 100 if c != BASE else 0)) / (
            1 if c == BASE else rate_path(c, an, models, PLAN_DAYS)[PLAN_DAYS])
        p.update({"now_sgd": now_sgd, "do_nothing": do_nothing, "if_flat": replay_flat(p, an),
                  "gain_pct": (p["end_sgd"] / do_nothing - 1) * 100 if do_nothing else 0,
                  "flat_cost_pct": (replay_flat(p, an) / now_sgd - 1) * 100 if now_sgd else 0,
                  "trusted": any(((models.get("pairs") or {}).get(s["to"]) or {}).get("trusted_any")
                                 for s in p["steps"]) if p["steps"] else False})
        out.append(p)
    return out
# ------------------------------------------------------------------ forecasts you paste in from other sites
EXT = []
def ext_for(c, an):
    """Forecasts for one currency, each as units per 1 SGD, soonest first."""
    out = []
    for f in EXT:
        if f.get("ccy") != c:
            continue
        try:
            r = float(f["rate"])
            d = date.fromisoformat(f["date"])
        except (KeyError, ValueError, TypeError):
            continue
        if f.get("dir") == "sgd_per_unit" and r:
            r = 1 / r
        out.append({**f, "per_sgd": r, "days": (d - datetime.now(SGT).date()).days})
    return sorted(out, key=lambda x: x["days"])
def score_forecasts(an):
    """Mark every expired forecast against what happened, and against assuming no change."""
    per, rows = {}, []
    today = datetime.now(SGT).date()
    for f in EXT:
        try:
            r, d = float(f["rate"]), date.fromisoformat(f["date"])
        except (KeyError, ValueError, TypeError):
            continue
        if f.get("dir") == "sgd_per_unit" and r:
            r = 1 / r
        c = f.get("ccy")
        if d > today or c not in an or not f.get("spot"):
            continue
        actual, spot = an[c]["cur"], float(f["spot"])
        err, base = abs(r / actual - 1), abs(spot / actual - 1)
        rows.append({"src": f.get("src", "?"), "ccy": c, "date": f["date"], "pred": r, "actual": actual,
                     "err_pct": err * 100, "rw_pct": base * 100,
                     "right_way": (r > spot) == (actual > spot) if actual != spot else None})
        p = per.setdefault(f.get("src", "?"), {"n": 0, "err": 0.0, "rw": 0.0, "dir": 0, "dirn": 0})
        p["n"] += 1
        p["err"] += err
        p["rw"] += base
        if rows[-1]["right_way"] is not None:
            p["dirn"] += 1
            p["dir"] += 1 if rows[-1]["right_way"] else 0
    for k, p in per.items():
        p["err_pct"] = p["err"] / p["n"] * 100
        p["rw_pct"] = p["rw"] / p["n"] * 100
        p["skill"] = 1 - p["err"] / p["rw"] if p["rw"] else 0.0
        p["dir_pct"] = (p["dir"] / p["dirn"] * 100) if p["dirn"] else None
        p["trusted"] = p["n"] >= 5 and p["skill"] >= 0.05 and (p["dir_pct"] or 0) >= 55
    return {"sources": per, "rows": rows[-40:]}
# ------------------------------------------------------------------ how past alerts actually turned out
ALERTS = ROOT / "data" / "alerts.json"
def log_alert(key, c, rate, cost):
    a = jload(ALERTS, [])
    a.append({"ts": time.time(), "key": key, "ccy": c, "rate": rate, "cost": cost})
    ALERTS.parent.mkdir(exist_ok=True)
    ALERTS.write_text(json.dumps(a[-500:]), encoding="utf-8")
def score_alerts(an):
    """Every past buy alert, marked against what the rate actually did, net of the round trip."""
    a, now, out = jload(ALERTS, []), time.time(), {}
    for h in (7, 14, 28):
        res = [x["rate"] / an[x["ccy"]]["cur"] - 1 - x["cost"]
               for x in a if now - x["ts"] >= h * 86400 and x["ccy"] in an]
        if res:
            out[str(h)] = {"n": len(res), "won": sum(1 for r in res if r > 0),
                           "avg_pct": sum(res) / len(res) * 100, "total_pct": sum(res) * 100}
    out["open"] = len([x for x in a if now - x["ts"] < 28 * 86400])
    out["total"] = len(a)
    return out
# ------------------------------------------------------------------ wallet (holdings + alerts, edited from the dashboard)
WALLET = ROOT / "wallet.json"


def load_wallet():
    global HOLDINGS, TARGETS, SELL_TARGETS, EXT
    w = jload(WALLET, None)
    if isinstance(w, dict):
        HOLDINGS, TARGETS = list(w.get("holdings", [])), dict(w.get("targets", {}))
        SELL_TARGETS = dict(w.get("sellTargets", {}))
        EXT = list(w.get("forecasts", []))


def b36(n):
    d = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = d[r] + out
    return out or "0"


def wallet_request():
    """Apply a dashboard request (a GitHub issue opened by the repo owner) to wallet.json."""
    f = {}
    for line in os.environ.get("ISSUE_BODY", "").splitlines():
        if ":" in line:
            k, v = line.strip().strip("`").split(":", 1)
            f[k.strip().lower()] = v.strip().strip("`")
    w = jload(WALLET, {})
    w.setdefault("holdings", [])
    w.setdefault("targets", {})
    act, ccy = f.get("action", "").lower(), f.get("ccy", "").upper()
    try:
        if act == "add":
            try:
                amount, sgd = float(f["amount"]), float(f["sgd"])
                d = f.get("date") or datetime.now(SGT).date().isoformat()
                date.fromisoformat(d)
            except (KeyError, ValueError):
                raise ValueError("amount, SGD paid and date must be filled in correctly")
            if not (re.fullmatch("[A-Z]{3}", ccy) and amount > 0 and sgd > 0):
                raise ValueError("currency, amount and SGD paid must be valid")
            n = int(time.time())
            while any(x.get("id") == b36(n) for x in w["holdings"]):
                n += 1
            h = {"id": b36(n), "ccy": ccy, "amount": round(amount, 4), "sgd": round(sgd, 2), "date": d}
            if f.get("note"):
                h["note"] = f["note"][:60]
            w["holdings"].append(h)
            msg = f"Added {amount:g} {ccy} (paid S${sgd:g}, {d})."
        elif act == "remove":
            keep = [h for h in w["holdings"] if h.get("id") != f.get("id")] if f.get("id") else w["holdings"]
            if len(keep) == len(w["holdings"]) and ccy:        # no id match, fall back to the currency
                keep = [h for h in w["holdings"] if h.get("ccy") != ccy]
            if len(keep) == len(w["holdings"]):
                raise ValueError("no matching holding (already removed?)")
            msg = f"Removed {len(w['holdings']) - len(keep)} holding(s). Nice trade."
            w["holdings"] = keep
        elif act == "switch":
            to = (f.get("to") or "").upper()
            if not re.fullmatch("[A-Z]{3}", to):
                raise ValueError("'to' must be a 3-letter currency code")
            hit = [h for h in w["holdings"] if h.get("id") == f.get("id")] or \
                  [h for h in w["holdings"] if h.get("ccy") == ccy]
            if not hit:
                raise ValueError("no matching holding to switch")
            try:
                amount = float(f["amount"])
            except (KeyError, ValueError):
                raise ValueError("fill in the amount of " + to + " you received")
            if amount <= 0:
                raise ValueError("amount must be positive")
            h = hit[0]
            msg = f"Switched {h['amount']:g} {h['ccy']} into {amount:g} {to}. Your S${h.get('sgd', 0):g} cost carries over."
            h["note"] = f"was {h['amount']:g} {h['ccy']}"
            h["ccy"], h["amount"] = to, round(amount, 4)
        elif act == "selltarget":
            if not re.fullmatch("[A-Z]{3}", ccy):
                raise ValueError("currency must be a 3-letter code")
            w.setdefault("sellTargets", {})
            if f.get("rate"):
                if float(f["rate"]) <= 0:
                    raise ValueError("rate must be positive")
                w["sellTargets"][ccy] = float(f["rate"])
                msg = f"Sell alert set: email when 1 {ccy} sells back for at least S${float(f['rate']):g}."
            else:
                w["sellTargets"].pop(ccy, None)
                msg = f"Sell alert for {ccy} removed."
        elif act == "reset":
            n = len(w.get("holdings", []))
            w["holdings"] = []
            msg = f"Wallet cleared: {n} holding(s) removed. Alerts and forecasts were kept."
        elif act == "forecast":
            try:
                r, d = float(f["rate"]), date.fromisoformat(f["date"])
            except (KeyError, ValueError):
                raise ValueError("needs a rate and a date like 2027-01-20")
            if not (re.fullmatch("[A-Z]{3}", ccy) and r > 0):
                raise ValueError("needs a 3-letter currency and a positive rate")
            if d <= datetime.now(SGT).date():
                raise ValueError("the forecast date must be in the future")
            w.setdefault("forecasts", [])
            n = int(time.time())
            while any(x.get("id") == b36(n) for x in w["forecasts"]):
                n += 1
            w["forecasts"].append({"id": b36(n), "src": (f.get("src") or "my own")[:40], "ccy": ccy,
                                   "date": d.isoformat(), "rate": r, "dir": f.get("dir") or "per_sgd",
                                   "spot": float(f["spot"]) if f.get("spot") else None,
                                   "added": datetime.now(SGT).date().isoformat()})
            msg = f"Saved: {f.get('src') or 'my own'} expects {r:g} for {ccy} on {d}."
        elif act == "unforecast":
            keep = [x for x in w.get("forecasts", []) if x.get("id") != f.get("id")]
            if len(keep) == len(w.get("forecasts", [])):
                raise ValueError("no matching forecast")
            w["forecasts"] = keep
            msg = "Forecast removed."
        elif act == "target":
            if not re.fullmatch("[A-Z]{3}", ccy):
                raise ValueError("currency must be a 3-letter code")
            if f.get("rate"):
                if float(f["rate"]) <= 0:
                    raise ValueError("rate must be positive")
                w["targets"][ccy] = float(f["rate"])
                msg = f"Alert set: email when 1 SGD buys at least {float(f['rate']):g} {ccy}."
            else:
                w["targets"].pop(ccy, None)
                msg = f"Alert for {ccy} removed."
        else:
            raise ValueError("unknown action")
        WALLET.write_text(json.dumps(w, indent=1), encoding="utf-8")
        ok = True
    except (KeyError, ValueError) as e:
        msg, ok = f"Could not apply this request: {e}. Please try again from the dashboard.", False
    OUT.mkdir(exist_ok=True)
    (OUT / "wallet_result.md").write_text(("Done. " if ok else "") + msg + (" The dashboard will update in a minute or two." if ok else ""), encoding="utf-8")
    print(("OK: " if ok else "FAILED: ") + msg)


# ------------------------------------------------------------------ switching one currency straight into another
def cross_series(a, b, data):
    """How many b you get for one a, day by day (both come from SGD rates, so the fees cancel out)."""
    bm = {t // DAY_MS: v for t, v in data[b]["hist"]}
    out, last = [], None
    for t, av in data[a]["hist"]:
        last = bm.get(t // DAY_MS, last)
        if last and av:
            out.append(last / av)
    return out


def switch_options(h, an, data, fees):
    """Currencies worth moving this holding into right now, best first."""
    src = h["ccy"]
    if src not in an or an[src]["kind"] == "metal":
        return []
    out = []
    for to, a in an.items():
        if to == src or a["kind"] == "metal" or a["send_only"] or to not in data:
            continue
        ser = cross_series(src, to, data)
        if len(ser) < 60:
            continue
        now = an[to]["cur"] / an[src]["cur"]
        win = ser[-LOOKBACK_DAYS:]
        rank, avg = sum(x < now for x in win) / len(win), mean(win)
        fee = fees.get((src, to))
        if fee is None:
            fee = max(an[src]["fb"], a["f"])               # one hop, so one fee
        edge = now / avg - 1
        out.append({"to": to, "now": now, "rank": rank, "avg": avg, "fee": fee,
                    "edge": edge, "net": edge - fee / 100, "gets": h["amount"] * now * (1 - fee / 100)})
    return sorted(out, key=lambda o: -o["net"])


# ------------------------------------------------------------------ signals
def model_says(models, c, cost, want_up=True):
    """A trusted 28-day forecast whose expected move clears the round trip, or None."""
    f = fc_of(models, c, 28)
    if not f or not f.get("trusted"):
        return None
    mu = f["mu"]
    if (mu > 0) != want_up or abs(mu) < cost:
        return None
    sc = (f.get("scores") or {}).get("models", {}).get(f.get("model"), {})
    return (f"The 28-day model ({f['model']}) expects {mu:+.2%}, above the {cost:.2%} round trip. "
            f"On {(f.get('scores') or {}).get('n', 0)} out-of-sample tests it called the direction right "
            f"{sc.get('dir', 0):.0%} of the time (p={sc.get('p', 1):.3f}) and beat a random walk by "
            f"{sc.get('skill', 0):.1%}. Likely range {fmt(f['lo'])}-{fmt(f['hi'])}.")
def signals(an, data=None, fees=None, models=None):
    out, now, data, fees, models = [], datetime.now(SGT), data or {}, fees or {}, models or {}
    held = {h["ccy"] for h in HOLDINGS}
    proven = ALERT_MODE == "proven"
    for c, a in an.items():
        if a["kind"] == "metal" and not METAL_ALERTS:
            continue
        cheap = "cheaper" if a["kind"] == "metal" else "better"
        why = (f"{both_ways(a)} - {cheap} than {a['rank']:.0%} of the last {LOOKBACK_DAYS} days "
               f"(range S${1 / a['hi']:,.2f}-S${1 / a['lo']:,.2f} per gram). Dealer spread {a['f']:.2f}% each way."
               if a["kind"] == "metal" else
               f"{both_ways(a)}, better than {a['rank']:.0%} of the last {LOOKBACK_DAYS} days "
               f"(range {fmt(a['lo'])}-{fmt(a['hi'])}). Fee {a['f']:.2f}%.")
        mw = model_says(models, c, (a["f"] + (a["fb"] or a["f"])) / 100, want_up=False) if a["kind"] != "metal" else None
        if a["verdict"] == "good" and c not in held and (mw or not proven):
            if a["kind"] == "metal":
                out.append((f"BUY:{c}", f"Good time to buy {a['name'].lower()}",
                            why + f" Wise does not sell metals, so this is for whichever dealer you use."
                                  f" Selling back only pays once the price rises about {a['be']:.1%}."))
            elif a["send_only"]:
                out.append((f"SEND:{c}", f"Good day to send SGD to {c}", why))
            else:
                out.append((f"BUY:{c}", f"Buy {c} with SGD", why + f" To profit when converting back, the rate must drop {a['be']:.2%} "
                            f"({c} strengthening), after both fees. " + (mw or
                            "No model has shown out-of-sample skill on this pair, so this is a percentile rule only - "
                            "treat it as a coin flip that still costs you the fees.")))
        if a["kind"] == "metal" and a["verdict"] == "weak" and c in held:
            out.append((f"DEAR:{c}", f"{a['name']} is dearer than {1 - a['rank']:.0%} of the last {LOOKBACK_DAYS} days", why))
        if c in TARGETS and a["cur"] >= TARGETS[c]:
            out.append((f"TARGET:{c}", f"{c} hit your buy target {fmt(TARGETS[c])}", why))
        if c in SELL_TARGETS and a["kind"] != "metal":
            back = (1 - (a["fb"] or a["f"]) / 100) / a["cur"]
            if back >= SELL_TARGETS[c]:
                amtd = sum(h["amount"] for h in HOLDINGS if h["ccy"] == c)
                out.append((f"SELLTGT:{c}", f"{c} hit your sell target S${SELL_TARGETS[c]:g}",
                            f"1 {c} sells back for S${back:,.4f} after the {(a['fb'] or a['f']):.2f}% fee"
                            + (f", so your {amtd:,.4g} {c} is worth S${amtd * back:,.2f}." if amtd else ".")
                            + f" {both_ways(a)}."))
    for i, h in enumerate(HOLDINGS):
        a, hid = an.get(h["ccy"]), h.get("id", i)
        if not a:
            continue
        cost = h.get("sgd") or h["amount"] / (h.get("rate") or a["cur"]) / (1 - a["f"] / 100)
        back = h["amount"] * (1 - a["fb"] / 100) / a["cur"]
        pnl = back / cost - 1
        days = (now.date() - date.fromisoformat(h["date"])).days if h.get("date") else 0
        if a["kind"] == "metal" and not METAL_ALERTS:
            continue
        unit = f" {a['unit']} of {a['name'].lower()}" if a["kind"] == "metal" else f" {h['ccy']}"
        txt = (f"{h['amount']:,.4g}{unit} sells back for S${back:,.2f} now (paid S${cost:,.2f}, {pnl:+.2%} after fees). "
               f"{both_ways(a)}.")
        for o in switch_options(h, an, data, fees)[:1]:
            msw = model_says(models, o["to"], o["fee"] / 100, want_up=True)
            if o["rank"] >= BUY_RANK and o["net"] * 100 >= SWITCH_GAIN_PCT and (msw or not proven):
                out.append((f"SWITCH:{h['ccy']}>{o['to']}:{hid}",
                            f"Move your {h['ccy']} into {o['to']} ({o['net']:+.1%} vs its own average)",
                            f"1 {h['ccy']} buys {fmt(o['now'])} {o['to']} right now, better than {o['rank']:.0%} of the last "
                            f"{LOOKBACK_DAYS} days and {o['edge']:+.2%} above the {LOOKBACK_DAYS}-day average. Converting "
                            f"{h['amount']:,.4g} {h['ccy']} straight into {o['to']} costs one {o['fee']:.2f}% fee (going through "
                            f"SGD would cost two) and leaves about {o['gets']:,.2f} {o['to']}. Your S${cost:,.2f} cost carries "
                            f"over, so you are still in profit only once that sells back above S${cost:,.2f}. This is a bet "
                            f"that the {h['ccy']}/{o['to']} rate returns to its average - it may not. " + (msw or "")))
        if pnl * 100 >= TAKE_PROFIT_PCT:
            out.append((f"SELL:{h['ccy']}:{hid}", f"Sell {a['name'] if a['kind'] == 'metal' else h['ccy']} back to SGD: {pnl:+.2%}", txt))
        elif STOP_LOSS_PCT and pnl * 100 <= -STOP_LOSS_PCT:
            out.append((f"STOP:{h['ccy']}:{hid}", f"{h['ccy']} holding down {pnl:.2%}", txt))
        elif MAX_HOLD_DAYS and days >= MAX_HOLD_DAYS:
            out.append((f"OLD:{h['ccy']}:{hid}", f"Review {h['ccy']} held {days} days", txt))
    return out


# ------------------------------------------------------------------ email
def table(an, kind="currency"):
    rows = []
    for c, a in an.items():
        if a["kind"] != kind:
            continue
        col = "#16774a" if a["verdict"] == "good" else "#b1372b" if a["verdict"] == "weak" else "#56665f"
        word = ("buy now" if a["verdict"] == "good" else "dear - good to sell" if a["verdict"] == "weak" else "middling") \
            if kind == "metal" else a["verdict"]
        left = (f"<td>S${a['inv']:,.2f}/g</td><td>S${a['inv'] * OZ_G:,.0f}/oz</td>" if kind == "metal"
                else f"<td>{fmt(a['cur'])}</td><td>S${a['inv']:,.4f}</td>")
        rows.append(f"<tr><td><b>{a['name'] if kind == 'metal' else c}</b>{' (send)' if a['send_only'] else ''}</td>{left}"
                    f"<td>{a['rank']:.0%}</td><td style='color:{col}'>{word}</td>"
                    f"<td>{a['trend_wk']:+.2%}/wk</td><td>{a['f']:.2f}%</td></tr>")
    if not rows:
        return ""
    head = ("<th>Metal</th><th>1 gram</th><th>1 ounce</th><th>Cheaper than</th><th>Advice</th><th>Recent trend</th><th>Spread</th>"
            if kind == "metal" else
            "<th>Currency</th><th>1 SGD buys</th><th>1 unit sells for</th><th>Beats</th><th>Verdict</th><th>Recent trend</th><th>Fee</th>")
    return ("<table cellpadding='6' style='border-collapse:collapse;font:14px Arial;margin-bottom:14px'>"
            f"<tr style='background:#eef2f0'>{head}</tr>" + "".join(rows) + "</table>")


def tables(an):
    return table(an, "currency") + table(an, "metal")


def send(subject, html, attach=None):
    """Returns True if emailed (or saved in dry-run), False if it failed. Never raises."""
    clean = lambda v: "".join((v or "").split())   # drops spaces/newlines/non-breaking spaces from pasted secrets
    user, pw = clean(os.environ.get("EMAIL_USER")), clean(os.environ.get("EMAIL_PASS"))
    to = clean(os.environ.get("EMAIL_TO")) or user
    url = os.environ.get("DASHBOARD_URL") or (f"https://{os.environ['GITHUB_REPOSITORY'].split('/')[0]}.github.io/"
                                               f"{os.environ['GITHUB_REPOSITORY'].split('/')[1]}/" if os.environ.get("GITHUB_REPOSITORY") else "")
    body = (f"<div style='font:14px Arial;max-width:680px'>{html}"
            + (f"<p><a href='{url}'>Open the live dashboard</a></p>" if url else "")
            + "<p style='color:#777;font-size:12px'>Wise FX Watch. Signals are probabilities from past rates, not advice.</p></div>")
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = "FX Watch: " + subject, user or "fx-watch", to or "you"
    msg.set_content("Open this email in HTML view.")
    msg.add_alternative(body, subtype="html")
    if attach:
        msg.add_attachment(Path(attach).read_bytes(), maintype="text", subtype="html", filename="fx_dashboard.html")
    if DRY:
        OUT.mkdir(exist_ok=True)
        p = OUT / f"email_{int(time.time() * 1000)}.html"
        p.write_text(f"<h3>{msg['Subject']}</h3>{body}", encoding="utf-8")
        print(f"  dry run, email saved: {p.name}")
        return True
    if user and pw and smtp_send(msg, user, pw, subject):
        return True
    if github_issue(msg["Subject"], body):
        return True
    OUT.mkdir(exist_ok=True)
    p = OUT / f"email_{int(time.time() * 1000)}.html"
    p.write_text(f"<h3>{msg['Subject']}</h3>{body}", encoding="utf-8")
    print(f"  NOT DELIVERED (saved as {p.name}): set EMAIL_USER/EMAIL_PASS, or run inside GitHub Actions for GitHub notifications.")
    return False


def smtp_send(msg, user, pw, subject):
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    tries = [("ssl", int(os.environ["SMTP_PORT"]))] if os.environ.get("SMTP_PORT") else [("ssl", 465), ("starttls", 587)]
    for mode, port in tries:
        try:
            if mode == "ssl":
                c = smtplib.SMTP_SSL(host, port, timeout=30)
            else:
                c = smtplib.SMTP(host, port, timeout=30)
                c.starttls()
            with c:
                c.login(user, pw)
                c.send_message(msg)
            print(f"  emailed: {subject}")
            return True
        except smtplib.SMTPAuthenticationError as e:
            print(f"  EMAIL FAILED ({mode} {port}): {host} rejected the login ({e.smtp_code}). EMAIL_PASS must be a 16-character "
                  "Google App Password, and EMAIL_USER the Gmail address it was created for.")
            return False
        except Exception as e:
            print(f"  EMAIL FAILED ({mode} {port}): {type(e).__name__}: {e}")
    print("  -> mail server refused the connection (Google often blocks logins from GitHub's servers).")
    return False


def github_issue(title, body):
    """Fallback: open a GitHub issue assigned to (and mentioning) the repo owner. GitHub then emails the owner."""
    tok, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not (tok and repo):
        return False
    owner = repo.split("/")[0]
    data = json.dumps({"title": title, "body": body + f"<p>@{owner}</p>", "assignees": [owner], "labels": ["fx-watch"]}).encode()
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/issues", data=data, method="POST", headers={
        "Authorization": "Bearer " + tok, "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json", "User-Agent": "fx-watch"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            print(f"  notified via GitHub issue #{json.loads(r.read())['number']}: {title}")
        return True
    except urllib.error.HTTPError as e:
        print(f"  GITHUB NOTIFY FAILED: HTTP {e.code} {e.read()[:200]!r} (workflow needs 'issues: write' permission)")
    except Exception as e:
        print(f"  GITHUB NOTIFY FAILED: {e}")
    return False


# ------------------------------------------------------------------ outputs
def jload(p, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def dashboard(data, an, sigs, label, models=None, track=None, extsc=None, plans=None):
    note = ("Signals now: " + "; ".join(s[1] for s in sigs) + ".") if sigs else "No buy or sell signals right now."
    models, track, extsc, plans = models or {}, track or {}, extsc or {}, plans or []
    snap = {"app": "wise-fx-watch", "base": BASE, "savedAt": int(time.time() * 1000), "demo": DEMO, "label": label,
            "repo": os.environ.get("GITHUB_REPOSITORY", ""), "holdings": HOLDINGS, "targets": TARGETS,
            "sellTargets": SELL_TARGETS,
            "actions": [{"t": t, "x": x} for _, t, x in sigs],
            "takeProfit": TAKE_PROFIT_PCT, "maxHold": MAX_HOLD_DAYS, "buyRank": BUY_RANK, "switchGain": SWITCH_GAIN_PCT,
            "note": note + f" Checked {datetime.now(SGT):%d %b %H:%M} SGT; updates hourly.",
            "metalSpread": METAL_SPREAD_PCT, "ozGrams": OZ_G, "alertMode": ALERT_MODE,
            "models": models, "track": track, "ext": EXT, "extScore": extsc,
            "predictV": getattr(predict, "VERSION", 0) if predict else 0, "predictNeed": PREDICT_MIN_VERSION,
            "plans": plans, "planDays": PLAN_DAYS, "planMinGain": PLAN_MIN_GAIN_PCT, "pairFees": PAIRF,
            "gapNote": True,
            "currencies": {c: {"hist": d["hist"], "live": {"t": d["live"][0], "v": d["live"][1]},
                               "hold": an[c]["kind"] == "metal" or c not in SEND_ONLY,
                               "kind": an[c]["kind"], "name": an[c]["name"],
                               "fee": an[c]["f"], "feeBack": an[c]["fb"] or None} for c, d in data.items()}}
    js = json.dumps(snap).replace("</", "<\\/")
    head = ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta http-equiv="refresh" content="1800"><style>body{margin:0}[hidden]{display:none!important}</style>'
            f'<script>window.FX_SNAPSHOT={js}</script></head><body>')
    stamp = json.dumps({"savedAt": snap["savedAt"]})
    DATA.mkdir(exist_ok=True)
    (DATA / "stamp.json").write_text(stamp, encoding="utf-8")
    (DOCS / "data").mkdir(parents=True, exist_ok=True)
    (DOCS / "data" / "stamp.json").write_text(stamp, encoding="utf-8")
    page = head + (ROOT / "dashboard_template.html").read_text(encoding="utf-8") + "</body></html>"
    DOCS.mkdir(exist_ok=True)
    p = DOCS / "index.html"
    p.write_text(page, encoding="utf-8")
    # also at the repo root, so the dashboard shows whichever way GitHub Pages is configured
    (ROOT / "index.html").write_text(page, encoding="utf-8")
    (ROOT / ".nojekyll").write_text("", encoding="utf-8")
    return p


def run():
    DATA.mkdir(exist_ok=True)
    load_wallet()
    state = jload(DATA / "state.json", {"sent": {}, "active": {}, "fails": 0, "summary": ""})
    data, failed = {}, []
    for c in CURRENCIES:
        try:
            data[c] = load(c)
        except Exception as e:
            failed.append(c)
            print(f"  {c}: no data ({e})")
    if not data:
        state["fails"] += 1
        if state["fails"] == 3:
            send("can't reach any rate source", "<p>The last 3 checks couldn't load rates from Wise or the ECB fallback.</p>")
        (DATA / "state.json").write_text(json.dumps(state, indent=1))
        sys.exit(1)
    usd = data.get("USD")
    if METALS and not DEMO and not usd:
        try:
            usd = load("USD")
        except Exception as e:
            print(f"  USD needed for metal prices, but it failed ({e})")
    for m in METALS:
        try:
            data[m] = load_metal(m, usd["hist"] if usd else [])
        except Exception as e:
            failed.append(m)
            print(f"  {m}: no metal price ({e})")
    an = {}
    for c, d in data.items():
        f = fb = None
        if d.get("kind") == "metal":
            an[c] = analyze(c, d, METAL_SPREAD_PCT, METAL_SPREAD_PCT)
            a = an[c]
            print(f"  {c} ({a['name']}): S${a['inv']:,.2f}/g [{d['src']}] cheaper than {a['rank']:.0%}, {a['verdict']}")
            continue
        if d["src"] == "wise":
            f = wise_fee(BASE, c, AMOUNT_SGD)
            fb = None if c in SEND_ONLY else wise_fee(c, BASE, round(AMOUNT_SGD * d["live"][1], 2))
        an[c] = analyze(c, d, f or FEE_PCT.get(c, .6), 0 if c in SEND_ONLY else (fb or FEE_PCT.get(c, .6)))
        a = an[c]
        print(f"  {c}: {fmt(a['cur'])} [{d['src']}] beats {a['rank']:.0%}, {a['verdict']}, model {a['model']}")
    srcs = {d["src"] for d in data.values() if d.get("kind") != "metal"}
    label = "Demo (simulated)" if DEMO else "Live · Wise rates" if srcs == {"wise"} else "Partly ECB fallback"
    fees = {}
    if not DEMO:
        for h in HOLDINGS:
            for o in switch_options(h, an, data, {})[:2]:
                pair = (h["ccy"], o["to"])
                if pair not in fees:
                    q = wise_fee(pair[0], pair[1], round(h["amount"], 2))
                    if q:
                        fees[pair] = q
    models = model_cache(data, an)
    want = []
    for h in HOLDINGS:
        for b in an:
            if b != h["ccy"] and an.get(b, {}).get("kind") != "metal":
                want += [f"{h['ccy']}>{b}", f"{b}>{h['ccy']}"]
    want += [f"{BASE}>{c}" for c in an if an[c]["kind"] != "metal"]
    want += [f"{c}>{BASE}" for c in an if an[c]["kind"] != "metal" and not an[c]["send_only"]]
    pair_fees(an, list(dict.fromkeys(want)))
    plans = make_plans(an, models)
    for p in plans:
        tag = " -> ".join([p["start"]] + [s2["to"] for s2 in p["steps"]]) or p["start"]
        print(f"  plan {tag}: S${p['do_nothing']:.2f} doing nothing, S${p['end_sgd']:.2f} following it "
              f"({p['gain_pct']:+.2f}%), {len(p['steps'])} hop(s)")
    track = score_alerts(an)
    extsc = score_forecasts(an)
    for c, a in an.items():
        for f in ext_for(c, an):
            if f["days"] >= 0 and not f.get("spot"):
                for x in EXT:
                    if x.get("id") == f.get("id"):
                        x["spot"] = a["cur"]
    if EXT:
        w = jload(WALLET, {})
        w["forecasts"] = EXT
        WALLET.write_text(json.dumps(w, indent=1), encoding="utf-8")
    sigs = signals(an, data, fees, models)
    dash = dashboard(data, an, sigs, label, models, track, extsc, plans)

    now, nowts = datetime.now(SGT), time.time()
    with open(DATA / "rates.csv", "a", newline="") as fh:
        w = csv.writer(fh)
        for c, d in data.items():
            w.writerow([now.isoformat(timespec="minutes"), c, d["live"][1], d["src"]])
    new = [s for s in sigs if not state["active"].get(s[0]) or nowts - state["sent"].get(s[0], 0) >= COOLDOWN_HOURS * 3600]
    if new:
        ccys = {k.split(":")[1] for k, _, _ in new}
        ok = send(" | ".join(t for _, t, _ in new), "".join(f"<h2 style='font:600 18px Arial'>{t}</h2><p>{x}</p>" for _, t, x in new)
                  + tables({c: an[c] for c in an if c in ccys}))
        if ok:
            with open(DATA / "signals.csv", "a", newline="") as fh:
                for k, t, _ in new:
                    state["sent"][k] = nowts
                    csv.writer(fh).writerow([now.isoformat(timespec="minutes"), k, t])
                    c = k.split(":")[1].split(">")[0]
                    if k.startswith("BUY:") and c in an and an[c]["kind"] != "metal":
                        log_alert(k, c, an[c]["cur"], (an[c]["f"] + (an[c]["fb"] or an[c]["f"])) / 100)
    state["active"] = {k: True for k, _, _ in sigs if k in state["sent"] or k not in {n[0] for n in new}}
    if srcs != {"wise"} and not DEMO and state.get("warned_src") != str(now.date()):
        if send("Wise unreachable, using ECB fallback", "<p>Wise didn't answer, so these rates are ECB reference rates (close to Wise, "
                "not identical). If this repeats, run watch.py on your own PC instead.</p>"):
            state["warned_src"] = str(now.date())
    if SUMMARY_HOUR_SGT is not None and now.hour >= SUMMARY_HOUR_SGT and state.get("summary") != str(now.date()):
        lines = "".join(f"<li>{t}: {x}</li>" for _, t, x in sigs) or "<li>No buy or sell signals today.</li>"
        rec = "".join(f"<li>{v['n']} alerts have run {h} days: {v['won']} made money, average "
                      f"{v['avg_pct']:+.2f}% after fees.</li>" for h, v in track.items() if isinstance(v, dict))
        lines += ("<li><b>Track record so far</b><ul>" + rec + "</ul></li>") if rec else ""
        if send(f"daily summary {now:%d %b}", f"<h2 style='font:600 18px Arial'>Rates at {now:%H:%M} SGT</h2><ul>{lines}</ul>{tables(an)}"
                f"<p style='color:#555'>Beats = share of the last {LOOKBACK_DAYS} days with a worse rate. Likely in 7d = 68% range.</p>", dash):
            state["summary"] = str(now.date())
    state["fails"] = 0
    (DATA / "state.json").write_text(json.dumps(state, indent=1))
    (DATA / "latest.json").write_text(json.dumps({c: {k: v for k, v in a.items()} for c, a in an.items()}, indent=1))
    print(f"Done: {len(sigs)} signal(s), dashboard {dash}")


def main():
    global DEMO, DRY
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--loop", action="store_true", help="repeat every hour")
    ap.add_argument("--test-email", action="store_true", help="send one test email and stop")
    ap.add_argument("--wallet-issue", action="store_true", help="apply a wallet request from env ISSUE_BODY (used by GitHub Actions)")
    a = ap.parse_args()
    DEMO, DRY = a.demo, a.dry_run
    if a.wallet_issue:
        wallet_request()
        return
    if a.test_email:
        ok = send("test email", "<h2 style='font:600 18px Arial'>It works</h2><p>Your FX Watch email settings are correct.</p>")
        sys.exit(0 if ok else 1)
    while True:
        print(f"Check at {datetime.now(SGT):%Y-%m-%d %H:%M} SGT")
        try:
            run()
        except SystemExit:
            if not a.loop:
                raise
        if not a.loop:
            break
        time.sleep(3600)


if __name__ == "__main__":
    main()
