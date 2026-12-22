"""Forecasting for FX Watch, scored out of sample before it is ever believed.
Nothing here is allowed to drive an alert unless it beat a random walk on data it
never saw during fitting. Most of the time it will not, and then it says so.
Run `python predict.py` on its own to print the scorecard for every pair.
"""
import json, math, time, urllib.error, urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
VERSION = 5
PLAN_DAYS = 28
HORIZONS = tuple(range(1, PLAN_DAYS + 1))
KEY_HORIZONS = (7, 14, 28)
REF_YEARS = 12
MIN_TRAIN = 500
MIN_INDEP = 30
MIN_SKILL = 0.03
MIN_DIR = 0.55
MAX_P = 0.05
STABLE_HALVES = True
RIDGE_ALPHA = 1.0
EVENT_DATES = []
EVENT_VOL_MULT = 1.12
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
ROOT = Path(__file__).parent
DAY = 86400.0
def _get(url, tries=3):
    err = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            err = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"{url.split('?')[0]}: {err}")
def ref_history(base, quote, years=REF_YEARS):
    """Daily ECB reference rates, quote per 1 base, oldest first."""
    end, start = date.today(), date.today() - timedelta(days=int(365.25 * years))
    for host in ("https://api.frankfurter.dev/v1", "https://api.frankfurter.app"):
        try:
            raw = _get(f"{host}/{start}..{end}?from={base}&to={quote}", 2)
        except RuntimeError:
            continue
        rows = sorted((d, float(r[quote])) for d, r in raw.get("rates", {}).items() if quote in r)
        if len(rows) > 400:
            return [d for d, _ in rows], [v for _, v in rows]
    raise RuntimeError(f"no reference history for {base}/{quote}")
def gap_vs_reference(wise_hist, ref_dates, ref_vals):
    """How far Wise's rate sits from the ECB reference rate on the same day, in percent."""
    ref = dict(zip(ref_dates, ref_vals))
    diffs = []
    for t, v in wise_hist:
        d = datetime.fromtimestamp(t / 1000, timezone.utc).date().isoformat()
        if d in ref and ref[d]:
            diffs.append((v / ref[d] - 1) * 100)
    if len(diffs) < 10:
        return None
    diffs.sort()
    n = len(diffs)
    return {"n": n, "mean": sum(diffs) / n, "median": diffs[n // 2],
            "p95": diffs[min(n - 1, int(n * 0.95))], "p05": diffs[int(n * 0.05)],
            "worst": max(diffs, key=abs)}
def _std(a):
    n = len(a)
    if n < 2:
        return 0.0
    m = sum(a) / n
    return math.sqrt(sum((x - m) ** 2 for x in a) / (n - 1))
def build(vals, dates_iso, h):
    """Feature rows and the h-day-ahead log return, using only information up to each row."""
    lg = [math.log(v) for v in vals]
    rets = [0.0] + [lg[i] - lg[i - 1] for i in range(1, len(lg))]
    X, Y, idx = [], [], []
    for i in range(252, len(vals) - h):
        win = lg[i - 251:i + 1]
        r = lambda k: lg[i] - lg[i - k]
        def z(k):
            w = lg[i - k + 1:i + 1]
            s = _std(w)
            return (lg[i] - sum(w) / k) / s if s else 0.0
        v20, v60 = _std(rets[i - 19:i + 1]), _std(rets[i - 59:i + 1])
        lo, hi = min(win), max(win)
        mth = int(dates_iso[i][5:7])
        X.append([1.0, r(1), r(5), r(20), r(60), r(120), z(20), z(60), z(120),
                  v20 * 100, v60 * 100, (v20 / v60 - 1) if v60 else 0.0,
                  (lg[i] - lo) / (hi - lo) - 0.5 if hi > lo else 0.0,
                  math.sin(2 * math.pi * mth / 12), math.cos(2 * math.pi * mth / 12)])
        Y.append(lg[i + h] - lg[i])
        idx.append(i)
    return X, Y, idx
def _solve(A, b):
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(M[r][c]))
        if abs(M[p][c]) < 1e-12:
            return None
        M[c], M[p] = M[p], M[c]
        pv = M[c][c]
        for r in range(c + 1, n):
            f = M[r][c] / pv
            if f:
                for k in range(c, n + 1):
                    M[r][k] -= f * M[c][k]
    w = [0.0] * n
    for c in range(n - 1, -1, -1):
        s = M[c][n] - sum(M[c][k] * w[k] for k in range(c + 1, n))
        w[c] = s / M[c][c]
    return w
class Gram:
    """Running X'X and X'y, so walking forward costs one pass over the data."""
    def __init__(self, p):
        self.p = p
        self.G = [[0.0] * p for _ in range(p)]
        self.c = [0.0] * p
        self.n = 0
    def add(self, x, y):
        self.n += 1
        for a in range(self.p):
            xa = x[a]
            if xa:
                row = self.G[a]
                for b in range(a, self.p):
                    row[b] += xa * x[b]
                self.c[a] += xa * y
    def fit(self, alpha=RIDGE_ALPHA):
        p = self.p
        if self.n < MIN_TRAIN:
            return None
        A = [[self.G[min(a, b)][max(a, b)] for b in range(p)] for a in range(p)]
        tr = sum(A[i][i] for i in range(1, p)) / max(1, p - 1)
        for i in range(1, p):
            A[i][i] += alpha * tr / max(1.0, math.sqrt(self.n))
        return _solve(A, self.c)
