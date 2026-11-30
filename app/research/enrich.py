"""
مرحله‌ی دوم پژوهش استان: دقیق‌تر کردن داده‌ی کانال‌ها و جمع‌بندی بر پایه‌ی شاهد.

- geo_tag     — مدل ارزان، دسته‌ای: هر کانال واقعاً مال کجاست؟ (شهر/استان خودش، استان دیگر، اقلیم کردستان عراق، سراسری، خارجی)
                کانال‌های بیرون از استان حذف نمی‌شوند؛ در «سبد جدا» می‌مانند.
- deepen      — برای کانال‌های بومیِ پربازدید، پست‌های قدیمی‌تر (چند ماه) هم خوانده می‌شود تا لنگرهای فصلی از داده دربیاید.
- measure_text— بدون مدل: درصد کردی/ترکی/فارسی (از روی حروف و واژه‌ها)، سهم پست‌های هر گروه خریدار (از روی واژه‌ها)،
                تبلیغ‌های رقبا (ابزار/پمپ/کشاورزی/ساختمان) و ساعت‌های پربازدید.
- synthesize_v2 — پروفایل جدا برای هر گروه زبانی، وزن‌دهی با بازدید واقعی؛ برای هر لنگر شاهد: چند کانال، چند پست،
                بازدید نسبت به معمول، دو نمونه پست.
"""
import logging
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median

from pydantic import BaseModel, Field

from app.db.session import get_session
from app.research import quality as Q
from app.research.profile import ResearchChannel, ResearchProfile, _now

log = logging.getLogger("research.enrich")
TEHRAN = timezone(timedelta(hours=3, minutes=30))

# ---------------- زبان ----------------
_KU = re.compile(r"[ێڕڵڤەۆ]")                         # حروف ویژه‌ی کردی سورانی (ە، ێ، ڕ، ڵ، ۆ، ڤ)
_KU_WORDS = re.compile(r"(?:^|\s)(?:لە|بۆ|کە|ئەو|ئەم|دەکات|نییە|هەیە|شار|خەڵک|بەڕێز)(?:\s|$)")
_AZ = re.compile(r"(?:^|\s)(?:اوچون|ایله|ایچون|اولان|اولوب|اولسون|بیز|سیز|چوخ|ایندی|بوگون|گؤره|یاخشی|سیزین|بیزیم|دئدی|ائل|ائو|گلدی|"
                 r"اولدو|وار|یوخ|نئجه|هامی|هر‌کس|ساغ‌اول|سالامات|خبرلری|خبرلر|دیر|دیر|میز|نیز|لاری|لری)(?:\s|$)")
_AZ_CH = re.compile(r"[ؤۆۇ]")


def lang_shares(posts: list[dict]) -> dict:
    texts = [p.get("t") or "" for p in posts if p.get("t")]
    if not texts:
        return {"ku": 0.0, "az": 0.0, "n": 0}
    ku = sum(1 for t in texts if len(_KU.findall(t)) >= 3 or _KU_WORDS.search(t))
    az = sum(1 for t in texts if len(_AZ.findall(t)) >= 2 or (len(_AZ_CH.findall(t)) >= 2 and not _KU.search(t)))
    return {"ku": round(ku / len(texts), 2), "az": round(az / len(texts), 2), "n": len(texts)}


# ---------------- گروه‌های خریدار (از روی واژه) ----------------
def _w(*words):
    """واژه‌ی کامل (نه بخشی از واژه‌ی دیگر)"""
    return r"(?:^|[\s،.,:;!؟?#«»()\-])(?:" + "|".join(words) + r")(?=$|[\s،.,:;!؟?#«»()\-])"


