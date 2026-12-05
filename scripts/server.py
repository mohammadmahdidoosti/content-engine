"""
سرور پنل و API (روی VPS با Coolify). فقط کتابخانه‌ی استاندارد + SQLAlchemy.

عمومی:   GET /  (پنل)   GET /health   GET /r/<کد>  (لینک کوتاه تبلیغ)
محافظت‌شده با هدر X-Run-Token: همه‌ی /api/...  (فهرست کامل در ROUTES پایین فایل)
"""
import hmac
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from sqlalchemy import func, select

from app.brain.generate import create_job, run_job
from app.channels.telegram import check_channel, parse_channel_ref, score_channel
from app.config import get_settings
from app.db.marketing import Campaign, Channel, Click, PlanCategory, Placement, Product, WcCategory
from app.db.models import ContentType, Job, JobStatus
from app.db.session import get_engine, get_session, get_setting, init_db, set_setting
from app.logging_setup import setup_logging
from app.plan import campaigns as camps
from app.plan import cities, mapping, planner, sync, weather
from app.plan.data import groups, month_name, province_names, seed_plan, today_jalali
from app.tracking.links import short_url, visitor_hash
from app import assistant, bots

setup_logging()
log = logging.getLogger("server")

RUN_TOKEN = os.environ.get("RUN_TOKEN", "")
WEB_DIR = Path(__file__).resolve().parent.parent / "app" / "web"
MAX_WORKERS = int(os.environ.get("WORKERS", "2"))
MOCK = os.environ.get("LLM_MOCK") == "1"            # فقط برای تست محلی
NO_SCHEDULER = os.environ.get("NO_SCHEDULER") == "1"
TYPES = [t.value for t in ContentType]
_pool = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="gen")
_sync_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sync")
_research_pool = ThreadPoolExecutor(max_workers=12, thread_name_prefix="research")   # پژوهش جدا از کارهای محتوا تا پشت هم صف نشوند


