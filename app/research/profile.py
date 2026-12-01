"""
پروفایل مخاطب هر استان از روی کانال‌های عمومی تلگرامِ همان استان.

مرحله‌ها (هر کدام جدا قابل اجرا، نتیجه در جدول research_channels و research_profiles):
1. add       — فهرست کانال/گروه‌های پیداشده (از جست‌وجوی تلگرام) با شهر و استان
2. measure   — از t.me/s/<نام>: عضو، بازدید، تناوب، سهم تبلیغ و ~۴۰ پست آخر (فقط کانال‌های عمومی؛ گروه‌ها فقط فهرست می‌شوند)
3. analyze   — مدل ارزان (llm_fast_model) برای هر کانال: موضوع‌ها، لحن، زبان/گویش، لنگرهای محلی،
               پست‌های پربازدید چه هستند، شکل تبلیغ‌ها، ربط به خریدار کالای صنعتی/کشاورزی/ساختمانی
4. synthesize— جمع‌بندی استان: علاقه‌ها، گویش، لنگرهای آماده، لحن پیشنهادی، بهترین کانال‌ها برای هر نوع مخاطب
اطلاعات شخصی ذخیره نمی‌شود؛ فقط محتوای عمومی کانال‌ها.
"""
import logging
import math
import re
import time
from datetime import datetime, timezone
from statistics import median

from pydantic import BaseModel, Field
from sqlalchemy import JSON, DateTime, Float, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models import Base
from app.db.session import get_session

log = logging.getLogger("research")
MEASURE_WORKERS = 5     # خواندن هم‌زمان صفحه‌های t.me/s
ANALYZE_WORKERS = 16    # فراخوانی هم‌زمان مدل


PLATFORMS = ("telegram", "eitaa", "rubika", "bale", "instagram")
URLS = {"telegram": "https://t.me/", "eitaa": "https://eitaa.com/", "rubika": "https://rubika.ir/", "bale": "https://ble.ir/", "instagram": "https://instagram.com/"}


def _now():
    return datetime.now(timezone.utc)


class ResearchChannel(Base):
    __tablename__ = "research_channels"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(120), index=True)
    platform: Mapped[str | None] = mapped_column(String(20), default="telegram")   # telegram | eitaa | rubika | bale | instagram
    province: Mapped[str] = mapped_column(String(60), index=True)
    city: Mapped[str | None] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(20), default="channel")       # channel | group
    title: Mapped[str | None] = mapped_column(Text)
    members: Mapped[int | None] = mapped_column(Integer)
    found_by: Mapped[list] = mapped_column(JSON, default=list)               # عبارت‌های جست‌وجو
    status: Mapped[str] = mapped_column(String(20), default="new")         # new | measured | analyzed | error | skip
    error: Mapped[str | None] = mapped_column(Text)
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)
    posts: Mapped[list] = mapped_column(JSON, default=list)                  # [{t, v, ts}] متن کوتاه‌شده
    analysis: Mapped[dict] = mapped_column(JSON, default=dict)
    measured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    analyzed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)