BUYER_RX = {
    "کشاورز": re.compile(r"کشاورز|باغدار|باغات|زراعت|آبیاری|چاه آب|چاه کشاورزی|دامدار|دامپرور|مرغدار|سمپاش|تراکتور|جهاد کشاورزی|"
                         + _w("باغ", "کشت", "برداشت", "سیب", "گندم", "چغندر", "یونجه", "دام", "گاو", "گوسفند", "کود", "بذر")),
    "کارگاه_صنعتی": re.compile(r"کارگاه|کارخانه|شهرک صنعتی|تولیدی|جوشکار|تراشکار|ریخته‌گری|ماشین‌آلات|ماشین آلات|خط تولید|" + _w("صنعت", "صنایع", "قالب")),
    "ساختمان_پیمانکار": re.compile(r"ساخت‌وساز|ساخت و ساز|پیمانکار|بنایی|مصالح|سیمان|میلگرد|لوله‌کشی|لوله کشی|تأسیسات|تاسیسات|پروانه ساختمان|بتن|" + _w("ساختمان", "آهن")),
    "تعمیرکار_فنی": re.compile(r"تعمیرکار|تعمیرگاه|مکانیک|برق‌کار|برقکار|سیم‌کشی|فنی و حرفه|لوازم یدکی|" + _w("تعمیر", "ابزار", "قطعات")),
    "کارجو": re.compile(r"استخدام|کاریابی|جویای کار|آگهی کار|نیروی کار|جذب نیرو|کارگر ساده|فرصت شغلی|" + _w("شغل", "بیکاری", "نیازمندیم")),
}
COMPETE_RX = re.compile(r"ابزار|دریل|فرز|جوش|کمپرسور|موتور\s?برق|ژنراتور|پمپ|الکتروموتور|لوله|اتصالات|شیرآلات|سمپاش|اره|تراکتور|"
                        r"آبیاری|قطره‌ای|کابل|تابلو برق|بالابر|جرثقیل|مصالح")
_HANDLE = re.compile(r"@([A-Za-z][A-Za-z0-9_]{3,31})")


def buyer_shares(posts: list[dict]) -> dict:
    texts = [p.get("t") or "" for p in posts if p.get("t")]
    if not texts:
        return {}
    return {k: round(sum(1 for t in texts if rx.search(t)) / len(texts), 3) for k, rx in BUYER_RX.items()}


def fit_from_share(s: float) -> int:
    return 3 if s >= 0.25 else 2 if s >= 0.12 else 1 if s >= 0.05 else 0


# ---------------- جغرافیا ----------------
class GeoItem(BaseModel):
    id: int
    scope: str = Field(description="یکی از: city | province | other_province | iraq_kurdistan | national | foreign")
    place: str = Field(default="", description="شهر یا استان یا منطقه‌ی اصلی مخاطب")


class GeoBatch(BaseModel):
    items: list[GeoItem]


SCOPE_NAME = {"city": "بومی شهر", "province": "بومی استان", "other_province": "استان دیگر", "iraq_kurdistan": "اقلیم کردستان عراق",
              "national": "سراسری", "foreign": "خارجی"}
LOCAL = ("city", "province")


def analyze_model():
    from app.research.profile import analyze_model as _m
    return _m()


def geo_tag(province: str, deadline: float, batch: int = 25, mock: bool = False, redo: bool = False) -> dict:
    from app.brain.llm import get_llm
    from app.config import get_settings
    with get_session() as db:
        rows = [(c.id, c.username, c.title, c.city, (c.metrics or {}).get("description", ""), (c.analysis or {}).get("summary", ""))
                for c in db.query(ResearchChannel).filter(ResearchChannel.province == province,
                                                          ResearchChannel.status == "analyzed")
                if redo or not (c.analysis or {}).get("geo")]
    system = ("برای هر کانال تلگرام بگو مخاطب اصلی‌اش مال کجاست. scope یکی از این‌ها: city (یک شهر خاص در استان «%s»)، "
              "province (کل استان «%s» یا چند شهرش)، other_province (استان دیگری از ایران؛ نامش را در place بنویس)، "
              "iraq_kurdistan (اقلیم کردستان عراق: اربیل، سلیمانیه، دهوک و...)، national (سراسری ایران؛ خبرگزاری و کانال‌های کلی)، "
              "foreign (کشور دیگر یا کردهای خارج از کشور). کانالی که فقط خبر سراسری بازپخش می‌کند national است حتی اگر اسم شهری داشته باشد. "
              "خروجی فقط JSON.") % (province, province)
    from concurrent.futures import ThreadPoolExecutor

    def one(i):
        if time.monotonic() > deadline:
            return 0
        chunk = rows[i:i + batch]
        done = 0
        if mock:
            items = [GeoItem(id=r[0], scope="city", place=r[3] or "") for r in chunk]
        else:
            text = "\n".join(f"[{r[0]}] @{r[1]} — {r[2] or ''} | شهر حدسی: {r[3] or '?'} | توضیح: {(r[4] or '')[:160]} | خلاصه: {(r[5] or '')[:220]}"
                             for r in chunk)
            try:
                res = get_llm(analyze_model()).generate_json(system, text + f"\n\nاسکیما: {GeoBatch.model_json_schema()}", GeoBatch)
                items = res.data.items
            except Exception as e:  # noqa: BLE001
                log.warning("geo ناموفق: %s", e)
                return 0
        with get_session() as db:
            for it in items:
                c = db.get(ResearchChannel, it.id)
                if c is None or c.province != province:
                    continue
                a = dict(c.analysis or {})
                a["geo"] = {"scope": it.scope if it.scope in SCOPE_NAME else "national", "place": (it.place or "")[:60]}
                c.analysis = a
                done += 1
            db.commit()
        return done
    with ThreadPoolExecutor(max_workers=8) as ex:
        total = sum(ex.map(one, range(0, len(rows), batch)))
    return {"geo_tagged": total}