class HttpError(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code, self.msg = code, msg


class Handled(Exception):
    """پاسخ قبلاً فرستاده شده."""


class Redirect(Exception):
    def __init__(self, url: str):
        self.url = url


def _iso(dt) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _row(obj, *fields) -> dict:
    out = {}
    for f in fields:
        v = getattr(obj, f)
        out[f] = _iso(v) if isinstance(v, datetime) else v
    return out


def _bg(fn, *args, pool=None):
    def task():
        try:
            fn(*args)
        except Exception:  # noqa: BLE001
            log.exception("کار پس‌زمینه شکست خورد: %s", getattr(fn, "__name__", fn))
    (pool or _pool).submit(task)


def _int(v, name: str, lo: int | None = None, hi: int | None = None, required=False):
    if v in (None, ""):
        if required:
            raise HttpError(400, f"{name} لازم است")
        return None
    try:
        n = int(str(v).replace(",", "").replace("٬", ""))
    except ValueError:
        raise HttpError(400, f"{name} باید عدد باشد") from None
    if (lo is not None and n < lo) or (hi is not None and n > hi):
        raise HttpError(400, f"{name} خارج از محدوده است")
    return n


# =============== محتوا (استودیو) ===============
def _job_summary(j: Job) -> dict:
    out = j.output or {}
    return {"id": j.id, "topic": j.topic, "type": j.content_type.value, "status": j.status.value,
            "title": out.get("title") if isinstance(out, dict) else None, "model": j.llm_model,
            "cost_usd": j.cost_usd, "latency_sec": j.latency_sec, "attempts": j.attempts,
            "error": j.error, "created_at": _iso(j.created_at)}


_CITY_NAMES: list | None = None


def _city_names() -> list[str]:
    global _CITY_NAMES
    if _CITY_NAMES is None:
        try:
            from types import SimpleNamespace
            from app.plan.data import plan_file
            idx = cities.city_index([SimpleNamespace(id=c["id"], segments=c.get("segments") or []) for c in plan_file()["cats"]])
            _CITY_NAMES = sorted({v["name"] for v in idx.values() if v.get("name")})
        except Exception:  # noqa: BLE001
            _CITY_NAMES = []
    return _CITY_NAMES


def api_me(req, m):
    s = get_settings()
    return {"ok": True, "default_model": s.llm_model, "brand": s.brand_name, "types": TYPES,
            "jalali": today_jalali().strftime("%Y/%m/%d"), "groups": groups(), "provinces": province_names(),
            "orders_enabled": bool(s.wc_consumer_key), "short_links": bool(short_url("X")), "cities": _city_names()}


def api_stats(req, m):
    with get_session() as db:
        rows = db.execute(select(Job.status, func.count(), func.coalesce(func.sum(Job.cost_usd), 0.0),
                                 func.avg(Job.latency_sec)).group_by(Job.status)).all()
        ad_cost = db.scalar(select(func.coalesce(func.sum(Placement.ad_cost_usd), 0.0))) or 0
    st = {"total": 0, "cost_usd": float(ad_cost), "by_status": {}, "avg_latency_sec": None}
    for s, cnt, cost, avg in rows:
        st["by_status"][s.value] = cnt
        st["total"] += cnt
        st["cost_usd"] += float(cost or 0)
        if avg is not None and s == JobStatus.generated:
            st["avg_latency_sec"] = round(float(avg), 1)
    return st


def api_jobs(req, m):
    limit = _int(req.q("limit", "50"), "limit", 1, 200)
    with get_session() as db:
        return [_job_summary(j) for j in db.scalars(select(Job).order_by(Job.created_at.desc()).limit(limit))]


def api_job(req, m):
    with get_session() as db:
        j = db.get(Job, m.group(1))
        if not j:
            raise HttpError(404, "پیدا نشد")
        d = _job_summary(j)
        d.update({"output": j.output, "prompt_tokens": j.prompt_tokens, "completion_tokens": j.completion_tokens})
        return d


def api_generate(req, m):
    b = req.body()
    topic = (b.get("topic") or "").strip()
    types = [t for t in (b.get("types") or []) if t in TYPES]
    model = (b.get("model") or "").strip() or None
    if not 3 <= len(topic) <= 300:
        raise HttpError(400, "موضوع باید بین ۳ تا ۳۰۰ کاراکتر باشد")
    if not types:
        raise HttpError(400, "حداقل یک نوع محتوا انتخاب کنید")
    if model and not re.fullmatch(r"[~\w./:-]{3,120}", model):
        raise HttpError(400, "اسم مدل نامعتبر است")
    ids = []
    for t in types:
        jid = create_job(topic, t, model=model or get_settings().llm_model)
        _bg(run_job, jid, None, MOCK)
        ids.append(jid)
    return 202, {"job_ids": ids}


def api_job_retry(req, m):
    with get_session() as db:
        j = db.get(Job, m.group(1))
        if not j:
            raise HttpError(404, "پیدا نشد")
        if j.status in (JobStatus.pending, JobStatus.generating):
            raise HttpError(409, "در حال اجراست")
        j.status, j.error, j.output = JobStatus.pending, None, None
        db.commit()
    _bg(run_job, m.group(1), None, MOCK)
    return 202, {"job_id": m.group(1)}


# =============== همگام‌سازی و نقشه ===============
def api_sync_status(req, m):
    return sync.status()


def api_sync_run(req, m):
    if sync.is_running():
        raise HttpError(409, "همگام‌سازی در حال اجراست")
    force = bool(req.body().get("force"))
    _bg(sync.run_daily, 720, MOCK, force, pool=_sync_pool)
    return 202, {"started": True}


def api_cron(req, m):
    """برای زمان‌بند بیرونی (GitHub Actions): سرویس را بیدار می‌کند و اگر وقتش باشد همگام‌سازی را شروع می‌کند."""
    started = False
    if sync.due() and not sync.is_running():
        _bg(sync.run_daily, 720, MOCK, False, pool=_sync_pool)
        started = True
    return {"started": started, "running": sync.is_running()}


def _plan_row(p: PlanCategory) -> dict:
    d = _row(p, "id", "name", "group", "buyers", "angle", "time", "channels", "segments", "status", "source",
             "product_count", "in_stock_count", "new_7d", "median_price", "p90_price", "examples", "updated_at")
    d["group_name"] = groups().get(p.group, p.group)
    return d


def api_plan(req, m):
    with get_session() as db:
        rows = db.query(PlanCategory).order_by(PlanCategory.status.desc(), PlanCategory.product_count.desc()).all()
        return {"items": [_plan_row(p) for p in rows], "category_map": mapping.category_counts(),
                "month": today_jalali().month, "month_name": month_name(today_jalali().month)}


def api_plan_update(req, m):
    b = req.body()
    st = b.get("status")
    if st not in ("approved", "rejected", "base"):
        raise HttpError(400, "وضعیت نامعتبر")
    with get_session() as db:
        p = db.get(PlanCategory, m.group(1))
        if not p:
            raise HttpError(404, "پیدا نشد")
        p.status = st
        if st == "rejected":
            for c in db.query(WcCategory).filter(WcCategory.plan_id == p.id).all():
                c.plan_id, c.map_source = mapping.NONE, "rejected"
        db.commit()
    _bg(mapping.assign_products_and_stats, pool=_sync_pool)
    return {"ok": True}


def _run_proposals():
    created = mapping.propose_new_plans(max_new=8, min_products=5, mock=MOCK)
    log.info("ردیف‌های پیشنهادی ساخته شد: %s", created)
    mapping.assign_products_and_stats()


def api_plan_propose(req, m):
    if sync.is_running():
        raise HttpError(409, "همگام‌سازی در حال اجراست؛ چند دقیقه بعد امتحان کنید")
    _bg(_run_proposals, pool=_sync_pool)
    return 202, {"started": True}


def api_unmapped(req, m):
    with get_session() as db:
        rows = (db.query(WcCategory).filter(WcCategory.plan_id == mapping.NONE, WcCategory.count > 0)
                .order_by(WcCategory.count.desc()).limit(200).all())
        return [_row(c, "id", "name", "path", "count", "permalink") for c in rows]


def api_category_map(req, m):
    b = req.body()
    with get_session() as db:
        c = db.get(WcCategory, _int(m.group(1), "id"))
        if not c:
            raise HttpError(404, "پیدا نشد")
        pid = b.get("plan_id") or mapping.NONE
        if pid != mapping.NONE and not db.get(PlanCategory, pid):
            raise HttpError(400, "دسته‌ی نقشه نامعتبر")
        c.plan_id, c.map_source = pid, "manual"
        db.commit()
    _bg(mapping.assign_products_and_stats, pool=_sync_pool)
    return {"ok": True}


def api_products(req, m):
    q = (req.q("q") or "").strip()
    plan = req.q("plan")
    limit = _int(req.q("limit", "50"), "limit", 1, 200)
    with get_session() as db:
        qry = db.query(Product)
        if plan:
            qry = qry.filter(Product.plan_id == plan)
        if q:
            qry = qry.filter(Product.name.ilike(f"%{q}%"))
        if req.q("new") == "1":
            qry = qry.order_by(Product.first_seen_at.desc())
        else:
            qry = qry.order_by(Product.price.desc().nullslast())
        return [_row(p, "id", "name", "price", "in_stock", "image", "permalink", "brand", "plan_id", "first_seen_at")
                for p in qry.limit(limit).all()]


def _with_prices(items: list[dict], key: str = "examples") -> list[dict]:
    from app.plan.pricing import checks_for
    ids = [e["id"] for it in items for e in (it.get(key) or []) if e.get("id")]
    ch = checks_for(ids) if ids else {}
    for it in items:
        for e in it.get(key) or []:
            if e.get("id") in ch:
                e["price_check"] = ch[e["id"]]
    return items


def api_recommendations(req, m):
    month = _int(req.q("month"), "month", 1, 12)
    r = planner.recommendations(limit=_int(req.q("limit", "12"), "limit", 1, 50), month=month)
    _with_prices(r["items"])
    return r


def api_pricing_run(req, m):
    from app.plan.pricing import candidates, check_products
    if sync.is_running():
        raise HttpError(409, "همگام‌سازی در حال اجراست")
    from app.plan.pricing import purge_errors
    purge_errors()
    _bg(lambda: check_products(candidates(), max_checks=40), pool=_sync_pool)
    return 202, {"started": True}


def api_pricing_todo(req, m):
    from app.plan.pricing import todo
    return {"products": todo(_int(req.q("limit", "60"), "limit", 1, 200))}


def api_history(req, m):
    from app.tracking.history import summary
    return summary()


def _rp():
    from app.research import profile
    return profile


def api_research_get(req, m):
    pv = (req.q("p") or "").strip()
    rp = _rp()
    if not pv:
        return {"provinces": rp.provinces()}
    return {**rp.status(pv), "channels": rp.channels(pv), "profile": rp.profile(pv), "stats": rp.province_stats(pv), "ideas": rp.ideas(pv), "leads": __import__("app.research.leads", fromlist=["get"]).get(pv)}


def api_research_leads(req, m):
    from app.research import leads
    if req.command == "POST":
        b = req.body()
        return leads.add(str(b.get("province") or "")[:60], b.get("rows") or [], str(b.get("replace_source") or "")[:20])
    return {"leads": leads.get(str(req.q("p") or "")[:60])}


def api_research_add(req, m):
    b = req.body()
    return _rp().add(str(b.get("province") or "")[:60], b.get("rows") or [])


def api_research_ingest(req, m):
    b = req.body()
    try:
        return _rp().ingest(str(b.get("province") or "")[:60], str(b.get("platform") or ""), (b.get("rows") or [])[:500])
    except Exception as e:  # noqa: BLE001
        import traceback
        log.warning("ingest: %s", traceback.format_exc())
        raise HttpError(500, f"ingest: {type(e).__name__}: {str(e)[:300]}")


def api_research_run(req, m):
    b = req.body()
    pv, budget = str(b.get("province") or "")[:60], max(60, min(7200, int(b.get("budget") or 600)))
    mm = max(0, min(5000, int(b.get("min_members", 500))))
    an = str(b.get("analyze", "1")) not in ("0", "false", "False")
    if pv == "*":          # همه‌ی استان‌ها پشت سر هم (برای جمع‌آوری بدون تحلیل)
        def _all():
            ps = _rp().provinces_with_channels()
            if an:                 # با تحلیل: استان‌هایی که کانال اندازه‌گرفته‌ی تحلیل‌نشده دارند
                ps = list(dict.fromkeys(ps + _rp().provinces_with_channels("measured")))
            from concurrent.futures import ThreadPoolExecutor
            par = max(1, min(6, int(b.get("parallel") or 1)))      # چند استان هم‌زمان
            with ThreadPoolExecutor(max_workers=par) as ex:
                list(ex.map(lambda p: _rp().run(p, budget, mock=MOCK, min_members=mm, analyze_too=an), ps))
        _bg(_all, pool=_research_pool)
    else:
        _bg(lambda: _rp().run(pv, budget, mock=MOCK, min_members=mm, analyze_too=an), pool=_research_pool)
    return {"started": True, "province": pv, "budget": budget}


def api_research_model_test(req, m):
    b = req.body()
    models = [str(x)[:80] for x in (b.get("models") or [])][:5]
    return _rp().model_test(str(b.get("province") or "")[:60], models, max(3, min(20, int(b.get("n") or 12))))


def api_research_set_model(req, m):
    b = req.body()
    from app.db.session import set_setting
    if "model" in b:
        set_setting("research.analyze_model", str(b.get("model") or "")[:80])
    if b.get("workers"):
        set_setting("research.workers", str(int(b["workers"])))
    return {"model": _rp().analyze_model(), "workers": _rp().workers()}


def research_loop() -> None:
    """پژوهش: هر روز پایش قیمت مدل‌ها؛ هر ۶ ساعت ۳۰ دقیقه به‌روزرسانی هفتگی عدد کانال‌ها (بدون هزینه‌ی مدل).
    با تنظیم research.auto=false خاموش می‌شود (مستقل از background.paused که مال همگام‌سازی فروشگاه است)."""
    time.sleep(300)
    last_price = 0.0
    while True:
        try:
            if get_setting("research.auto") is not False:
                if time.time() - last_price > 86400:
                    from app.brain import price_watch
                    price_watch.run()
                    last_price = time.time()
                _rp().refresh_metrics(time.monotonic() + 1800)
        except Exception:  # noqa: BLE001
            log.exception("خطای حلقه‌ی پژوهش")
        time.sleep(6 * 3600)


def api_llm_price_watch(req, m):
    from app.brain import price_watch
    import json as _json
    if req.command == "POST":
        return price_watch.run()
    lg = get_setting("llm.price_log")
    return {"log": ((_json.loads(lg) if isinstance(lg, str) else lg) or [])[-10:]}


def api_research_groupmap(req, m):
    from app.research import groupmap
    return groupmap.build(str(req.q("p") or "")[:60], str(req.q("city") or "")[:60], int(req.q("limit") or 300))


def api_research_geo_recheck(req, m):
    b = req.body()
    from app.research import enrich
    pv = str(b.get("province") or "")[:60]
    ps = _rp().provinces_with_channels("analyzed") if pv == "*" else [pv]
    def _all():
        for p in ps:
            enrich.geo_recheck(p, time.monotonic() + 600, mock=MOCK)
    _bg(_all, pool=_research_pool)
    return {"started": True, "provinces": len(ps)}


def api_llm_approved(req, m):
    """POST {model, providers:[...]} — فهرست providerهای تأییدشده‌ی یک مدل (خالی = حذف)."""
    import json as _json
    from app.db.session import get_setting, set_setting
    b = req.body()
    cur = get_setting("openrouter.approved")
    cur = (_json.loads(cur) if isinstance(cur, str) else cur) or {}
    if b.get("model"):
        if b.get("providers"):
            cur[str(b["model"])[:80]] = [str(x)[:60] for x in b["providers"]][:8]
        else:
            cur.pop(str(b["model"]), None)
        set_setting("openrouter.approved", _json.dumps(cur))
    return cur


def api_research_enrich(req, m):
    b = req.body()
    pv, budget = str(b.get("province") or "")[:60], max(120, min(3000, int(b.get("budget") or 1500)))
    from app.research import enrich
    _bg(lambda: enrich.run_all(pv, budget, mock=MOCK), pool=_research_pool)
    return {"started": True, "province": pv}


def api_logs_tail(req, m):
    from app.logging_setup import RING
    q = str(req.q("q") or "")
    return {"lines": [x for x in RING.buf if q in x][-int(req.q("n") or 120):]}


def api_research_divar(req, m):
    """جمع‌آوری فروشگاه‌های دیوار روی سرور. GET: وضعیت؛ POST {probe:1} تست؛ POST {provinces:[...]} اجرا."""
    from app.research import divar
    if req.command == "GET":
        return {k: v for k, v in divar.STATE.items()} | {"log": divar.STATE["log"][-40:]}
    b = req.body()
    if b.get("probe"):
        return divar.probe()
    ps = [str(x)[:60] for x in (b.get("provinces") or [])][:31] or None
    _bg(lambda: divar.run(ps, pages=max(1, min(5, int(b.get("pages") or 3))), workers=int(b.get("workers") or 4)), pool=_research_pool)
    return {"started": True}


def api_research_season(req, m):
    """شاهد فصلی: پست‌های ۱۲ ماه گذشته‌ی کانال‌های بومی بیشتر (top) خوانده و جمع‌بندی دوباره ساخته می‌شود.
    کانال‌هایی که قبلاً خوانده شده‌اند (metrics.year) دوباره خوانده نمی‌شوند؛ چند استان هم‌زمان (parallel)."""
    b = req.body()
    from app.research import enrich
    from concurrent.futures import ThreadPoolExecutor
    pv, top = str(b.get("province") or "")[:60], max(10, min(200, int(b.get("top") or 80)))
    par, wk = max(1, min(4, int(b.get("parallel") or 3))), max(1, min(8, int(b.get("workers") or 6)))
    ps = _rp().provinces_with_channels("analyzed") if pv == "*" else [pv]
    def one(p):
        try:
            enrich.deepen_year(p, time.monotonic() + 900, top=top, workers=wk)
            enrich.synthesize_v2(p, mock=MOCK)
        except Exception:  # noqa: BLE001
            log.exception("season %s", p)
    def _all():
        with ThreadPoolExecutor(max_workers=par) as ex:
            list(ex.map(one, ps))
    _bg(_all, pool=_research_pool)
    return {"started": True, "provinces": len(ps), "top": top, "parallel": par, "workers": wk}


def api_research_synth(req, m):
    b = req.body()
    return _val(_rp().synthesize, str(b.get("province") or "")[:60], MOCK, str(b.get("extra") or "")[:2000])


def api_backtest(req, m):
    """بک‌تست انتخاب «کالا × استان» روی سفارش‌های گذشته؛ w=season:1,history:1,... برای حالت دستی."""
    from app.plan import backtest
    w = {}
    for part in (req.q("w") or "").split(","):
        k, _, v = part.partition(":")
        if k.strip() in ("season", "history", "prov", "plan", "size"):
            try:
                w[k.strip()] = float(v)
            except ValueError:
                pass
    k = max(1, min(200, _int(req.q("k") or 20, "k")))
    out = backtest.compare(req.q("status") or "good", k, req.q("exclude_last") == "1", w or None)
    pairs = [tuple(x.split("|", 1)) for x in (req.q("pairs") or "").split(",") if "|" in x]
    if pairs:
        out["pairs"] = backtest.rank_pairs(pairs, w or backtest.PRESETS["همه با هم"], req.q("status") or "good")
    return out


def api_history_run(req, m):
    from app.tracking.history import sync_history
    if sync.is_running():
        raise HttpError(409, "همگام‌سازی در حال اجراست")
    _bg(lambda: sync_history(max_pages=40), pool=_sync_pool)
    return 202, {"started": True}


def api_pricing_status(req, m):
    from app.plan.pricing import PriceCheck
    with get_session() as db:
        rows = dict(db.query(PriceCheck.status, func.count()).group_by(PriceCheck.status).all())
    from app.plan.pricing import listing
    return {"by_status": rows, "last_run_at": get_setting("pricing.last_run_at"),
            "last_error": get_setting("pricing.last_error"), "last_stats": get_setting("pricing.last_stats"),
            "items": listing(200)}


# =============== تنظیمات ===============
def api_settings(req, m):
    out = {k: planner.cfg(k) for k in planner.DEFAULTS}
    out["planner.weights"] = {**planner.DEFAULT_WEIGHTS, **(out["planner.weights"] or {})}
    out["groups"] = groups()
    out["orders_enabled"] = bool(get_settings().wc_consumer_key)
    return out


def api_settings_update(req, m):
    b = req.body()
    if "budget.monthly_toman" in b:
        set_setting("budget.monthly_toman", _int(b["budget.monthly_toman"], "بودجه", 0, 10**12))
    if "budget.avg_ad_price_toman" in b:
        set_setting("budget.avg_ad_price_toman", _int(b["budget.avg_ad_price_toman"], "قیمت تبلیغ", 0, 10**11))
    if "planner.pilot_size" in b:
        set_setting("planner.pilot_size", _int(b["planner.pilot_size"], "تعداد کمپین", 1, 10))
    if "planner.weights" in b:
        w = b["planner.weights"] or {}
        try:
            cur = {**planner.DEFAULT_WEIGHTS, **(get_setting("planner.weights") or {})}
            cur.update({k: max(0.0, min(3.0, float(v))) for k, v in w.items() if k in groups()})
            set_setting("planner.weights", cur)
        except (TypeError, ValueError):
            raise HttpError(400, "وزن‌ها نامعتبرند") from None
    return api_settings(req, m)


# =============== کانال‌ها ===============
CH_FIELDS = ("id", "platform", "username", "title", "description", "members", "avg_views", "view_rate",
             "posts_per_day", "ad_ratio", "last_post_days", "score", "flags", "provinces", "topics",
             "price_toman", "admin_contact", "notes", "status", "error", "checked_at", "created_at",
             "source", "found_via", "cities", "plan_ids", "audience", "scope", "relevant", "tagged_at",
             "metrics", "expected_ad_views", "ad_contacts")


def _score_any(c: Channel):
    """معیار دقیق اگر پست‌ها سنجیده شده‌اند؛ وگرنه فرمول ساده (کانال‌هایی که عددشان دستی وارد شده)."""
    if c.metrics and c.metrics.get("expected_ad_views"):
        from app.channels.metrics import score as mscore
        return mscore(c.metrics, c.members, c.price_toman)
    return score_channel(c.members, c.avg_views, c.posts_per_day, c.ad_ratio, c.last_post_days, c.price_toman)


def _ch_row(c: Channel) -> dict:
    d = _row(c, *CH_FIELDS)
    _, _, d["cpm"] = _score_any(c)
    d["url"] = {"telegram": f"https://t.me/{c.username}", "eitaa": f"https://eitaa.com/{c.username}",
                "bale": f"https://ble.ir/{c.username}", "rubika": f"https://rubika.ir/{c.username}",
                "instagram": f"https://instagram.com/{c.username}"}.get(c.platform)
    return d


def api_channels(req, m):
    with get_session() as db:
        rows = db.query(Channel).order_by(Channel.score.desc().nullslast(), Channel.id.desc()).all()
        return [_ch_row(c) for c in rows]


def api_channels_bulk(req, m):
    b = req.body()
    text = b.get("text") or ""
    plat = b.get("platform") or "telegram"
    provs = [p for p in (b.get("provinces") or []) if p in province_names()]
    topics = (b.get("topics") or "").strip()[:300] or None
    added, skipped, bad = [], 0, []
    with get_session() as db:
        for line in re.split(r"[\n\s]+", text)[:300]:
            ref = parse_channel_ref(line, plat)
            if not ref:
                if line.strip():
                    bad.append(line.strip()[:60])
                continue
            p, u = ref
            if db.query(Channel).filter(Channel.platform == p, func.lower(Channel.username) == u.lower()).first():
                skipped += 1
                continue
            c = Channel(platform=p, username=u, provinces=provs, topics=topics)
            db.add(c)
            db.flush()
            added.append(c.id)
        db.commit()
    for cid in added:
        _bg(check_channel, cid)
    return {"added": len(added), "skipped": skipped, "invalid": bad[:20]}


def api_channel_update(req, m):
    b = req.body()
    with get_session() as db:
        c = db.get(Channel, _int(m.group(1), "id"))
        if not c:
            raise HttpError(404, "پیدا نشد")
        for k in ("members", "avg_views", "price_toman"):
            if k in b:
                setattr(c, k, _int(b[k], k, 0, 10**11))
        for k in ("admin_contact", "notes", "topics", "title"):
            if k in b:
                setattr(c, k, (b[k] or "").strip()[:500] or None)
        if "provinces" in b:
            c.provinces = [p for p in b["provinces"] or [] if p in province_names()]
        if "status" in b and b["status"] in ("new", "checked", "blocked"):
            c.status = b["status"]
        c.view_rate = round(c.avg_views / c.members, 3) if c.avg_views and c.members else None
        c.score, c.flags, _ = _score_any(c)
        db.commit()
        return _ch_row(c)


def _recheck_all() -> None:
    from app.channels.telegram import check_channel
    with get_session() as db:
        ids = [c.id for c in db.query(Channel).filter(Channel.platform == "telegram", Channel.relevant.isnot(False),
                                                       Channel.status != "blocked").order_by(Channel.score.desc().nullslast()).all()]
    for i in ids:
        try:
            check_channel(i)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2.5)