class ResearchProfile(Base):
    __tablename__ = "research_profiles"
    province: Mapped[str] = mapped_column(String(60), primary_key=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    report: Mapped[str | None] = mapped_column(Text)
    channels: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ---------------- ۱. افزودن ----------------
def add(province: str, rows: list[dict]) -> dict:
    """rows: [{u, n, kind, t, city, q}]"""
    added = updated = 0
    with get_session() as db:
        have = {(c.platform or "telegram", c.username.lower()): c for c in db.query(ResearchChannel).filter(ResearchChannel.province == province)}
        for r in rows:
            u = re.sub(r"[^A-Za-z0-9_.]", "", str(r.get("u") or ""))[:120]
            pf = r.get("platform") if r.get("platform") in PLATFORMS else "telegram"
            if len(u) < 4:
                continue
            c = have.get((pf, u.lower()))
            if c is None:
                c = ResearchChannel(username=u, platform=pf, province=province, found_by=[], status="new", metrics={}, posts=[], analysis={}, cost_usd=0.0)
                db.add(c)
                have[(pf, u.lower())] = c
                added += 1
            else:
                updated += 1
            c.kind = "group" if r.get("kind") == "group" else "channel"
            c.title = (r.get("t") or c.title or "")[:300]
            c.members = int(r.get("n") or c.members or 0)
            if r.get("city"):
                c.city = str(r["city"])[:80]
            c.found_by = list(dict.fromkeys((c.found_by or []) + [str(q)[:60] for q in (r.get("q") or [])]))[:20]
            if c.kind == "group" and c.status in ("new", None):
                c.status = "skip"          # محتوای گروه بدون عضویت خوانده نمی‌شود
        db.commit()
    return {"added": added, "updated": updated}


# ---------------- ۲ب. ورود کانال‌هایی که در مرورگر اندازه‌گیری شده‌اند (ایتا، روبیکا، بله) ----------------
def ingest(province: str, platform: str, rows: list[dict]) -> dict:
    """rows: [{u, t, n, kind, city, q, about, posts:[{t, v, ts(iso|unix), r}]}] — پست‌ها در مرورگرِ واردشده‌ی کاربر خوانده شده‌اند."""
    from app.channels.metrics import compute
    if platform not in PLATFORMS:
        raise ValueError("platform")
    add(province, [{**r, "platform": platform} for r in rows])
    n = 0
    with get_session() as db:
        have = {c.username.lower(): c for c in db.query(ResearchChannel).filter(ResearchChannel.province == province)
                if (c.platform or "telegram") == platform}
        for r in rows:
            c = have.get(re.sub(r"[^A-Za-z0-9_.]", "", str(r.get("u") or "")).lower())
            ps = r.get("posts") or []
            if c is None or not ps:
                continue
            if c.kind == "group":          # گروه عمومی: متن پیام‌ها (شماره و آیدی افراد در مرورگر حذف شده) برای فهم دغدغه‌ها؛ بازدید ندارد
                for p in ps:
                    p["t"] = re.sub(r"(?:\+98|0)?9\d{9}|\d{7,}", "[شماره]", str(p.get("t") or ""))
                    p["t"] = re.sub(r"@[A-Za-z0-9_]{4,}", "@…", p["t"])
            posts = []
            for p in ps:
                ts = p.get("ts")
                if isinstance(ts, (int, float)):
                    ts = datetime.fromtimestamp(ts, timezone.utc)
                elif isinstance(ts, str):
                    try:
                        ts = datetime.fromisoformat(ts)
                    except ValueError:
                        ts = None
                posts.append({"text": re.sub(r"[\ud800-\udfff]", "", str(p.get("t") or ""))[:1500], "views": p.get("v"), "ts": ts, "reactions": p.get("r") or 0,
                              "likes": p.get("l"), "comments": p.get("c")})
            posts.sort(key=lambda p: p["ts"] or datetime.min.replace(tzinfo=timezone.utc))
            m = compute(posts, c.members, c.username)
            c.metrics = {**{k: v for k, v in m.items() if isinstance(v, (int, float, str, type(None)))},
                         "description": str(r.get("about") or "")[:400], "platform": platform}
            if platform == "instagram":
                c.metrics.update(ig_metrics(posts, c.members))
            c.posts = [{"t": re.sub(r"\s+", " ", p["text"]).strip()[:500], "v": p["views"],
                        "ts": p["ts"].isoformat() if p["ts"] else None,
                        **({"l": p["likes"], "c": p["comments"]} if p.get("likes") is not None else {})} for p in posts[-220:]]
            if c.status in ("new", "error", "measured", "skip", None):
                c.status, c.error, c.measured_at = "measured", None, _now()
            n += 1
        db.commit()
    return {"ingested": n}


def ig_metrics(posts: list[dict], followers: int | None) -> dict:
    """اینستاگرام: نرخ تعامل (لایک+کامنت ÷ فالوئر) روی پست‌های ۶۰ روز اخیر، و بازدید ریلز.
    بازدید ریلز «پخش» است (پخش خودکار و تکراری را هم می‌شمارد)؛ برای مقایسه با تلگرام حدود یک‌سوم تا نصف حساب شود."""
    from statistics import median
    now = datetime.now(timezone.utc)
    # لایکِ پنهان‌شده را اینستاگرام ۳ (یا کمتر) برمی‌گرداند؛ آن پست‌ها در نرخ تعامل حساب نمی‌شوند
    vis = [p for p in posts if (p.get("likes") or 0) > 3]
    rec = [p for p in vis if p.get("ts") and (now - p["ts"]).days <= 60] or vis
    if len(rec) < 3:
        rec = []
    out: dict = {"followers": followers}
    if not rec:
        return out
    eng = [(p["likes"] or 0) + (p["comments"] or 0) for p in rec]
    out["median_likes"] = round(median([p["likes"] or 0 for p in rec]))
    out["median_comments"] = round(median([p["comments"] or 0 for p in rec]))
    out["engagement_rate"] = round(median(eng) / followers, 4) if followers else None
    plays = [p["views"] for p in posts if p.get("views")]
    out["median_plays"] = round(median(plays)) if plays else None
    out["play_rate"] = round(out["median_plays"] / followers, 3) if plays and followers else None
    # «بازدید معمول» هم‌سنگ تلگرام: ۴۰٪ پخش ریلز (تخمین محافظه‌کارانه؛ برای مقایسه‌ی پلتفرم‌ها و جمع مخاطب)
    out["median_views"] = round(out["median_plays"] * IG_PLAY_TO_VIEW) if plays else None
    out["expected_ad_views"] = out["median_views"]
    ts = sorted(p["ts"] for p in posts if p.get("ts"))
    if ts:
        out["last_post_days"] = (now - ts[-1]).days
        recent = [t for t in ts if (now - t).days <= 30]
        out["posts_per_day"] = round(len(recent) / 30, 2) if len(ts) > len(recent) else round(len(ts) / max(1, (now - ts[0]).days or 1), 2)
    return out


IG_PLAY_TO_VIEW = 0.4


# ---------------- ۲. اندازه‌گیری ----------------
def measure(province: str, deadline: float, min_members: int = 500, limit: int = 40) -> dict:
    from app.channels.metrics import compute
    from app.channels.telegram import fetch_telegram
    with get_session() as db:
        todo = [(c.id, c.username) for c in db.query(ResearchChannel).filter(
            ResearchChannel.province == province, ResearchChannel.status == "new",
            ResearchChannel.members >= min_members).order_by(ResearchChannel.members.desc()).limit(limit * 3)
            if (c.platform or "telegram") == "telegram"][:limit]
    def one(cid, u):
        if time.monotonic() > deadline:
            return 0
        try:
            d = fetch_telegram(u)
            posts = d["post_list"]
            if d.get("min_post_id") and len(posts) < 40:
                try:
                    posts = fetch_telegram(u, before=d["min_post_id"])["post_list"] + posts
                except Exception:  # noqa: BLE001
                    pass
            m = compute(posts, d.get("members"), u)
            keep = [{"t": re.sub(r"\s+", " ", p.get("text") or "").strip()[:500], "v": p.get("views"),
                     "ts": p["ts"].isoformat() if p.get("ts") else None} for p in posts[-45:]]
            with get_session() as db:
                c = db.get(ResearchChannel, cid)
                c.members = d.get("members") or c.members
                c.title = d.get("title") or c.title
                c.metrics = {**{k: v for k, v in m.items() if isinstance(v, (int, float, str, type(None)))},
                             "description": (d.get("description") or "")[:400]}
                c.posts = keep
                c.status, c.error, c.measured_at = "measured", None, _now()
                db.commit()
        except Exception as e:  # noqa: BLE001
            with get_session() as db:
                c = db.get(ResearchChannel, cid)
                c.status, c.error = "error", str(e)[:300]
                db.commit()
        time.sleep(0.5)
        return 1
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=MEASURE_WORKERS) as ex:
        done = sum(ex.map(lambda x: one(*x), todo))
    return {"measured": done, "left": max(0, len(todo) - done)}