# ---------------- پست‌های قدیمی‌تر ----------------
def deepen(province: str, deadline: float, top: int = 50, pages: int = 6) -> dict:
    from app.channels.telegram import fetch_telegram
    with get_session() as db:
        rows = [c for c in db.query(ResearchChannel).filter(ResearchChannel.province == province,
                                                             ResearchChannel.status == "analyzed")
                if ((c.analysis or {}).get("geo") or {}).get("scope") in LOCAL and not (c.metrics or {}).get("deep")
                and (c.platform or "telegram") == "telegram"]
        rows.sort(key=lambda c: -((c.metrics or {}).get("median_views") or 0))
        todo = [(c.id, c.username) for c in rows[:top]]

    def one(cid, u):
        if time.monotonic() > deadline:
            return 0
        got, before = [], None
        try:
            d = fetch_telegram(u)
            before = d.get("min_post_id")
            for _ in range(pages):
                if not before or time.monotonic() > deadline:
                    break
                dd = fetch_telegram(u, before=before)
                got = dd["post_list"] + got
                before = dd.get("min_post_id")
                time.sleep(0.4)
        except Exception as e:  # noqa: BLE001
            log.info("deepen @%s: %s", u, e)
        old = [{"t": re.sub(r"\s+", " ", p.get("text") or "").strip()[:400], "v": p.get("views"),
                "ts": p["ts"].isoformat() if p.get("ts") else None} for p in got if p.get("text")]
        with get_session() as db:
            c = db.get(ResearchChannel, cid)
            seen = {(p.get("ts"), (p.get("t") or "")[:40]) for p in (c.posts or [])}
            merged = [p for p in old if (p["ts"], p["t"][:40]) not in seen] + list(c.posts or [])
            c.posts = merged[-220:]
            c.metrics = {**(c.metrics or {}), "deep": True,
                         "oldest": min((p["ts"] for p in c.posts if p.get("ts")), default=None)}
            db.commit()
        return 1
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, min(8, workers))) as ex:
        n = sum(ex.map(lambda x: one(*x), todo))
    return {"deepened": n}



def _eligible(p: dict, self_name: str = "") -> bool:
    """پست قابل مقایسه: متن واقعی (۶۰+ نویسه)، تبلیغ نیست، بازدیدش کامل شده."""
    from app.channels.metrics import classify_post
    t = (p.get("t") or "").strip()
    return bool(p.get("v")) and len(t) >= 60 and not _fresh(p) and classify_post(t, self_name) == "content"