def api_channels_recheck(req, m):
    _bg(_recheck_all)
    return 202, {"started": True}


def api_channel_check(req, m):
    c = check_channel(_int(m.group(1), "id"))
    with get_session() as db:
        return _ch_row(db.get(Channel, c.id))


def api_channel_delete(req, m):
    with get_session() as db:
        c = db.get(Channel, _int(m.group(1), "id"))
        if not c:
            raise HttpError(404, "پیدا نشد")
        if db.query(Placement).filter(Placement.channel_id == c.id).first():
            c.status = "blocked"
        else:
            db.delete(c)
        db.commit()
    return {"ok": True}


# =============== کمپین و تبلیغ ===============
PL_FIELDS = ("id", "code", "campaign_id", "channel_id", "status", "cost_toman", "publish_at", "published_at", "target_url", "ad",
             "ad_status", "ad_error", "ad_cost_usd", "ad_variant", "calls", "orders", "revenue_toman", "notes", "created_at")


def _camp_row(db, c: Campaign, metrics: dict | None = None) -> dict:
    d = _row(c, "id", "code", "plan_id", "segment", "title", "provinces", "cities", "product_ids", "target_url",
             "budget_toman", "status", "brief", "created_at")
    pls = db.query(Placement).filter(Placement.campaign_id == c.id).order_by(Placement.id).all()
    chans = {ch.id: ch for ch in db.query(Channel).filter(Channel.id.in_([p.channel_id for p in pls if p.channel_id]))}
    metrics = metrics or camps.placement_metrics(db)
    d["placements"] = []
    for p in pls:
        r = _row(p, *PL_FIELDS)
        r["short_url"] = short_url(p.code)
        r["metrics"] = metrics.get(p.id)
        ch = chans.get(p.channel_id)
        r["channel"] = {"id": ch.id, "title": ch.title or ch.username, "username": ch.username,
                        "platform": ch.platform, "members": ch.members, "avg_views": ch.avg_views,
                        "score": ch.score} if ch else None
        d["placements"].append(r)
    d["spent"] = sum((p.cost_toman or 0) for p in pls if p.status in ("paid", "published", "done"))
    from app.plan.pricing import checks_for
    pc = checks_for(c.product_ids or [])
    d["products"] = [{**_row(p, "id", "name", "price", "image", "permalink", "in_stock"), "price_check": pc.get(p.id)}
                     for p in db.query(Product).filter(Product.id.in_(c.product_ids or [])).all()]
    return d