# ---------------- ۳. تحلیل هر کانال ----------------
class ChannelRead(BaseModel):
    summary: str = Field(description="یک جمله: این کانال چیست و مخاطبش کیست")
    topics: list[str] = Field(default_factory=list, description="۳ تا ۶ موضوع اصلی پست‌ها")
    tone: str = Field(default="", description="لحن غالب: رسمی خبری | خودمانی | طنز | احساسی | آگهی‌محور | ...")
    language: str = Field(default="فارسی", description="زبان/گویش غالب: فارسی، ترکی آذری، کردی سورانی، کردی کرمانجی، لری، ...")
    local_anchors: list[str] = Field(default_factory=list, description="لنگرهای ذهنی محلی: مناسبت‌ها، دغدغه‌ها، افتخارها، "
                                     "مشکلات، فصل‌ها، اصطلاحات بومی که مردم این شهر با آن درگیرند (هر کدام کوتاه)")
    top_post_pattern: str = Field(default="", description="پست‌های پربازدیدتر از چه جنسی‌اند (با توجه به عدد بازدید)")
    ads_seen: str = Field(default="", description="چه نوع تبلیغ‌هایی در کانال دیده می‌شود و با چه قالبی")
    buyer_fit: dict[str, int] = Field(default_factory=dict, description="تناسب مخاطب با خریدار هر گروه، ۰ تا ۳: "
                                      "کشاورز، کارگاه_صنعتی، ساختمان_پیمانکار، تعمیرکار_فنی، کارجو")
    usable: bool = Field(default=True, description="برای تبلیغ کالای صنعتی/کشاورزی/ساختمانی قابل استفاده است؟")