def _top(posts: list[dict], self_name: str = "") -> dict:
    """id(پست) ← آیا در ربع پربازدیدِ همان کانال و همان ماه است؟
    مقایسه در همان ماه، چون پست قدیمی‌تر بازدید بیشتری جمع کرده و کانال هم در طول سال بزرگ/کوچک می‌شود."""
    el = [p for p in posts if _eligible(p, self_name)]
    if len(el) < 8:
        return {}
    by = defaultdict(list)
    for p in el:
        by[(p.get("ts") or "")[:7]].append(p)
    def mark(ps):
        # بر اساس رتبه، نه آستانه: با بازدیدهای برابر (گرد شده) هم دقیقاً یک‌چهارم «پربازدید» می‌شوند
        ps = sorted(ps, key=lambda p: (-p["v"], p.get("ts") or ""))
        k = max(1, round(len(ps) / 4))
        return {id(p): i < k for i, p in enumerate(ps)}
    glob = mark(el)
    out = {}
    for _, ps in by.items():
        if len(ps) >= 8:
            out.update(mark(ps))
        else:
            out.update({id(p): glob[id(p)] for p in ps})
    return out


def _q75(posts: list[dict]) -> float:
    vs = sorted(p["v"] for p in posts if _eligible(p))
    return vs[int(len(vs) * 0.75)] if len(vs) >= 8 else 0


def _fresh(p: dict) -> bool:
    try:
        return (datetime.now(TEHRAN) - datetime.fromisoformat(p["ts"])).total_seconds() < 2 * 86400
    except (KeyError, TypeError, ValueError):
        return False


def _lift(flags: list[bool]) -> float | None:
    """سهم پست‌ها در ربع پربازدید هر کانال، نسبت به ۲۵٪ مورد انتظار. ۱ = معمولی، ۱.۴ = ۴۰٪ بیشتر از انتظار در پربازدیدها."""
    return round((sum(flags) / len(flags)) / 0.25, 2) if len(flags) >= 10 else None

def deepen_year(province: str, deadline: float, top: int = 25, points: int = 12, workers: int = 4) -> dict:
    """برای پربازدیدترین کانال‌های بومی: یک صفحه از هر ماهِ ۱۲ ماه گذشته (با پرش روی شماره‌ی پست)،
    تا لنگرهای فصلی (سمپاشی بهار، آبیاری تابستان، برداشت پاییز) هم از داده دربیاید، نه فقط ماه‌های اخیر."""
    from app.channels.telegram import fetch_telegram
    with get_session() as db:
        rows = [c for c in db.query(ResearchChannel).filter(ResearchChannel.province == province, ResearchChannel.status == "analyzed")
                if ((c.analysis or {}).get("geo") or {}).get("scope") in LOCAL and not (c.metrics or {}).get("year")
                and (c.platform or "telegram") == "telegram"]
        rows.sort(key=lambda c: -((c.metrics or {}).get("median_views") or 0))
        todo = [(c.id, c.username) for c in rows[:top]]

    def one(cid, u):
        if time.monotonic() > deadline:
            return 0
        got = []
        try:
            d = fetch_telegram(u)
            hi, lo = d.get("max_post_id"), d.get("min_post_id")
            ts = [p["ts"] for p in d["post_list"] if p.get("ts")]
            if not hi or not lo or len(ts) < 2 or hi == lo:
                raise ValueError("شماره‌ی پست نامعلوم")
            per_day = (hi - lo) / max((max(ts) - min(ts)).total_seconds() / 86400, 0.05)
            step = max(20, int(per_day * 30))
            for k in range(1, points + 1):
                before = hi - k * step
                if before <= 1 or time.monotonic() > deadline:
                    break
                got += fetch_telegram(u, before=before)["post_list"]
                time.sleep(0.4)
        except Exception as e:  # noqa: BLE001
            log.info("year @%s: %s", u, e)
        add = [{"t": re.sub(r"\s+", " ", p.get("text") or "").strip()[:400], "v": p.get("views"),
                "ts": p["ts"].isoformat() if p.get("ts") else None} for p in got if p.get("text")]
        with get_session() as db:
            c = db.get(ResearchChannel, cid)
            seen = {(p.get("ts"), (p.get("t") or "")[:40]) for p in (c.posts or [])}
            merged = sorted([p for p in add if (p["ts"], p["t"][:40]) not in seen] + list(c.posts or []), key=lambda p: p.get("ts") or "")
            c.posts = merged[-480:]
            c.metrics = {**(c.metrics or {}), "year": True,
                         "oldest": min((p["ts"] for p in c.posts if p.get("ts")), default=None)}
            db.commit()
        return 1
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, min(8, workers))) as ex:
        n = sum(ex.map(lambda x: one(*x), todo))
    return {"deepened": n}