def api_campaigns(req, m):
    with get_session() as db:
        metrics = camps.placement_metrics(db)
        return [_camp_row(db, c, metrics) for c in db.query(Campaign).order_by(Campaign.id.desc()).all()]


def api_campaign_create(req, m):
    b = req.body()
    city = (b.get("city") or "").strip()[:80] or None
    prov = (b.get("province") or "").strip()[:60] or None
    c = camps.create_campaign(b.get("plan_id") or "", _int(b.get("segment_index"), "segment_index", 0, required=True),
                              _int(b.get("budget_toman"), "بودجه", 0), city=city, province=prov)
    with get_session() as db:
        return 201, _camp_row(db, db.get(Campaign, c.id))


def api_campaign_update(req, m):
    b = req.body()
    with get_session() as db:
        c = db.get(Campaign, _int(m.group(1), "id"))
        if not c:
            raise HttpError(404, "پیدا نشد")
        if b.get("status") in ("draft", "active", "done"):
            c.status = b["status"]
        if "budget_toman" in b:
            c.budget_toman = _int(b["budget_toman"], "بودجه", 0)
        if "target_url" in b and (b["target_url"] or "").startswith(get_settings().brand_site_url):
            c.target_url = b["target_url"]
        if "product_ids" in b:
            c.product_ids = [int(x) for x in b["product_ids"] or [] if str(x).isdigit()][:8]
        db.commit()
        return _camp_row(db, c)


def api_placement_create(req, m):
    b = req.body()
    ids = b.get("channel_ids") or [b.get("channel_id")]
    out = []
    for cid in ids:
        pl = camps.create_placement(_int(b.get("campaign_id"), "campaign_id", required=True), _int(cid, "channel_id"))
        out.append(pl.id)
        if b.get("generate", True):
            _bg(camps.generate_ad, pl.id, MOCK)
    return 201, {"placement_ids": out}


def api_placement_update(req, m):
    b = req.body()
    with get_session() as db:
        p = db.get(Placement, _int(m.group(1), "id"))
        if not p:
            raise HttpError(404, "پیدا نشد")
        if b.get("status") in ("draft", "contacted", "agreed", "paid", "published", "done", "cancelled"):
            if b["status"] == "published" and not p.published_at:
                p.published_at = datetime.now(timezone.utc)
            p.status = b["status"]
        if b.get("ad_variant") in ("full", "short", ""):
            p.ad_variant = b["ad_variant"] or None
        if "cost_toman" in b:
            p.cost_toman = _int(b["cost_toman"], "هزینه", 0, 10**12)
        for k in ("calls", "orders", "revenue_toman"):
            if k in b:
                setattr(p, k, _int(b[k], k, 0, 10**12) or 0)
        for k in ("publish_at", "notes"):
            if k in b:
                setattr(p, k, (b[k] or "").strip()[:500] or None)
        if "ad_text" in b and p.ad:
            ad = dict(p.ad)
            ad["full_text"] = (b["ad_text"] or "")[:4000]
            p.ad = ad
        db.commit()
        return _row(p, *PL_FIELDS)


def api_placement_ad(req, m):
    pid = _int(m.group(1), "id")
    with get_session() as db:
        p = db.get(Placement, pid)
        if not p:
            raise HttpError(404, "پیدا نشد")
        if p.ad_status == "generating":
            raise HttpError(409, "در حال ساخت است")
    _bg(camps.generate_ad, pid, MOCK)
    return 202, {"ok": True}


def api_report(req, m):
    return camps.report()