def _posts_text(posts: list[dict], n: int = 30) -> str:
    vs = [p["v"] for p in posts if p.get("v")]
    med = median(vs) if vs else 0
    out = []
    for p in posts[-n:]:
        if not p.get("t"):
            continue
        rel = f"{p['v'] / med:.1f}×" if med and p.get("v") else "?"
        out.append(f"- ({rel}) {p['t'][:260]}")
    return "\n".join(out)


MIN_VIEWS = 200


def active_enough(c) -> bool:
    """ارزش تحلیل با مدل: گروه‌ها (متن‌شان برای دغدغه‌ها) همیشه؛ کانال‌ها فقط اگر بازدید معمول ≥۲۰۰ و در ۳۰ روز اخیر فعال باشند."""
    if c.kind == "group":
        return bool(c.posts)
    m = c.metrics or {}
    if (m.get("median_views") or 0) < MIN_VIEWS:
        return False
    if (m.get("last_post_days") or 0) > 30:
        return False
    return (m.get("posts_per_day") or 0) >= 0.2 or (c.platform or "telegram") == "instagram"


READ_SYSTEM = ("تو پژوهشگر بازار و رسانه‌ی محلی ایران هستی. از روی پست‌های اخیر یک کانال تلگرام محلی، مخاطبش را بشناس "
               "تا فروشگاه «کاروان صنعت» (ابزار، کالای صنعتی، کشاورزی و ساختمانی) بداند با چه زبان و لنگر ذهنی‌ای با این "
               "مخاطب حرف بزند. عدد داخل پرانتز بازدید هر پست نسبت به میانه‌ی کانال است (۲.۰× یعنی دو برابر معمول). "
               "دقیق و مشخص بنویس؛ کلی‌گویی نکن. فقط چیزی بگو که از پست‌ها برمی‌آید. خروجی فقط JSON.")


def workers() -> int:
    """هم‌زمانی تحلیل هر استان؛ از تنظیم research.workers (بدون دیپلوی عوض می‌شود)."""
    from app.db.session import get_setting
    try:
        return max(1, min(64, int(get_setting("research.workers") or ANALYZE_WORKERS)))
    except (TypeError, ValueError):
        return ANALYZE_WORKERS


def analyze_model() -> str:
    """مدل تحلیل کانال: از تنظیم research.analyze_model (بی‌نیاز به دیپلوی عوض می‌شود)، وگرنه مدل سبک پیش‌فرض."""
    from app.config import get_settings
    from app.db.session import get_setting
    return get_setting("research.analyze_model") or get_settings().llm_fast_model


_SURR = re.compile(r"[\ud800-\udfff]")


def read_channel(province, u, title, city, m, posts, model):
    from app.brain.llm import get_llm
    user = _SURR.sub("", f"کانال: @{u} — {title or ''} | شهر: {city or '?'} | استان: {province}\n"
            f"توضیح کانال: {(m or {}).get('description', '')}\n"
            f"پست‌های اخیر:\n{_posts_text(posts or [])}\n\nاسکیما: {ChannelRead.model_json_schema()}")
    # شکسته شدن ایموجی‌ها هنگام برش متن در مرورگر (نیمه‌ی جفت UTF-16) ارسال به مدل را می‌شکند
    r = get_llm(model).generate_json(READ_SYSTEM, user, ChannelRead)
    return r.data, (r.cost_usd or 0.0)