# ---------------- اندازه‌گیری بدون مدل ----------------
def measure_text(province: str) -> dict:
    from app.channels.metrics import classify_post
    hours, comp = defaultdict(list), defaultdict(lambda: {"n": 0, "channels": set(), "sample": ""})
    upd = {}
    with get_session() as db:
        rows = db.query(ResearchChannel).filter(ResearchChannel.province == province, ResearchChannel.status == "analyzed").all()
        db.expunge_all()
        for c in rows:
            posts = c.posts or []
            upd[c.id] = {"lang": lang_shares(posts), "buyer": buyer_shares(posts)}
            local = ((c.analysis or {}).get("geo") or {}).get("scope") in LOCAL
            top = _top(posts, c.username) if local else {}
            for p in posts:
                t = p.get("t") or ""
                if id(p) in top and p.get("ts"):
                    try:
                        h = datetime.fromisoformat(p["ts"]).astimezone(TEHRAN).hour
                        hours[h].append(top[id(p)])
                    except ValueError:
                        pass
                if classify_post(t, c.username) != "content" and COMPETE_RX.search(t):
                    for hnd in set(_HANDLE.findall(t)) - {c.username}:
                        k = hnd.lower()
                        comp[k]["n"] += 1
                        comp[k]["channels"].add(c.username)
                        comp[k]["sample"] = comp[k]["sample"] or t[:160]
                        comp[k]["handle"] = hnd
    # فقط همین دو فیلد نوشته می‌شود و روی آخرین نسخه‌ی هر کانال (اگر هم‌زمان داده‌ی تازه آمده باشد، رونویسی نشود)
    with get_session() as db:
        for cid, u in upd.items():
            c = db.get(ResearchChannel, cid)
            if c is not None:
                c.metrics = {**(c.metrics or {}), **u}
        db.commit()
    for c in rows:
        c.metrics = {**(c.metrics or {}), **upd.get(c.id, {})}
    hour_lift = {h: _lift(v) for h, v in sorted(hours.items()) if len(v) >= 30}
    competitors = sorted(({"handle": v["handle"], "ads": v["n"], "channels": len(v["channels"]), "sample": v["sample"]}
                          for v in comp.values() if v["n"] >= 2), key=lambda x: (-x["channels"], -x["ads"]))[:30]
    return {"hour_lift": hour_lift, "competitors": competitors, "channels": len(rows)}


# ---------------- جمع‌بندی بر پایه‌ی شاهد ----------------
class Anchor2(BaseModel):
    anchor: str
    why: str = ""
    keywords: list[str] = Field(default_factory=list, description="۳ تا ۸ واژه‌ی کوتاه که این لنگر در متن پست‌ها با آن‌ها می‌آید (برای شمردن شاهد)")
    season: str = Field(default="", description="همیشگی، یا ماه‌ها/فصل‌هایی که پررنگ است")
    fits: list[str] = Field(default_factory=list)
    hook_idea: str = Field(default="", description="ایده‌ی آگهی که از خود لنگر شروع می‌شود (یک ابزار، روش، چک‌لیست، مسابقه یا جشنواره‌ی کوچک)، نه معرفی کالا")
    example_hook: str = Field(default="", description="یک جمله‌ی آگهی کوتاه به لحن همین مخاطب")


class SegmentProfile(BaseModel):
    overview: str
    interests: list[str] = Field(default_factory=list)
    concerns: list[str] = Field(default_factory=list)
    anchors: list[Anchor2] = Field(default_factory=list)
    tone_advice: str = ""
    language_advice: str = Field(default="", description="به چه زبان/گویشی و با چه عبارت‌های بومی بنویسیم")
    city_notes: list[str] = Field(default_factory=list)
    avoid: list[str] = Field(default_factory=list)
    hypotheses: list[str] = Field(default_factory=list, description="۳ تا ۵ فرضیه‌ی قابل آزمایش با تبلیغ واقعی (مثلاً «الف از ب بیشتر کلیک می‌گیرد»)")