def api_overview(req, m):
    rec = planner.recommendations(limit=5)
    st = sync.status()
    with get_session() as db:
        plan_counts = dict(db.query(PlanCategory.status, func.count()).group_by(PlanCategory.status).all())
        n_channels = db.query(Channel).count()
        n_camps = db.query(Campaign).filter(Campaign.status == "active").count()
        new_products = db.query(Product).order_by(Product.first_seen_at.desc()).limit(6).all() \
            if st.get("initial_done_at") else []
    _with_prices(rec["items"])
    return {"jalali": rec["jalali"], "month_name": rec["month_name"], "budget_toman": rec["budget_toman"],
            "recommendations": rec["items"], "sync": {k: st[k] for k in ("running", "products", "in_stock", "categories",
                                                                         "site_total", "initial_done_at", "last_daily_at")},
            "weather": weather.current(),
            "plan": plan_counts, "channels": n_channels, "active_campaigns": n_camps, "report": camps.report()["total"],
            "new_products": [_row(p, "id", "name", "price", "image", "permalink", "first_seen_at") for p in new_products]}


# =============== شهرها، آب‌وهوا، سود ===============
def api_cities(req, m):
    return cities.list_cities(req.q("q") or "")[:400]


def api_city_plan(req, m):
    city = (req.q("city") or "").strip()
    if not city:
        raise HttpError(400, "نام شهر لازم است")
    r = cities.city_plan(city, month=_int(req.q("month"), "month", 1, 12),
                         limit=_int(req.q("limit", "10"), "limit", 1, 30))
    _with_prices(r["items"])
    return r


def api_weather(req, m):
    return weather.current()


def api_weather_refresh(req, m):
    try:
        return weather.refresh()
    except Exception as e:  # noqa: BLE001
        raise HttpError(503, str(e)[:200]) from None


def api_margins(req, m):
    b = req.body()
    cur = dict(planner.cfg("planner.margins") or {})
    for k, v in (b.get("margins") or {}).items():
        if v in ("low", "mid", "high"):
            cur[str(k)[:40]] = v
        elif v in ("", None):
            cur.pop(str(k), None)
    set_setting("planner.margins", cur)
    return {"planner.margins": cur}


# =============== لینک کوتاه ===============
def public_redirect(req, m):
    code = m.group(1).upper()
    with get_session() as db:
        p = db.query(Placement).filter(Placement.code == code).first()
        if not p:
            raise Redirect(get_settings().brand_site_url)
        db.add(Click(code=code, visitor=visitor_hash(req.client_ip(), req.headers.get("User-Agent", "")),
                     referer=(req.headers.get("Referer") or "")[:300] or None))
        db.commit()
        raise Redirect(p.target_url or get_settings().brand_site_url)


def public_support(req, m):
    """«مشاوره‌ی رایگان در تلگرام» داخل آگهی: کلیک شمرده می‌شود و گفتگوی پشتیبانی با متن کد آگهی باز می‌شود."""
    code = m.group(1).upper()
    with get_session() as db:
        if db.query(Placement).filter(Placement.code == code).first():
            db.add(Click(code=code + "M", visitor=visitor_hash(req.client_ip(), req.headers.get("User-Agent", "")),
                         referer=(req.headers.get("Referer") or "")[:300] or None))
            db.commit()
    raise Redirect(camps.support_redirect_url(code))


# =============== پیام به ادمین‌ها ===============
def api_outreach(req, m):
    from app.channels import outreach
    c, p = req.q("campaign"), req.q("project")
    return outreach.listing(_int(c, "campaign") if c else None, _int(p, "project") if p else None)


def api_outreach_draft(req, m):
    from app.channels import outreach
    return outreach.draft(_int(m.group(1), "id"))


def api_outreach_update(req, m):
    from app.channels import outreach
    try:
        return outreach.update(_int(m.group(1), "id"), req.body())
    except ValueError as e:
        raise HttpError(400, str(e)) from None


def api_outreach_approve(req, m):
    from app.channels import outreach
    ids = req.body().get("ids") or []
    if not isinstance(ids, list) or not ids:
        raise HttpError(400, "هیچ پیامی انتخاب نشده")
    return outreach.approve(ids)


def api_outreach_resume(req, m):
    from app.channels import outreach
    return outreach.resume()


def api_campaigns_relink(req, m):
    return {"updated": camps.relink_all()}


# =============== پروژه‌های جدا (ارزیابی کانال برای موضوعی غیر از کاروان صنعت) ===============
def _pj():
    from app import projects
    return projects


def _val(fn, *a):
    try:
        return fn(*a)
    except ValueError as e:
        raise HttpError(400, str(e)) from None


def api_projects(req, m):
    return _pj().listing()


def api_project_create(req, m):
    b = req.body()
    return _val(_pj().create, b.get("name"), b.get("topic"), b.get("links"), MOCK)


def api_project_get(req, m):
    return _val(_pj().get, _int(m.group(1), "id"))


def api_project_update(req, m):
    return _val(_pj().update, _int(m.group(1), "id"), req.body())


def api_project_links(req, m):
    return _pj().add_links(_int(m.group(1), "id"), req.body().get("links") or "")


def api_project_delete(req, m):
    return _pj().delete(_int(m.group(1), "id"))


def api_projects_run(req, m):
    """یک دور سنجش پروژه‌ها به درخواست صاحب پنل (حتی وقتی کار پس‌زمینه‌ی فروشگاه متوقف است)."""
    _bg(_pj().run_once, 240, MOCK, pool=_research_pool)
    return 202, {"started": True}


def api_project_budget(req, m):
    amount = _int(req.q("amount", "0"), "amount", 0, 10**12)
    fit = float(req.q("min_fit", "0.6") or 0.6)
    return _pj().budget_plan(_int(m.group(1), "id"), amount, max(0.0, min(1.0, fit)))


def api_research_export_all(req, m):
    from app.research import export as rx
    data = rx.all_channels_xlsx()
    req._send(200, data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
              {"Content-Disposition": 'attachment; filename="caravan-channels-all.xlsx"', "Cache-Control": "no-store"})
    raise Handled()


def api_project_export(req, m):
    pid = _int(m.group(1), "id")
    data = _val(_pj().export_csv, pid)
    req._send(200, data, "text/csv; charset=utf-8", {"Content-Disposition": f'attachment; filename="project-{pid}.csv"'})
    raise Handled()


def api_project_channel_price(req, m):
    return _val(_pj().set_fields, _int(m.group(1), "id"), req.body())


def api_project_retag(req, m):
    return _pj().retag(_int(m.group(1), "id"))


def api_project_links_make(req, m):
    """لینک ردیابی برای کانال‌های انتخاب‌شده (نیاز به آدرس صفحه‌ی ثبت‌نام)."""
    ids = req.body().get("channel_ids") or []
    out = {str(i): _pj().tracking_link(int(i)) for i in ids[:300] if str(i).isdigit()}
    if ids and not any(out.values()):
        raise HttpError(400, "اول آدرس صفحه‌ی ثبت‌نام را در پروژه وارد کنید")
    return {"links": out}


def public_project_link(req, m):
    from app.tracking.links import visitor_hash
    code = m.group(1).upper()
    url = _pj().resolve(code)
    if url:
        with get_session() as db:
            db.add(Click(code=code, visitor=visitor_hash(req.client_ip(), req.headers.get("User-Agent", "")),
                         referer=(req.headers.get("Referer") or "")[:300] or None))
            db.commit()
    raise Redirect(url or get_settings().brand_site_url)


def api_project_outreach(req, m):
    from app.channels import outreach
    ids = req.body().get("channel_ids") or []
    if not ids:
        raise HttpError(400, "هیچ کانالی انتخاب نشده")
    kind = "partner" if req.body().get("kind") == "partner" else "price"
    return _val(outreach.draft_project, _int(m.group(1), "id"), ids, kind)


def project_loop() -> None:
    """پروژه‌های جدا: هر ۶ دقیقه حدود ۴ دقیقه سنجش آهسته‌ی کانال‌ها + برچسب + قیمت تخمینی."""
    time.sleep(120)
    while True:
        try:
            if not sync.is_running() and not get_setting("background.paused"):
                r = _pj().run_once(240, mock=MOCK)
                if r["measured"] or r["tagged"]:
                    log.info("پروژه‌ها: %s", r)
        except Exception:  # noqa: BLE001
            log.exception("خطای پروژه‌ها")
        time.sleep(120)


# =============== دستیار، ربات‌ها، ویجت ===============
_rate: dict = {}
ALLOWED_ORIGINS = {"https://caravansanat.com", "https://www.caravansanat.com"}


def _rate_ok(ip: str, limit: int = 20, window: int = 600) -> bool:
    now = time.time()
    q = [t for t in _rate.get(ip, []) if now - t < window]
    if len(q) >= limit:
        _rate[ip] = q
        return False
    q.append(now)
    _rate[ip] = q
    if len(_rate) > 5000:
        _rate.clear()
    return True