def model_test(province: str, models: list[str], n: int = 12) -> dict:
    """همان کانال‌ها (که قبلاً تحلیل شده‌اند) با چند مدل؛ خروجی کنار هم برای مقایسه‌ی کیفیت و هزینه. چیزی ذخیره نمی‌شود."""
    from concurrent.futures import ThreadPoolExecutor
    with get_session() as db:
        rows = [(c.username, c.title, c.city, c.metrics, c.posts, c.analysis) for c in db.query(ResearchChannel).filter(
            ResearchChannel.province == province, ResearchChannel.status == "analyzed", ResearchChannel.kind != "group")
            .order_by(ResearchChannel.members.desc().nullslast()).limit(n * 3)][::3][:n]
    out = {"channels": [r[0] for r in rows], "baseline": [r[5] for r in rows], "models": {}}
    for model in models:
        def go(r, model=model):
            t = time.monotonic()
            try:
                d, cost = read_channel(province, r[0], r[1], r[2], r[3], r[4], model)
                return {"ok": True, "cost": cost, "sec": round(time.monotonic() - t, 1), "data": d.model_dump()}
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "error": str(e)[:200], "sec": round(time.monotonic() - t, 1)}
        with ThreadPoolExecutor(max_workers=6) as ex:
            res = list(ex.map(go, rows))
        out["models"][model] = {"results": res, "cost": round(sum(x.get("cost") or 0 for x in res), 5),
                                "ok": sum(1 for x in res if x["ok"]), "sec": round(sum(x["sec"] for x in res) / max(1, len(res)), 1)}
    return out


def analyze(province: str, deadline: float, limit: int = 30, mock: bool = False) -> dict:
    with get_session() as db:
        # فیلتر ارزان قبل از مدل: کانال مرده یا کم‌بازدید تحلیل نمی‌شود («low»)؛ فقط کانال‌های فعال به مدل می‌روند
        for c in db.query(ResearchChannel).filter(ResearchChannel.province == province, ResearchChannel.status == "measured"):
            if not active_enough(c):
                c.status = "low"
        db.commit()
        todo = [(c.id, c.username, c.title, c.city, c.metrics, c.posts) for c in db.query(ResearchChannel).filter(
            ResearchChannel.province == province, ResearchChannel.status == "measured").limit(limit)]
    done, cost = 0, 0.0
    model = analyze_model()
    def one(item):
        cid, u, title, city, m, posts = item
        if time.monotonic() > deadline:
            return 0, 0.0
        try:
            if mock:
                data, c_usd = ChannelRead(summary="نمونه", topics=["خبر"], usable=True), 0.0
            else:
                data, c_usd = read_channel(province, u, title, city, m, posts, model)
            with get_session() as db:
                c = db.get(ResearchChannel, cid)
                c.analysis, c.status, c.analyzed_at = data.model_dump(), "analyzed", _now()
                c.cost_usd = (c.cost_usd or 0) + c_usd
                db.commit()
            return 1, c_usd
        except Exception as e:  # noqa: BLE001
            log.warning("تحلیل @%s ناموفق: %s", u, e)
            with get_session() as db:
                c = db.get(ResearchChannel, cid)
                c.status, c.error = "error", ("analysis: " + str(e))[:300]
                db.commit()
            return 0, 0.0
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1 if mock else workers()) as ex:
        res = list(ex.map(one, todo))
    done, cost = sum(r[0] for r in res), sum(r[1] for r in res)
    return {"analyzed": done, "cost_usd": round(cost, 4)}


# ---------------- ۴. جمع‌بندی استان ----------------
class Anchor(BaseModel):
    anchor: str
    why: str = ""
    fits: list[str] = Field(default_factory=list, description="برای کدام گروه کالا/خریدار")
    example_hook: str = Field(default="", description="یک نمونه جمله‌ی آگهی با این لنگر (کوتاه، به لحن مناسب)")