def _segment_of(c: ResearchChannel) -> str:
    lg = (c.metrics or {}).get("lang") or {}
    txt = ((c.analysis or {}).get("language") or "")
    if lg.get("ku", 0) >= 0.1 or ("کرد" in txt and "فارسی" not in txt[:6]):
        return "کردی‌زبان"
    if lg.get("az", 0) >= 0.05 or "ترکی" in txt or "آذری" in txt:
        return "ترکی‌زبان"
    return "فارسی/عمومی"


GENERIC = {"قیمت", "خرید", "فروش", "کار", "شهر", "بازار", "اخبار", "خبر", "ایران", "مردم", "روز", "سال", "جدید"}


def _evidence(anchor: Anchor2, chans: list[ResearchChannel]) -> dict:
    kws = [k.strip() for k in anchor.keywords if len(k.strip()) >= 3 and k.strip() not in GENERIC][:8]
    if not kws:
        return {}
    rx = re.compile("|".join(re.escape(k) for k in kws))
    hits, lifts, chs, months = [], [], set(), Counter()
    for c in chans:
        posts = c.posts or []
        top = _top(posts, getattr(c, "username", ""))
        for p in posts:
            t = p.get("t") or ""
            if rx.search(t):
                chs.add(c.username)
                if id(p) in top:
                    lifts.append(top[id(p)])
                hits.append((p.get("v") or 0, c.username, t[:200]))
                if p.get("ts"):
                    try:
                        import jdatetime
                        months[jdatetime.date.fromgregorian(date=datetime.fromisoformat(p["ts"]).date()).month] += 1
                    except Exception:  # noqa: BLE001
                        pass
    hits.sort(reverse=True)
    per = Counter(u for _, u, _ in hits)
    ev = {"measured": len(lifts), "top_channel_share": round(per.most_common(1)[0][1] / len(hits), 2) if hits else None}
    from app.research.quality import confidence
    return {**ev, "confidence": confidence({**ev, "posts": len(hits), "channels": len(chs)}),
            "posts": len(hits), "channels": len(chs), "view_lift": _lift(lifts),
            "examples": [{"u": u, "t": t} for _, u, t in hits[:2]], "months": dict(months)}


def _demand(province: str) -> list[dict]:
    try:
        from app.db.marketing import PlanCategory
        from app.tracking.history import province_demand
        d = province_demand()
        with get_session() as db:
            names = dict(db.query(PlanCategory.id, PlanCategory.name).all())
        rows = sorted(((pl, n) for (pl, st), n in d.items() if st == province), key=lambda x: -x[1])[:10]
        return [{"plan": re.sub(r"\s*\(.*?\)", "", names.get(pl, pl)), "orders": n} for pl, n in rows]
    except Exception:  # noqa: BLE001
        return []