def public_ask(req, m):
    if not _rate_ok(req.client_ip()):
        raise HttpError(429, "تعداد پرسش‌ها زیاد شد؛ چند دقیقه بعد دوباره امتحان کنید")
    b = req.body()
    q = (b.get("q") or "").strip()
    if not 2 <= len(q) <= 300:
        raise HttpError(400, "پرسش کوتاه یا بلند است")
    return assistant.ask(q, channel="site", user_id=(b.get("session") or req.client_ip())[:64], mock=MOCK)


def api_ext_import(req, m):
    """ورود داده‌ی پنل‌های بیرونی (ترب، سرچ کنسول، آنالیتیکس). از صفحه‌ی «پل» پنل خودمان فرستاده می‌شود:
    صفحه‌ی منبع (با نشست خود صاحب فروشگاه) داده را با postMessage به پنل می‌دهد و پنل با توکن خودش ارسال می‌کند."""
    from app.tracking import external
    try:
        payload = json.loads(req.raw(max_bytes=4_000_000) or b"{}")
        return external.ingest(payload if isinstance(payload, dict) else {})
    except (ValueError, json.JSONDecodeError) as e:
        raise HttpError(400, str(e)[:200]) from None
    finally:
        planner._hist_cache["at"] = 0.0


def api_backup_download(req, m):
    from app import backup
    data, meta = backup.export_bytes()
    name = "caravan-marketing-backup-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M") + ".json.gz"
    req._send(200, data, "application/gzip", {"Content-Disposition": f'attachment; filename="{name}"'})
    raise Handled()


def api_backup_restore(req, m):
    from app import backup
    if sync.is_running():
        raise HttpError(409, "همگام‌سازی در حال اجراست؛ چند دقیقه بعد دوباره امتحان کنید")
    try:
        return backup.restore_bytes(req.raw(max_bytes=80_000_000))
    except ValueError as e:
        raise HttpError(400, str(e)) from None


def api_backup_status(req, m):
    from app import backup
    return backup.status()


def api_hunter(req, m):
    from app.channels import hunter
    return hunter.status()


def api_hunter_run(req, m):
    _bg(_hunter_once, 240)
    return 202, {"started": True}


def api_background_pause(req, m):
    b = req.body()
    if "paused" in b:
        set_setting("background.paused", bool(b["paused"]))
    return {"paused": bool(get_setting("background.paused"))}


def api_hunter_pause(req, m):
    v = bool(req.body().get("paused"))
    set_setting("hunter.paused", v)
    return {"paused": v}


def api_hunter_coverage(req, m):
    from app.channels import hunter
    return hunter.coverage(months_ahead=1, limit=_int(req.q("limit", "20"), "limit", 1, 50))


def api_hunter_queries(req, m):
    from app.channels import hunter
    return {"queries": hunter.gap_queries(_int(req.q("n", "40"), "n", 1, 120))}


def api_calls(req, m):
    from app.tracking import calls
    st = calls.stats()
    with get_session() as db:
        cmap = {c.id: c.title for c in db.query(Campaign).all()}
        chmap = {c.id: (c.title or c.username) for c in db.query(Channel).all()}
        st["ads"] = [{"code": p.code, "campaign": (cmap.get(p.campaign_id) or "")[:50], "channel": (chmap.get(p.channel_id) or "")[:40]}
                     for p in db.query(Placement).filter(Placement.status.in_(["paid", "published", "done"])).order_by(Placement.id.desc()).limit(80).all()]
        st["plans"] = [[k, n, (db.get(PlanCategory, k).name if db.get(PlanCategory, k) else k)[:50]] for k, n in st["plans"]]
    st["recent"] = calls.recent(80)
    return st


def api_call_add(req, m):
    from app.tracking import calls
    planner._hist_cache["at"] = 0.0
    return 201, calls.add(req.body())


def api_call_update(req, m):
    from app.tracking import calls
    try:
        return calls.update(_int(m.group(1), "id"), req.body())
    except ValueError as e:
        raise HttpError(404, str(e)) from None


def api_call_delete(req, m):
    from app.tracking import calls
    calls.delete(_int(m.group(1), "id"))
    return {"ok": True}


def api_lift(req, m):
    from app.tracking import lift
    return {"placements": lift.placement_lift(), "baselines": lift.baselines(), "window_days": lift.WINDOW}


def api_seo_ideas(req, m):
    from app.plan import seo
    return {"ideas": seo.ideas(_int(req.q("limit", "24"), "limit", 1, 60))}


def api_alerts(req, m):
    from app import alerts
    return {"alerts": alerts.collect()}


COLLECTOR_ROUTES = {("GET", "/api/collector/tasks"), ("POST", "/api/ext/import"), ("POST", "/api/collector/status")}


def api_collector_tasks(req, m):
    """کارهای افزونه‌ی جمع‌آور کروم (اجرا با آی‌پی ایران و حساب‌های خود صاحب فروشگاه)."""
    from app.channels import hunter
    from app.plan.data import today_jalali
    from app.plan.pricing import todo
    qs = hunter.gap_queries(80)
    cities = []
    for q in qs:
        c = q.get("city") or q["q"].replace("site:t.me ", "").split()[-1]
        if c not in cities:
            cities.append(c)
    if get_setting("background.paused"):            # صاحب فروشگاه گفته فعلاً کار پس‌زمینه/شبانه نکن
        return {"paused": True, "eitaa_queries": [], "eitaa_handles": [], "telegram_queries": [], "google_queries": [],
                "torob_todo": [], "outreach": [], "intervals_hours": {}, "limits": {}}
    t = today_jalali()
    from datetime import timedelta
    start = t - timedelta(days=31)
    return {
        "eitaa_queries": hunter.eitaa_queries(28),
        "eitaa_handles": hunter.eitaa_todo(15),
        "telegram_queries": hunter.telegram_queries(36),
        "google_queries": [q["q"] for q in qs][:35],
        "torob_todo": todo(60),
        "outreach": __import__("app.channels.outreach", fromlist=["tasks"]).tasks(),
        "torob_panel": {"from": start.strftime("%Y-%m-%d"), "to": t.strftime("%Y-%m-%d")},
        "intervals_hours": {"outreach": 0.5, "eitaa": 24, "telegram": 24, "torob_prices": 24, "torob_panel": 168, "google": 48},
        "limits": {"eitaa_channels_per_query": 8, "min_members": hunter.MIN_MEMBERS_CITY, "telegram_results_per_query": 10},
    }


def api_collector_status_post(req, m):
    b = req.body()
    st = dict(get_setting("collector.status") or {})
    task = str(b.get("task") or "")[:30]
    if task:
        st[task] = {"at": datetime.now(timezone.utc).isoformat(), "ok": bool(b.get("ok")),
                    "summary": str(b.get("summary") or "")[:300], "version": str(b.get("version") or "")[:20]}
        set_setting("collector.status", st)
    return {"ok": True}


def api_collector_status(req, m):
    return {"tasks": get_setting("collector.status") or {}, "token_set": bool(os.environ.get("COLLECTOR_TOKEN"))}


def api_ext(req, m):
    from app.tracking import external
    return external.summary()


def public_widget(req, m):
    req._send(200, (WEB_DIR / "widget.js").read_bytes(), "application/javascript; charset=utf-8",
              {"Cache-Control": "public, max-age=600", "Access-Control-Allow-Origin": "*"})
    raise Handled()


def public_prov_cities(req, m):
    """فهرست شهرهای استان‌ها (عمومی، آمار ۱۳۹۵) برای اسکریپت جمع‌آوری کانال در تب پیام‌رسان‌ها."""
    req._send(200, (WEB_DIR.parent / "data" / "prov_cities.json").read_bytes(), "application/json; charset=utf-8",
              {"Cache-Control": "public, max-age=600", "Access-Control-Allow-Origin": "*"})
    raise Handled()


def public_research_csv(req, m):
    """گوگل‌شیت با IMPORTDATA این را می‌خواند؛ فقط با کلید جدای فقط‌خواندنیِ خروجی پژوهش."""
    from app.research import export as rx
    if not rx.check_key(req.q("k")):
        raise HttpError(404, "not found")
    body = rx.table(str(req.q("p") or "")[:60], str(req.q("t") or "summary"))
    req._send(200, body, "text/csv; charset=utf-8", {"Cache-Control": "no-store"})
    raise Handled()