class ProvinceProfile(BaseModel):
    overview: str
    languages: list[str] = Field(default_factory=list, description="زبان‌ها/گویش‌ها و کجا")
    interests: list[str] = Field(default_factory=list)
    concerns: list[str] = Field(default_factory=list, description="دغدغه‌ها و مشکلات پرتکرار")
    anchors: list[Anchor] = Field(default_factory=list)
    tone_advice: str = ""
    city_notes: list[str] = Field(default_factory=list, description="تفاوت‌های مهم شهرها با هم")
    avoid: list[str] = Field(default_factory=list, description="چه چیزهایی در آگهی نگوییم/نکنیم")


def synthesize(province: str, mock: bool = False, extra: str = "") -> dict:
    from app.brain.llm import get_llm
    from app.config import get_settings
    with get_session() as db:
        rows = db.query(ResearchChannel).filter(ResearchChannel.province == province,
                                                ResearchChannel.status == "analyzed").all()
        items = [(c.username, c.city, c.members, c.metrics or {}, c.analysis or {}) for c in rows]
    if not items:
        raise ValueError("هنوز کانالی تحلیل نشده")
    lines = []
    for u, city, n, m, a in sorted(items, key=lambda x: -(x[2] or 0)):
        if not a.get("usable", True):
            continue
        lines.append(f"@{u} ({city or '?'}، {n or 0} عضو، میانه‌ی بازدید {m.get('median_views') or '?'}): {a.get('summary', '')} | "
                     f"موضوع: {'، '.join(a.get('topics', [])[:5])} | لحن: {a.get('tone', '')} | زبان: {a.get('language', '')} | "
                     f"لنگرها: {'، '.join(a.get('local_anchors', [])[:6])} | پربازدید: {a.get('top_post_pattern', '')}")
    system = ("تو استراتژیست بازاریابی محلی هستی. از تحلیل کانال‌های محلی یک استان، پروفایل مخاطب آن استان را بساز "
              "برای فروشگاه «کاروان صنعت» (ابزار و کالای صنعتی، کشاورزی، ساختمانی). هدف: آگهی‌ای که به جای معرفی خشک کالا، "
              "از لنگرهای ذهنی همین مردم استفاده کند (یک ابزار، یک روش، یک مناسبت یا جشنواره‌ی کوچک، دغدغه‌ی فصلی، زبان بومی). "
              "مشخص و قابل اجرا بنویس و فقط به داده‌ها تکیه کن. خروجی فقط JSON.")
    user = f"استان: {province}\n{extra}\nکانال‌ها:\n" + "\n".join(lines[:80]) + f"\n\nاسکیما: {ProvinceProfile.model_json_schema()}"
    if mock:
        prof, c_usd = ProvinceProfile(overview="نمونه"), 0.0
    else:
        r = get_llm(get_settings().llm_fast_model).generate_json(system, user, ProvinceProfile)
        prof, c_usd = r.data, (r.cost_usd or 0.0)
    with get_session() as db:
        p = db.get(ResearchProfile, province) or ResearchProfile(province=province)
        p.data, p.channels, p.updated_at = prof.model_dump(), len(lines), _now()
        p.cost_usd = c_usd + sum((c.cost_usd or 0) for c in db.query(ResearchChannel).filter(ResearchChannel.province == province))
        db.merge(p)
        db.commit()
    return {"province": province, "channels": len(lines), "profile": prof.model_dump(), "cost_usd": round(c_usd, 4)}


def status(province: str) -> dict:
    from collections import Counter
    with get_session() as db:
        rows = db.query(ResearchChannel).filter(ResearchChannel.province == province).all()
        prof = db.get(ResearchProfile, province)
        return {"province": province, "by_status": dict(Counter(c.status for c in rows)),
                "kinds": dict(Counter(c.kind for c in rows)), "total": len(rows),
                "cost_usd": round(sum(c.cost_usd or 0 for c in rows), 4),
                "profile_at": prof.updated_at.isoformat() if prof and prof.updated_at else None}