def synthesize_v2(province: str, mock: bool = False) -> dict:
    from app.brain.llm import get_llm
    from app.config import get_settings
    tm = measure_text(province)
    with get_session() as db:
        rows = db.query(ResearchChannel).filter(ResearchChannel.province == province, ResearchChannel.status == "analyzed").all()
        db.expunge_all()
    local = [c for c in rows if ((c.analysis or {}).get("geo") or {}).get("scope") in LOCAL and (c.analysis or {}).get("usable", True)]
    outside = defaultdict(list)
    for c in rows:
        g = (c.analysis or {}).get("geo") or {}
        if g.get("scope") and g["scope"] not in LOCAL:
            outside[SCOPE_NAME.get(g["scope"], g["scope"])].append(
                {"u": c.username, "platform": c.platform or "telegram", "title": c.title, "members": c.members, "place": g.get("place"),
                 "median_views": (c.metrics or {}).get("median_views"), "summary": ((c.analysis or {}).get("summary") or "")[:160]})
    segs = defaultdict(list)
    for c in local:
        segs[_segment_of(c)].append(c)
    system = ("تو استراتژیست بازاریابی محلی هستی. از تحلیل کانال‌های بومی یک گروه زبانی در یک استان، پروفایل این مخاطب را بساز "
              "برای فروشگاه «کاروان صنعت» (ابزار، کالای صنعتی، کشاورزی، ساختمانی). لنگرها باید ماندگار باشند (فصل کار، معیشت، "
              "هویت، مناسبت تکرارشونده، دغدغه‌ی همیشگی)، نه خبر یک هفته. ایده‌ی آگهی از خود لنگر شروع شود (ابزار، روش، چک‌لیست، "
              "مسابقه یا جشنواره‌ی کوچک) و کالا در دلش بیاید. برای هر لنگر واژه‌های کلیدی کوتاهی بده که در متن پست‌ها پیدا شود. "
              "فقط به داده تکیه کن. خروجی فقط JSON.")
    out, cost = {}, 0.0
    for name, chans in segs.items():
        if len(chans) < 6:
            continue
        chans.sort(key=lambda c: -((c.metrics or {}).get("median_views") or 0))
        lines = []
        for c in chans[:150]:
            a, m = c.analysis or {}, c.metrics or {}
            dl = Q.dialect(c) if name == "کردی‌زبان" else None
            pf = {"eitaa": "ایتا", "rubika": "روبیکا", "bale": "بله", "instagram": "اینستاگرام"}.get(c.platform or "", "")
            lines.append(f"@{c.username} ({(pf + '، ') if pf else ''}{'گروه، ' if c.kind == 'group' else ''}{c.city or '?'}{'، ' + dl if dl else ''}، بازدید {m.get('median_views') or '?'}، کردی {int(100 * (m.get('lang') or {}).get('ku', 0))}٪، "
                         f"ترکی {int(100 * (m.get('lang') or {}).get('az', 0))}٪): {a.get('summary', '')} | موضوع: {'، '.join(a.get('topics', [])[:5])} | "
                         f"لنگرها: {'، '.join(a.get('local_anchors', [])[:6])} | پربازدید: {a.get('top_post_pattern', '')}")
        extra = ""
        if name == "کردی‌زبان":
            dc = Counter(Q.dialect(c) or "نامعلوم" for c in chans)
            extra = (f"\nگویش: {dict(dc)}. کردهای شمال استان (ارومیه، سلماس، خوی، ماکو، شوط، چالدران) کرمانجی و جنوب (مهاباد، بوکان، سردشت، "
                     "پیرانشهر، اشنویه) سورانی حرف می‌زنند؛ توصیه‌ی زبان را برای هر دو جدا بنویس و واژه‌ی سورانی را برای کرمانجی پیشنهاد نکن.")
        econ = Q.city_economy(chans)
        if econ:
            extra += "\nاقتصاد شهرها از سهم واقعی پست‌ها (چند برابر میانگین استان): " + " | ".join(
                f"{ct}: {'، '.join(v['lead']) or 'معمولی'}" for ct, v in list(econ.items())[:14])
        user = f"استان: {province} | گروه: {name} ({len(chans)} کانال بومی){extra}\nکانال‌ها:\n" + "\n".join(lines) + f"\n\nاسکیما: {SegmentProfile.model_json_schema()}"
        if mock:
            prof, c_usd = SegmentProfile(overview="نمونه", anchors=[Anchor2(anchor="فصل برداشت", keywords=["برداشت"])]), 0.0
        else:
            r = get_llm(get_settings().llm_fast_model).generate_json(system, user, SegmentProfile)
            prof, c_usd = r.data, (r.cost_usd or 0.0)
        cost += c_usd
        d = prof.model_dump()
        for a, raw in zip(d["anchors"], prof.anchors):
            a["evidence"] = _evidence(raw, chans)
        best = {}
        for k in BUYER_RX:
            sc = sorted(chans, key=lambda c: (-((c.metrics or {}).get("buyer") or {}).get(k, 0), -((c.metrics or {}).get("median_views") or 0)))
            best[k] = []
            for c in sc:
                if fit_from_share(((c.metrics or {}).get("buyer") or {}).get(k, 0)) < 2:
                    continue
                q = Q.quality(c)
                if q["suspect"] or (q["last_post_days"] or 0) > 30:
                    continue
                best[k].append({"u": c.username, "platform": c.platform or "telegram", "city": c.city,
                                "share": ((c.metrics or {}).get("buyer") or {}).get(k, 0), "median_views": (c.metrics or {}).get("median_views"),
                                "members": c.members, "quality": q["score"], "ad_view_ratio": q["ad_view_ratio"], "ads_per_day": q["ads_per_day"],
                                "flags": q["flags"][:2]})
                if len(best[k]) >= 12:
                    break
        d["best_channels"] = best
        d["channels"] = len(chans)
        d["cities"] = dict(Counter(c.city or "?" for c in chans).most_common(12))
        if name == "کردی‌زبان":
            d["dialects"] = dict(Counter(Q.dialect(c) or "نامعلوم" for c in chans))
        out[name] = d
    data = {"version": 2, "segments": out, "hour_lift": tm["hour_lift"], "competitors": tm["competitors"],
            "outside": {k: sorted(v, key=lambda x: -(x["members"] or 0)) for k, v in outside.items()},
            "demand": _demand(province), "local_channels": len(local),
            "platforms": Q.platforms(local),
            "city_economy": Q.city_economy(local), "reach": Q.reach(local), "coverage": Q.coverage(local),
            "quality": {"suspect": sorted(({"u": c.username, "platform": c.platform or "telegram", "city": c.city, "members": c.members,
                                            "median_views": (c.metrics or {}).get("median_views"), "flags": Q.quality(c)["flags"]}
                                           for c in local if Q.quality(c)["suspect"]), key=lambda x: -(x["members"] or 0)),
                        "inactive": sum(1 for c in local if ((c.metrics or {}).get("last_post_days") or 0) > 30),
                        "platforms": dict(Counter(c.platform or "telegram" for c in local))},
            "deep_channels": sum(1 for c in rows if (c.metrics or {}).get("deep"))}
    with get_session() as db:
        p = db.get(ResearchProfile, province) or ResearchProfile(province=province)
        old = p.data or {}
        if old and old.get("version") != 2:
            data["v1"] = old
        elif old.get("v1"):
            data["v1"] = old["v1"]
        p.data, p.channels, p.updated_at = data, len(local), _now()
        p.cost_usd = (p.cost_usd or 0) + cost
        db.merge(p)
        db.commit()
    return {"province": province, "segments": {k: v["channels"] for k, v in out.items()}, "local": len(local),
            "outside": {k: len(v) for k, v in outside.items()}, "cost_usd": round(cost, 4)}