def api_research_export_links(req, m):
    from app.research import export as rx
    pv = str(req.q("p") or "")[:60]
    k = rx.export_key(rotate=req.q("rotate") == "1")
    base = (get_settings().public_base_url or "").rstrip("/")
    from urllib.parse import quote
    return {"province": pv, "key": k, "base": f"{base}/x/research.csv",
            "links": {t: f"{base}/x/research.csv?p={quote(pv)}&t={t}&k={k}" for t in rx.TABLES}}


def public_bot(req, m):
    platform, sec = m.group(1), m.group(2)
    if platform not in bots.APIS or not bots.secret(platform) or not hmac.compare_digest(sec, bots.secret(platform)):
        raise HttpError(404, "not found")
    upd = req.body()
    _bg(bots.handle_update, platform, upd)
    return {"ok": True}


def api_assistant_ask(req, m):
    q = (req.body().get("q") or "").strip()
    if not q:
        raise HttpError(400, "پرسش خالی است")
    return assistant.ask(q, channel="panel", mock=MOCK)


def api_assistant_stats(req, m):
    s = assistant.stats()
    s["bots"] = bots.configured()
    return s


def api_bots_setup(req, m):
    base = get_settings().public_base_url
    if not base:
        raise HttpError(400, "آدرس عمومی سرویس معلوم نیست")
    return bots.setup_webhooks(base)


def api_offline(req, m):
    from app.tracking.offline import summary
    s = summary() or {}
    if s.get("plans"):
        with get_session() as db:
            names = dict(db.query(PlanCategory.id, PlanCategory.name).all())
        for k, v in s["plans"].items():
            v["name"] = names.get(k, "متفرقه" if k == "OTHER" else k)
    if (s.get("demand") or {}).get("plans"):
        with get_session() as db:
            names = dict(db.query(PlanCategory.id, PlanCategory.name).all())
        s["demand"]["plans"] = [[re.sub(r"\s*\(.*?\)", "", names.get(k, k))[:45], v] for k, v in s["demand"]["plans"]]
    return s


def api_offline_import(req, m):
    """فایل اکسل فروش (بدنه‌ی خام). فقط آمار جمعی ذخیره می‌شود؛ خود فایل و نام/تلفن‌ها نه."""
    from app.tracking.offline import import_file
    data = req.raw(max_bytes=15_000_000)
    if not data[:2] == b"PK":
        raise HttpError(400, "فایل باید xlsx باشد")
    try:
        s = import_file(data)
    except ValueError as e:
        raise HttpError(400, str(e)) from None
    planner._hist_cache["at"] = 0.0   # امتیازها با داده‌ی تازه دوباره حساب شوند
    return {k: s[k] for k in ("invoices", "revenue", "profit", "margin_pct", "avg_profit", "max_cost_per_call")} | \
        {"calls": s["calls"]["total"], "demand": (s.get("demand") or {}).get("total", 0)}


# =============== مسیرها ===============
ROUTES = [
    ("GET", r"/api/me", api_me), ("GET", r"/api/stats", api_stats), ("GET", r"/api/overview", api_overview),
    ("GET", r"/api/jobs", api_jobs), ("GET", r"/api/jobs/([0-9a-f-]{36})", api_job),
    ("POST", r"/api/generate", api_generate), ("POST", r"/api/jobs/([0-9a-f-]{36})/retry", api_job_retry),
    ("GET", r"/api/sync", api_sync_status), ("POST", r"/api/sync", api_sync_run),
    ("GET", r"/api/cron", api_cron), ("POST", r"/api/cron", api_cron),
    ("GET", r"/api/plan", api_plan), ("POST", r"/api/plan/propose", api_plan_propose),
    ("POST", r"/api/plan/([\w-]+)", api_plan_update),
    ("GET", r"/api/categories/unmapped", api_unmapped), ("POST", r"/api/categories/(\d+)", api_category_map),
    ("GET", r"/api/products", api_products), ("GET", r"/api/recommendations", api_recommendations),
    ("GET", r"/api/settings", api_settings), ("POST", r"/api/settings", api_settings_update),
    ("GET", r"/api/channels", api_channels), ("POST", r"/api/channels/bulk", api_channels_bulk),
    ("POST", r"/api/channels/(\d+)", api_channel_update), ("POST", r"/api/channels/(\d+)/check", api_channel_check),
    ("POST", r"/api/channels/(\d+)/delete", api_channel_delete), ("POST", r"/api/channels/recheck", api_channels_recheck),
    ("GET", r"/api/campaigns", api_campaigns), ("POST", r"/api/campaigns", api_campaign_create),
    ("POST", r"/api/campaigns/(\d+)", api_campaign_update),
    ("POST", r"/api/placements", api_placement_create), ("POST", r"/api/placements/(\d+)", api_placement_update),
    ("POST", r"/api/placements/(\d+)/ad", api_placement_ad),
    ("GET", r"/api/report", api_report),
    ("GET", r"/api/cities", api_cities), ("GET", r"/api/cities/plan", api_city_plan),
    ("GET", r"/api/weather", api_weather), ("POST", r"/api/weather/refresh", api_weather_refresh),
    ("POST", r"/api/settings/margins", api_margins),
    ("POST", r"/api/assistant/ask", api_assistant_ask), ("GET", r"/api/assistant", api_assistant_stats),
    ("POST", r"/api/bots/setup", api_bots_setup),
    ("GET", r"/api/history", api_history), ("GET", r"/api/backtest", api_backtest), ("GET", r"/api/research", api_research_get), ("POST", r"/api/research/add", api_research_add), ("POST", r"/api/research/ingest", api_research_ingest), ("GET", r"/api/research/export_links", api_research_export_links), ("GET", r"/api/research/export_all", api_research_export_all), ("GET", r"/api/research/summary", lambda req, m: _rp().summary()),
    ("POST", r"/api/research/run", api_research_run), ("POST", r"/api/research/model_test", api_research_model_test), ("POST", r"/api/research/model", api_research_set_model), ("POST", r"/api/llm/approved", api_llm_approved), ("GET", r"/api/llm/price_watch", api_llm_price_watch), ("POST", r"/api/llm/price_watch", api_llm_price_watch), ("POST", r"/api/research/geo_recheck", api_research_geo_recheck), ("GET", r"/api/research/leads", api_research_leads), ("GET", r"/api/research/groupmap", api_research_groupmap), ("POST", r"/api/research/season", api_research_season), ("GET", r"/api/research/divar", api_research_divar), ("GET", r"/api/logs", api_logs_tail), ("POST", r"/api/research/divar", api_research_divar), ("POST", r"/api/research/leads", api_research_leads), ("POST", r"/api/research/fix_cities", lambda req, m: _rp().fix_generic_cities()), ("POST", r"/api/research/synthesize", api_research_synth), ("POST", r"/api/research/enrich", api_research_enrich), ("POST", r"/api/history/run", api_history_run),
    ("GET", r"/api/pricing", api_pricing_status), ("POST", r"/api/pricing/run", api_pricing_run),
    ("GET", r"/api/pricing/todo", api_pricing_todo),
    ("GET", r"/api/offline", api_offline), ("POST", r"/api/offline/import", api_offline_import),
    ("GET", r"/api/ext", api_ext), ("POST", r"/api/ext/import", api_ext_import),
    ("GET", r"/api/collector/tasks", api_collector_tasks), ("POST", r"/api/collector/status", api_collector_status_post),
    ("GET", r"/api/collector", api_collector_status),
    ("GET", r"/api/backup", api_backup_download), ("POST", r"/api/backup/restore", api_backup_restore),
    ("GET", r"/api/backup/status", api_backup_status),
    ("GET", r"/api/hunter", api_hunter), ("POST", r"/api/hunter/run", api_hunter_run),
    ("POST", r"/api/hunter/pause", api_hunter_pause), ("POST", r"/api/background/pause", api_background_pause), ("GET", r"/api/hunter/coverage", api_hunter_coverage),
    ("GET", r"/api/hunter/queries", api_hunter_queries),
    ("GET", r"/api/alerts", api_alerts), ("GET", r"/api/lift", api_lift), ("GET", r"/api/seo/ideas", api_seo_ideas), ("GET", r"/api/calls", api_calls), ("POST", r"/api/calls", api_call_add),
    ("GET", r"/api/projects", api_projects), ("POST", r"/api/projects/run", api_projects_run), ("POST", r"/api/projects", api_project_create),
    ("GET", r"/api/projects/(\d+)", api_project_get), ("POST", r"/api/projects/(\d+)", api_project_update),
    ("POST", r"/api/projects/(\d+)/links", api_project_links), ("POST", r"/api/projects/(\d+)/delete", api_project_delete),
    ("GET", r"/api/projects/(\d+)/budget", api_project_budget), ("GET", r"/api/projects/(\d+)/export", api_project_export),
    ("POST", r"/api/projects/(\d+)/outreach", api_project_outreach),
    ("POST", r"/api/project-channels/(\d+)", api_project_channel_price),
    ("POST", r"/api/projects/(\d+)/tracking", api_project_links_make),
    ("POST", r"/api/projects/(\d+)/retag", api_project_retag),
    ("GET", r"/api/outreach", api_outreach), ("POST", r"/api/campaigns/(\d+)/outreach", api_outreach_draft),
    ("POST", r"/api/outreach/approve", api_outreach_approve), ("POST", r"/api/outreach/resume", api_outreach_resume),
    ("POST", r"/api/outreach/(\d+)", api_outreach_update), ("POST", r"/api/campaigns/relink", api_campaigns_relink),
    ("POST", r"/api/calls/(\d+)", api_call_update), ("POST", r"/api/calls/(\d+)/delete", api_call_delete),
]
_COMPILED = [(meth, re.compile("^" + pat + "$"), fn) for meth, pat, fn in ROUTES]
_PUBLIC = [("GET", re.compile(r"^/r/([A-Za-z0-9]{3,12})$"), public_redirect),
           ("GET", re.compile(r"^/m/([A-Za-z0-9]{3,12})$"), public_support),
           ("GET", re.compile(r"^/p/([A-Za-z0-9]{3,12})$"), public_project_link),
           ("POST", re.compile(r"^/public/ask$"), public_ask),
           ("GET", re.compile(r"^/widget\.js$"), public_widget),
           ("GET", re.compile(r"^/x/research\.csv$"), public_research_csv),
           ("GET", re.compile(r"^/x/prov_cities\.json$"), public_prov_cities),
           ("POST", re.compile(r"^/bot/(telegram|bale)/([0-9a-f]{24})$"), public_bot)]