def channels(province: str) -> list[dict]:
    with get_session() as db:
        rows = db.query(ResearchChannel).filter(ResearchChannel.province == province).order_by(ResearchChannel.members.desc().nullslast()).all()
        return [{"u": c.username, "platform": c.platform or "telegram", "kind": c.kind, "city": c.city, "title": c.title, "members": c.members, "status": c.status,
                 "median_views": (c.metrics or {}).get("median_views"), "ads_per_day": (c.metrics or {}).get("ads_per_day"),
                 "posts_per_day": (c.metrics or {}).get("posts_per_day"), "analysis": c.analysis, "error": c.error} for c in rows]


def profile(province: str) -> dict | None:
    with get_session() as db:
        p = db.get(ResearchProfile, province)
        return {"province": p.province, "data": p.data, "channels": p.channels, "cost_usd": p.cost_usd,
                "updated_at": p.updated_at.isoformat() if p.updated_at else None} if p else None


def run(province: str, budget_sec: int = 600, mock: bool = False, min_members: int = 500, analyze_too: bool = True) -> dict:
    """تا تمام شدن وقت: نوبتی ۲۰ کانال اندازه‌گیری و ۲۰ کانال تحلیل.
    min_members پایین‌تر برای کانال‌های شهرهای کوچک که عضو کم ولی بازدید واقعی دارند."""
    deadline = time.monotonic() + budget_sec
    out = {"measured": 0, "analyzed": 0, "cost_usd": 0.0}
    with get_session() as db:          # کانال‌هایی که فقط مرحله‌ی تحلیل‌شان خطا داده (مثلاً سقف کلید مدل) دوباره در صف
        for c in db.query(ResearchChannel).filter(ResearchChannel.province == province, ResearchChannel.status == "error"):
            if (c.error or "").startswith("analysis") and c.posts:
                c.status, c.error = "measured", None
        db.commit()
    from app.db.session import get_setting
    cap = float(get_setting("research.cost_cap") or 1.5)     # سقف هزینه‌ی مدل برای هر استان در هر اجرا (دلار)
    while time.monotonic() < deadline:
        if out["cost_usd"] > cap:
            log.warning("سقف هزینه‌ی تحلیل %s (%.2f$) پر شد؛ توقف", province, cap)
            analyze_too = False
        m = measure(province, deadline, min_members=min_members, limit=40)
        a = analyze(province, deadline, limit=48, mock=mock) if analyze_too else {"analyzed": 0, "cost_usd": 0.0}
        out["measured"] += m["measured"]
        out["analyzed"] += a["analyzed"]
        out["cost_usd"] += a["cost_usd"]
        if not m["measured"] and not a["analyzed"]:
            break
    return out


def summary() -> dict:
    """استان ← پلتفرم ← وضعیت ← تعداد (سبک، برای دیدن پیشرفت جمع‌آوری)."""
    from sqlalchemy import func
    out = {}
    with get_session() as db:
        for pv, pf, st, n in db.query(ResearchChannel.province, ResearchChannel.platform, ResearchChannel.status, func.count()) \
                .group_by(ResearchChannel.province, ResearchChannel.platform, ResearchChannel.status):
            out.setdefault(pv, {}).setdefault(pf or "telegram", {})[st] = n
    return out


def provinces_with_channels(status: str = "new") -> list[str]:
    from sqlalchemy import func
    with get_session() as db:
        return [p for (p,) in db.query(ResearchChannel.province).filter(ResearchChannel.status == status)
                .group_by(ResearchChannel.province).order_by(func.count().desc())]


def province_stats(province: str) -> dict:
    import json
    from pathlib import Path
    f = Path(__file__).resolve().parent.parent / "data" / "province_stats.json"
    try:
        return json.loads(f.read_text(encoding="utf-8")).get(province) or {}
    except Exception:  # noqa: BLE001
        return {}


def provinces() -> list[dict]:
    from collections import Counter
    with get_session() as db:
        n = Counter(p for (p,) in db.query(ResearchChannel.province).all())
        an = Counter(p for (p,) in db.query(ResearchChannel.province).filter(ResearchChannel.status == "analyzed").all())
        prof = {p.province: p.updated_at for p in db.query(ResearchProfile).all()}
    return [{"province": p, "channels": c, "analyzed": an.get(p, 0),
             "profile_at": prof[p].isoformat() if prof.get(p) else None} for p, c in n.most_common()]