def run_all(province: str, budget_sec: int = 1500, mock: bool = False) -> dict:
    """geo ← پست‌های قدیمی ← اندازه‌گیری متنی ← جمع‌بندی."""
    deadline = time.monotonic() + budget_sec
    out = {"geo": geo_tag(province, deadline, mock=mock)}
    out["deepen"] = deepen(province, deadline - 240) if not mock else {"deepened": 0}
    out["year"] = deepen_year(province, deadline - 200) if not mock else {"deepened": 0}
    out["synth"] = synthesize_v2(province, mock=mock)
    return out


def geo_recheck(province: str, deadline: float, mock: bool = False) -> dict:
    """کانال‌هایی که «محلی» برچسب خورده‌اند ولی بزرگ‌اند و اسم شهر/استان در عنوانشان نیست (احتمالاً سراسری) دوباره برچسب جغرافیایی می‌گیرند."""
    from app.research.langmap import CITY
    import json as _j
    from pathlib import Path
    names = {province}
    try:
        for x in _j.loads((Path(__file__).resolve().parents[1] / "data" / "prov_cities.json").read_text(encoding="utf-8")):
            if x["p"] == province:
                names |= set(x["c"])
    except (OSError, ValueError):
        pass
    names |= {c for c in CITY}
    n = 0
    with get_session() as db:
        for c in db.query(ResearchChannel).filter(ResearchChannel.province == province, ResearchChannel.status == "analyzed"):
            g = (c.analysis or {}).get("geo") or {}
            t = (c.title or "").replace("ي", "ی").replace("ك", "ک")
            if g.get("scope") in ("city", "province") and (c.members or 0) >= 30000 and not any(x in t for x in names if len(x) >= 3):
                a = dict(c.analysis or {})
                a.pop("geo", None)
                c.analysis = a
                n += 1
        db.commit()
    res = geo_tag(province, deadline, mock=mock) if n else {"tagged": 0}
    return {"rechecked": n, **res}