class Handler(BaseHTTPRequestHandler):
    server_version = "content-engine"
    _body_cache = None

    # ---------- helpers ----------
    def q(self, key, default=None):
        v = parse_qs(urlparse(self.path).query).get(key)
        return v[0] if v else default

    def body(self) -> dict:
        if self._body_cache is None:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 200_000:
                raise HttpError(413, "درخواست خیلی بزرگ است")
            try:
                self._body_cache = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                raise HttpError(400, "بدنه‌ی درخواست نامعتبر است") from None
            if not isinstance(self._body_cache, dict):
                raise HttpError(400, "بدنه باید شیء JSON باشد")
        return self._body_cache

    def raw(self, max_bytes: int) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            raise HttpError(400, "فایلی ارسال نشد")
        if n > max_bytes:
            raise HttpError(413, "فایل خیلی بزرگ است")
        return self.rfile.read(n)

    def client_ip(self) -> str:
        return (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()

    def _send(self, code: int, data: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _cors(self) -> dict:
        origin = self.headers.get("Origin", "")
        if urlparse(self.path).path == "/public/ask" and origin in ALLOWED_ORIGINS:
            return {"Access-Control-Allow-Origin": origin, "Vary": "Origin",
                    "Access-Control-Allow-Methods": "POST, OPTIONS", "Access-Control-Allow-Headers": "Content-Type"}
        return {}

    def _json(self, code: int, body):
        self._send(code, json.dumps(body, ensure_ascii=False, default=str).encode("utf-8"),
                   "application/json; charset=utf-8", self._cors())

    def do_OPTIONS(self):
        self._send(204, b"", "text/plain", self._cors())

    def _collector_ok(self) -> bool:
        tok = os.environ.get("COLLECTOR_TOKEN", "").strip()
        return len(tok) >= 16 and hmac.compare_digest(self.headers.get("X-Collector-Token", ""), tok)

    def _authorized(self) -> bool:
        return bool(RUN_TOKEN) and hmac.compare_digest(self.headers.get("X-Run-Token", ""), RUN_TOKEN)

    def log_message(self, fmt, *args):
        p = urlparse(self.path).path
        if self.command == "POST" or p.startswith("/r/"):
            log.info("%s %s", self.command, p)

    # ---------- dispatch ----------
    def _dispatch(self, method: str):
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if method in ("GET", "HEAD") and path in ("/", "/index.html"):
                return self._send(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8",
                                  {"X-Frame-Options": "DENY", "Cache-Control": "no-cache"})
            if path == "/health":
                return self._json(200, {"ok": True})
            for meth, rx, fn in _PUBLIC:
                mm = rx.match(path)
                if mm and meth == method:
                    res = fn(self, mm)
                    code, body = res if isinstance(res, tuple) else (200, res)
                    return self._json(code, body)
            if not path.startswith("/api/"):
                return self._json(404, {"error": "not found"})
            if not self._authorized():
                # افزونه‌ی جمع‌آور فقط با توکن محدود خودش و فقط به همین سه مسیر دسترسی دارد
                if not (self._collector_ok() and (method, path) in COLLECTOR_ROUTES):
                    return self._json(401, {"error": "unauthorized"})
            for meth, rx, fn in _COMPILED:
                mm = rx.match(path)
                if mm and meth == method:
                    res = fn(self, mm)
                    code, body = res if isinstance(res, tuple) else (200, res)
                    return self._json(code, body)
            return self._json(404, {"error": "not found"})
        except Handled:
            pass
        except Redirect as r:
            self._send(302, b"", "text/plain", {"Location": r.url})
        except HttpError as e:
            self._json(e.code, {"error": e.msg})
        except ValueError as e:
            self._json(400, {"error": str(e)})
        except Exception:  # noqa: BLE001
            log.exception("خطای سرور در %s %s", method, path)
            self._json(500, {"error": "خطای داخلی سرور"})

    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")


# =============== راه‌اندازی ===============
def recover_jobs() -> None:
    with get_session() as db:
        stuck = db.scalars(select(Job).where(Job.status.in_([JobStatus.pending, JobStatus.generating]))).all()
        ids = [j.id for j in stuck]
        for j in stuck:
            j.status = JobStatus.pending
        for p in db.query(Placement).filter(Placement.ad_status == "generating").all():
            p.ad_status, p.ad_error = "failed", "سرویس وسط کار ری‌استارت شد؛ دوباره بسازید"
        db.commit()
    for jid in ids:
        _bg(run_job, jid, None, MOCK)


def scheduler_loop() -> None:
    """تا وقتی سرویس بیدار است، هر ۱۰ دقیقه اگر وقت همگام‌سازی باشد شروعش می‌کند."""
    time.sleep(20)
    while True:
        try:
            if sync.due() and not sync.is_running() and not get_setting("background.paused"):
                _bg(sync.run_daily, 720, MOCK, False, pool=_sync_pool)
        except Exception:  # noqa: BLE001
            log.exception("خطای زمان‌بند")
        time.sleep(600)


_hunter_lock = threading.Lock()


def _hunter_once(budget: int = 240) -> dict:
    from app.channels import hunter
    if not _hunter_lock.acquire(blocking=False):
        return {"skipped": "در حال اجرا"}
    try:
        return hunter.run(budget, mock=MOCK)
    finally:
        _hunter_lock.release()


def hunter_loop() -> None:
    """شکارچی کانال: هر ۱۵ دقیقه حدود ۴ دقیقه کار (وقتی همگام‌سازی اصلی در حال اجرا نیست)."""
    time.sleep(90)
    while True:
        try:
            if not get_setting("hunter.paused") and not get_setting("background.paused") and not sync.is_running():
                _hunter_once(240)
        except Exception:  # noqa: BLE001
            log.exception("خطای شکارچی")
        time.sleep(900)


def main() -> None:
    init_db()
    seed_plan()
    with get_session() as db:
        n_jobs = db.scalar(select(func.count()).select_from(Job))
        n_prod = db.query(Product).count()
    log.info("دیتابیس: %s | محتوا: %d | محصول: %d", get_engine().dialect.name, n_jobs, n_prod)
    recover_jobs()
    if not NO_SCHEDULER:
        threading.Thread(target=scheduler_loop, daemon=True, name="scheduler").start()
        threading.Thread(target=hunter_loop, daemon=True, name="hunter").start()
        threading.Thread(target=project_loop, daemon=True, name="projects").start()
        threading.Thread(target=research_loop, daemon=True, name="research").start()
    if not RUN_TOKEN:
        log.warning("RUN_TOKEN تنظیم نشده؛ API و پنل قابل ورود نیستند.")
    port = int(os.environ.get("PORT", "10000"))
    log.info("پنل روی پورت %d آماده است", port)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
