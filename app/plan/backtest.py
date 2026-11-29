"""
بک‌تست روش انتخاب «کدام کالا در کدام استان» روی سفارش‌های واقعی گذشته.

برای هر ماه آزمون، فقط با اطلاعاتی که تا قبل از آن ماه داشتیم، به هر خانه‌ی (دسته × استان) امتیاز می‌دهیم
و می‌سنجیم سفارش‌های واقعی همان ماه چقدر در K خانه‌ی اول ما افتاده‌اند (capture@K).
اجزای امتیاز (هر کدام وزن قابل تنظیم دارد تا حالت‌های مختلف را بالا و پایین کنیم):
  season  — نقشه‌ی تبلیغات: آیا این استان در بخش‌های این دسته هست و ماه، اوج/ماه خوبِ آن است؟
  history — سهم همین (دسته × استان) در سفارش‌های ماه‌های قبل
  prov    — سهم استان از کل سفارش‌های قبل (استان‌های پرخرید)
  plan    — سهم دسته از کل سفارش‌های قبل (کالاهای پرفروش)
  size    — اندازه‌ی صنعتی استان (تعداد واحدهای صنعتی در فایل نقشه)
هیچ اطلاعات شخصی خوانده یا برگردانده نمی‌شود؛ فقط ماه، استان و دسته.
"""
import math
import re
from collections import Counter, defaultdict

import jdatetime

from app.plan.data import plan_file

GOOD = {"completed", "processing", "on-hold", "pending"}
LEADS = GOOD | {"failed"}

PRESETS = {
    "تصادفی (مبنا)": {},
    "فقط پرفروش‌ها (استان × کالا)": {"prov": 1, "plan": 1},
    "فقط فصل و نقشه": {"season": 1},
    "فقط سابقه‌ی همان خانه": {"history": 1},
    "فقط اندازه‌ی صنعتی استان": {"size": 1},
    "فصل + پرفروش‌ها": {"season": 1, "prov": 1, "plan": 1},
    "سابقه + پرفروش‌ها": {"history": 1, "prov": 1, "plan": 1},
    "همه با هم": {"season": 1, "history": 1, "prov": 1, "plan": 1, "size": 0.5},
    "همه، فصل پررنگ": {"season": 2, "history": 1, "prov": 1, "plan": 1, "size": 0.5},
}


def _strip(p: str) -> str:
    return re.sub(r"\s*\(.*?\)", "", p or "").replace("ي", "ی").replace("ك", "ک").strip()


def _jm(created: str | None) -> str | None:
    """«2026-06-14...» ← «1405-03»"""
    if not created or len(created) < 10:
        return None
    try:
        y, m, d = int(created[:4]), int(created[5:7]), int(created[8:10])
        j = jdatetime.date.fromgregorian(year=y, month=m, day=d)
        return f"{j.year}-{j.month:02d}"
    except ValueError:
        return None


def load_cells(statuses: set[str]) -> list[tuple[str, str, str]]:
    """(ماه شمسی، دسته، استان) برای هر قلم سفارش."""
    from app.db.marketing import Product
    from app.db.session import get_session
    from app.tracking.history import OrderRow
    with get_session() as db:
        prod_plan = dict(db.query(Product.id, Product.plan_id).all())
        rows = db.query(OrderRow.created, OrderRow.status, OrderRow.state, OrderRow.items).all()
    out = []
    for created, status, state, items in rows:
        if status not in statuses or not state:
            continue
        m = _jm(created)
        plans = {prod_plan.get(li.get("product_id")) for li in items or []} - {None}
        for pl in plans:
            out.append((m, pl, _strip(state)))
    return [c for c in out if c[0]]


def _season_table() -> tuple[dict, dict]:
    """(دسته، استان) ← [(peak, good)] و استان ← اندازه."""
    pf = plan_file()
    seg = defaultdict(list)
    for c in pf["cats"]:
        for s in c.get("segments") or []:
            for p in s.get("provinces") or []:
                seg[(c["id"], _strip(p))].append((s.get("peak") or [], s.get("good") or []))
    size = {_strip(p["name"]): p.get("vic") or 0 for p in pf["prov"]}
    return seg, size


def _season(segs: list, m: int) -> float:
    best = 0.0
    nxt = m % 12 + 1
    for peak, good in segs:
        if m in peak or nxt in peak:
            best = max(best, 1.0)
        elif (m + 1) % 12 + 1 in peak:
            best = max(best, 0.6)
        elif m in good or nxt in good:
            best = max(best, 0.45)
        else:
            best = max(best, 0.15)        # استان در نقشه‌ی این دسته هست ولی فصلش نیست
    return best