def _pred(w, x):
    return sum(wi * xi for wi, xi in zip(w, x)) if w else 0.0
def _ncdf(z):
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))
def _binom_p(hits, n):
    """One-sided probability of getting at least this many right by chance. Exact when small."""
    if n <= 0:
        return 1.0
    if n > 300:
        z = (hits - 0.5 - n / 2) / math.sqrt(n / 4)
        return max(0.0, min(1.0, 1 - _ncdf(z)))
    return min(1.0, sum(math.comb(n, k) for k in range(max(0, hits), n + 1)) / float(1 << n))
def walk_forward(vals, dates_iso, h, cost=0.009, built=None):
    """Fit on the past only, predict forward, keep test points h days apart so they are independent."""
    X, Y, idx = built or build(vals, dates_iso, h)
    n = len(Y)
    if n < MIN_TRAIN + 4 * h:
        return None
    p = len(X[0])
    block = max(h, 60)
    start = max(MIN_TRAIN, int(n * 0.5))
    g = Gram(p)
    fed = 0
    rows = []
    s = start
    while s < n:
        while fed < s - h:
            g.add(X[fed], Y[fed])
            fed += 1
        w = g.fit()
        for j in range(s, min(s + block, n), h):
            rows.append((_pred(w, X[j]), Y[j], X[j][4], X[j][7]))
        s += block
    if len(rows) < 10:
        return None
    mae_rw = sum(abs(y) for _, y, _, _ in rows) / len(rows)
    out = {"n": len(rows), "mae_rw": mae_rw, "models": {}}
    cands = {"ridge": [r[0] for r in rows],
             "momentum": [0.3 * r[2] for r in rows],
             "mean reversion": [-0.004 * r[3] for r in rows]}
    half = len(rows) // 2
    def part(preds, lo, hi):
        rr = [(q, rows[k][1]) for k, q in enumerate(preds) if lo <= k < hi]
        if not rr:
            return {"skill": 0.0, "acted": 0, "dir": 0.0, "p": 1.0, "net_pct": 0.0}
        base = sum(abs(y) for _, y in rr) / len(rr)
        mae = sum(abs(y - q) for q, y in rr) / len(rr)
        acted = [(q, y) for q, y in rr if abs(q) > cost / 2]
        hits = sum(1 for q, y in acted if (q > 0) == (y > 0))
        net = sum((y if q > 0 else -y) - cost for q, y in acted)
        return {"skill": 1 - mae / base if base else 0.0, "acted": len(acted),
                "dir": hits / len(acted) if acted else 0.0, "p": _binom_p(hits, len(acted)),
                "net_pct": net * 100, "per_trade_pct": (net / len(acted) * 100) if acted else 0.0}
    for name, preds in cands.items():
        m = part(preds, 0, len(rows))
        m["first_half"], m["second_half"] = part(preds, 0, half), part(preds, half, len(rows))
        out["models"][name] = m
    best, bs = None, None
    lim = MAX_P / len(cands)
    for name, m in out["models"].items():
        ok = (out["n"] >= MIN_INDEP and m["skill"] >= MIN_SKILL and m["acted"] >= 10
              and m["dir"] >= MIN_DIR and m["p"] <= lim and m["net_pct"] > 0)
        if ok and STABLE_HALVES:
            ok = all(m[k]["skill"] > 0 and m[k]["dir"] >= 0.5 and m[k]["net_pct"] > 0
                     for k in ("first_half", "second_half"))
        m["trusted"] = ok
        if ok and (bs is None or m["skill"] > bs):
            best, bs = name, m["skill"]
    out["best"] = best
    out["trusted"] = best is not None
    top = max(out["models"].items(), key=lambda kv: kv[1]["skill"])
    out["top"] = top[0]
    m = top[1]
    if best:
        out["reason"] = ""
    elif out["n"] < MIN_INDEP:
        out["reason"] = f"only {out['n']} independent tests, need {MIN_INDEP}"
    elif m["skill"] < MIN_SKILL:
        out["reason"] = f"best model beat a random walk by only {m['skill']:.1%}"
    elif m["acted"] < 10:
        out["reason"] = "almost never predicted a move bigger than the fees"
    elif m["dir"] < MIN_DIR:
        out["reason"] = f"got the direction right {m['dir']:.0%} of the time, near a coin flip"
    elif m["p"] > MAX_P / len(cands):
        out["reason"] = f"could be luck (p={m['p']:.2f})"
    elif m["net_pct"] <= 0:
        out["reason"] = "lost money after fees in testing"
    else:
        out["reason"] = "worked in one half of the test period but not the other"
    return out