# اسم شهرهایی که کلمه‌ی عام هم هستند؛ فقط وقتی به‌عنوان کلمه‌ی جدا در عنوان آمده باشند پذیرفته می‌شوند
GENERIC_CITIES = {"آباد", "ریز", "مهر", "بنک", "شنبه", "کلمه", "تخت", "فین", "حر", "بار", "راز", "زیارت", "آوا", "قاضی", "سوق", "باشت", "لنده",
                  "سرو", "نیر", "انار", "بم", "کیان", "بن", "کاج", "منج", "دشتک", "سده", "ایج", "اهل", "مود", "ارسک", "گشت", "سوران",
                  "محمدی", "خور", "رباط", "سطر", "توحید", "میمه", "شباب", "مزرعه", "قدس", "گلستان", "نور", "سامان", "داران", "دهق"}


def fix_generic_cities() -> dict:
    """برچسب شهرِ اشتباه از تطبیق زیررشته‌ای (مثلاً «...آباد» → شهر «آباد») را پاک می‌کند."""
    fixed = 0
    with get_session() as db:
        for c in db.query(ResearchChannel).filter(ResearchChannel.city.in_(GENERIC_CITIES)):
            t = " " + re.sub(r"[|_.\-:،,()#@]", " ", (c.title or "").replace("ي", "ی").replace("ك", "ک")) + " "
            if f" {c.city} " not in t:
                c.city = None
                fixed += 1
        db.commit()
    return {"fixed": fixed}



IDEA_COLS = ["#", "ایده", "محصول کاروان", "شاهد از داده", "کجا", "قالب", "پیام نمونه", "معیار موفقیت"]


def ideas(province: str) -> dict:
    """ایده‌های تست عملی و گزارش دستی هر استان (app/data/research_ideas.json؛ از docs/research ساخته می‌شود)."""
    import json
    from pathlib import Path
    f = Path(__file__).resolve().parents[1] / "data" / "research_ideas.json"
    try:
        d = json.loads(f.read_text(encoding="utf-8")).get(province) or {}
    except (OSError, ValueError):
        d = {}
    return {"cols": IDEA_COLS, "ideas": d.get("ideas") or [], "report": d.get("report") or ""}


def refresh_metrics(deadline: float, days: int = 7, limit: int = 300) -> dict:
    """به‌روزرسانی هفتگی ارزان: فقط عدد و پست‌های کانال‌های تلگرام سالم را دوباره می‌خواند؛ تحلیل مدل دست نمی‌خورد (هزینه‌ی مدل صفر)."""
    from datetime import timedelta
    from app.channels.metrics import compute
    from app.channels.telegram import fetch_telegram
    old = _now() - timedelta(days=days)
    with get_session() as db:
        todo = [(c.id, c.username) for c in db.query(ResearchChannel).filter(
            ResearchChannel.status.in_(["analyzed", "low"]), ResearchChannel.measured_at < old)
            .order_by(ResearchChannel.measured_at).limit(limit * 2) if (c.platform or "telegram") == "telegram"][:limit]
    n = 0
    for cid, u in todo:
        if time.monotonic() > deadline:
            break
        try:
            d = fetch_telegram(u)
            posts = d["post_list"]
            m = compute(posts, d.get("members"), u)
            with get_session() as db:
                c = db.get(ResearchChannel, cid)
                c.members = d.get("members") or c.members
                desc = (c.metrics or {}).get("description", "")
                c.metrics = {**{k: v for k, v in m.items() if isinstance(v, (int, float, str, type(None)))}, "description": desc}
                prev = {p.get("ts"): p for p in (c.posts or [])}
                for p in posts:
                    ts = p["ts"].isoformat() if p.get("ts") else None
                    prev[ts] = {"t": re.sub(r"\s+", " ", p.get("text") or "").strip()[:500], "v": p.get("views"), "ts": ts}
                c.posts = sorted(prev.values(), key=lambda x: x.get("ts") or "")[-480:]   # پست‌های فصل‌های قبل هم می‌مانند
                if c.status == "low" and active_enough(c):
                    c.status = "measured"                                                  # کانالی که جان گرفته، به صف تحلیل برمی‌گردد
                c.measured_at = _now()
                db.commit()
            n += 1
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.0)
    return {"refreshed": n}