def run(weights: dict, cells: list, k: int = 20, min_orders: int = 10, exclude: tuple = (), first_months: int = 2) -> dict:
    seg, size = _season_table()
    smax = max(size.values() or [1]) or 1
    months = sorted({c[0] for c in cells})
    plans = sorted({c[1] for c in cells})
    provs = sorted({c[2] for c in cells} | set(size))
    universe = [(pl, pv) for pl in plans for pv in provs]
    res = []
    for i, m in enumerate(months):
        if m in exclude or i < first_months:
            continue
        actual = Counter((pl, pv) for mm, pl, pv in cells if mm == m)
        n = sum(actual.values())
        if n < min_orders:
            continue
        past = [(pl, pv) for mm, pl, pv in cells if mm < m and mm not in exclude]
        if not past:
            continue
        H, P, G = Counter(past), Counter(pv for _, pv in past), Counter(pl for pl, _ in past)
        tot = len(past)
        jm = int(m[5:])

        def score(cell):
            pl, pv = cell
            s = 0.0
            if weights.get("season"):
                s += weights["season"] * _season(seg.get((pl, pv), []), jm) if (pl, pv) in seg else 0
            if weights.get("history"):
                s += weights["history"] * math.log1p(H[cell]) / math.log1p(tot)
            if weights.get("prov"):
                s += weights["prov"] * P[pv] / tot
            if weights.get("plan"):
                s += weights["plan"] * G[pl] / tot
            if weights.get("plan") and weights.get("prov"):
                s += (weights["plan"] + weights["prov"]) * (G[pl] / tot) * (P[pv] / tot) * 10
            if weights.get("size"):
                s += weights["size"] * (size.get(pv, 0) / smax) * 0.3
            return s
        if weights:
            ranked = sorted(universe, key=lambda c: (-score(c), c))
            top = set(ranked[:k])
            hit = sum(v for c, v in actual.items() if c in top)
        else:
            hit = n * k / len(universe)          # انتظار تصادفی
        res.append({"month": m, "orders": n, "hit": round(hit, 1), "capture": round(hit / n, 3)})
    tot_n = sum(r["orders"] for r in res)
    return {"months": res, "orders": tot_n, "capture": round(sum(r["hit"] for r in res) / tot_n, 3) if tot_n else None,
            "cells": len(universe), "k": k}


def compare(status: str = "good", k: int = 20, exclude_last: bool = False, custom: dict | None = None) -> dict:
    cells = load_cells(GOOD if status == "good" else LEADS)
    months = sorted({c[0] for c in cells})
    exclude = (months[-1],) if exclude_last and months else ()
    presets = dict(PRESETS)
    if custom:
        presets["حالت دستی"] = custom
    rows = []
    for name, w in presets.items():
        r = run(w, cells, k=k, exclude=exclude)
        rows.append({"name": name, "weights": w, "capture": r["capture"], "orders": r["orders"],
                     "by_month": {x["month"]: x["capture"] for x in r["months"]}})
    base = next((x["capture"] for x in rows if not x["weights"]), None) or 0
    for x in rows:
        x["lift"] = round(x["capture"] / base, 2) if base and x["capture"] is not None else None
    return {"status": status, "k": k, "excluded": list(exclude), "cells_total": len(cells),
            "months": Counter(c[0] for c in cells), "rows": rows}


def rank_pairs(pairs: list[tuple[str, str]], weights: dict, status: str = "good") -> list[dict]:
    """رتبه‌ی چند (دسته، استان) مشخص در مدل، اگر امروز تصمیم می‌گرفتیم."""
    cells = load_cells(GOOD if status == "good" else LEADS)
    seg, size = _season_table()
    smax = max(size.values() or [1]) or 1
    H, P, G = Counter((pl, pv) for _, pl, pv in cells), Counter(pv for *_, pv in cells), Counter(pl for _, pl, _ in cells)
    tot = len(cells) or 1
    jm = jdatetime.date.today().month
    plans, provs = sorted(G), sorted(set(P) | set(size))

    def score(pl, pv):
        s = weights.get("season", 0) * (_season(seg.get((pl, pv), []), jm) if (pl, pv) in seg else 0)
        s += weights.get("history", 0) * math.log1p(H[(pl, pv)]) / math.log1p(tot)
        s += weights.get("prov", 0) * P[pv] / tot + weights.get("plan", 0) * G[pl] / tot
        if weights.get("plan") and weights.get("prov"):
            s += (weights["plan"] + weights["prov"]) * (G[pl] / tot) * (P[pv] / tot) * 10
        s += weights.get("size", 0) * (size.get(pv, 0) / smax) * 0.3
        return s
    ranked = sorted(((score(pl, pv), pl, pv) for pl in plans for pv in provs), reverse=True)
    pos = {(pl, pv): i + 1 for i, (_, pl, pv) in enumerate(ranked)}
    return [{"plan": pl, "province": pv, "rank": pos.get((pl, pv)), "of": len(ranked), "past_orders": H[(pl, pv)]} for pl, pv in pairs]