def vol_by_month(vals, dates_iso):
    lg = [math.log(v) for v in vals]
    by = {}
    for i in range(1, len(lg)):
        by.setdefault(int(dates_iso[i][5:7]), []).append(abs(lg[i] - lg[i - 1]))
    allm = [x for v in by.values() for x in v]
    base = sum(allm) / len(allm) if allm else 0.0
    return {m: (sum(v) / len(v) / base if base else 1.0) for m, v in by.items() if len(v) > 30}
def event_mult(start_day, days):
    hits = sum(1 for d in EVENT_DATES
               if 0 <= (date.fromisoformat(d) - start_day).days < days)
    return min(1.5, EVENT_VOL_MULT ** hits)
def forecast(code, vals, dates_iso, cost=0.009, horizons=HORIZONS):
    """Scorecard plus a forward view. mu is zero unless a model earned the right to move it."""
    if len(vals) < MIN_TRAIN + 300:
        return {"ccy": code, "error": f"only {len(vals)} days of history, need about {MIN_TRAIN + 300}"}
    lg = [math.log(v) for v in vals]
    rets = [lg[i] - lg[i - 1] for i in range(max(1, len(lg) - 180), len(lg))]
    sd = _std(rets)
    vm = vol_by_month(vals, dates_iso)
    today = date.today()
    out = {"ccy": code, "cur": vals[-1], "sigma_day": sd, "vol_month": vm, "h": {}}
    for h in horizons:
        built = build(vals, dates_iso, h)
        sc = walk_forward(vals, dates_iso, h, cost, built)
        mu = mu_raw = 0.0
        if sc:
            X, Y, _ = built
            g = Gram(len(X[0]))
            for x, y in zip(X, Y):
                g.add(x, y)
            w = g.fit()
            pick = sc["best"] or sc.get("top") or "ridge"
            if pick == "ridge":
                mu_raw = _pred(w, X[-1])
            elif pick == "momentum":
                mu_raw = 0.3 * X[-1][4]
            else:
                mu_raw = -0.004 * X[-1][7]
            mu_raw = max(-0.1, min(0.1, mu_raw))
            if sc["trusted"]:
                mu = mu_raw
        seas = sum(vm.get(((today.month - 1 + k // 30) % 12) + 1, 1.0) for k in range(0, h, 30))
        seas = seas / max(1, len(range(0, h, 30)))
        sig = sd * math.sqrt(h) * seas * event_mult(today, h)
        row = {"mu": mu, "mu_raw": mu_raw, "model_raw": (sc or {}).get("best") or (sc or {}).get("top") or "",
               "sigma": sig, "lo": vals[-1] * math.exp(mu - sig), "hi": vals[-1] * math.exp(mu + sig),
               "mid": vals[-1] * math.exp(mu), "trusted": bool(sc and sc["trusted"]),
               "model": (sc or {}).get("best") or "random walk"}
        if h in KEY_HORIZONS:
            row.update({"scores": sc, "vol_season": seas, "event_mult": event_mult(today, h)})
        elif sc:
            row["n"], row["reason"] = sc["n"], sc.get("reason", "")
        out["h"][h] = row
    hs = sorted(out["h"])
    lg_of = dict([(0, 0.0)] + [(h, out["h"][h]["mu_raw"]) for h in hs])
    path = []
    for d in sorted(lg_of):
        lg, sdp = lg_of[d], sd * math.sqrt(d)
        path.append({"d": d, "v": round(vals[-1] * math.exp(lg), 8),
                     "lo": round(vals[-1] * math.exp(lg - sdp), 8),
                     "hi": round(vals[-1] * math.exp(lg + sdp), 8),
                     "t": bool(out["h"].get(d, {}).get("trusted"))})
    out["path"] = path
    out["trusted_any"] = any(out["h"][h]["trusted"] for h in hs)
    return out
def main():
    import sys
    pairs = sys.argv[1:] or ["USD", "EUR", "GBP", "AUD", "JPY", "MYR", "INR"]
    print(f"{'pair':6} {'h':>3} {'n':>4} {'best model':15} {'skill':>7} {'dir':>6} {'p':>7} {'net%':>8}")
    for c in pairs:
        try:
            d, v = ref_history("SGD", c)
        except RuntimeError as e:
            print(f"{c:6} {e}")
            continue
        f = forecast(c, v, d)
        if "error" in f:
            print(f"{c:6} {f['error']}")
            continue
        for h in HORIZONS:
            s = f["h"][h]["scores"]
            if not s:
                print(f"{c:6} {h:3} {'too little data':>30}")
                continue
            nm = s["best"] or "none beat a coin flip"
            m = s["models"].get(nm) if s["best"] else None
            print(f"{c:6} {h:3} {s['n']:4} {nm:15} "
                  f"{(m['skill'] if m else 0):7.3f} {(m['dir'] if m else 0):6.2f} "
                  f"{(m['p'] if m else 1):7.3f} {(m['net_pct'] if m else 0):8.2f}")
if __name__ == "__main__":
    main()
