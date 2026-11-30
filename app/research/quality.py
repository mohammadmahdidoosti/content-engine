"""
دقیق‌سازی پژوهش استان (بدون مدل زبانی؛ فقط از داده‌ی خود کانال‌ها):

- quality      — کیفیت هر کانال برای آگهی: بازدید جعلی/خریدنی، بازدید آگهی نسبت به پست عادی، شلوغی آگهی، فعال بودن
                 (همان امتیاز app.channels.metrics.score که برای خرید آگهی استفاده می‌شود)
- dialect      — گویش کردی: کرمانجی (شمال استان و الفبای لاتین) یا سورانی (جنوب استان)
- city_economy — اقتصاد هر شهر از روی سهم واقعی پست‌ها: کشاورزی، صنعت، ساختمان، تعمیر، کار، مرز و بار
- reach        — مخاطب تخمینی هر شهر با کم کردن هم‌پوشانی (کانال‌های یک شهر مخاطب مشترک دارند)
- coverage     — پست‌های خوانده‌شده کدام ماه‌های سال را پوشش می‌دهند (برای اعتبار لنگرهای فصلی)
"""
import re
from collections import Counter, defaultdict
from datetime import datetime

# کردهای شمال استان (ارومیه تا ماکو) بیشتر کرمانجی‌اند و جنوب (مهاباد تا سردشت) سورانی.
KURMANJI_CITIES = {"ارومیه", "سلماس", "خوی", "ماکو", "شوط", "سیه چشمه", "چالدران", "پلدشت", "بازرگان", "قطور", "تازه شهر",
                   "قره ضیاءالدین", "سیلوانه", "نوشین", "مرگنلر", "آواجیق", "سرو", "نازک", "فیرورق", "ایواوغلی", "دیزج دیز", "زرآباد"}
SORANI_CITIES = {"مهاباد", "بوکان", "سردشت", "پیرانشهر", "اشنویه", "نقده", "ربط", "میرآباد", "خلیفان", "سیمینه",
                 "گردکشانه", "نالوس", "محمدیار", "میاندوآب", "شاهین دژ", "تکاب"}
_LATIN_KU = re.compile(r"[çşêîûÇŞÊÎÛ]")
_KURMANJI_WORDS = re.compile(r"(?:^|\s)(?:ez|tu|em|hûn|ji|bi|li|dibe|heye|nîne|çawa|niha|zarok|kurmancî)(?:\s|$)", re.I)

BORDER_RX = re.compile(r"مرز|مرزی|گمرک|بازارچه|کولبر|کول‌بر|ترانزیت|کامیون|تریلی|منطقه آزاد|حق‌العمل|بار ")

ECON = ("کشاورز", "کارگاه_صنعتی", "ساختمان_پیمانکار", "تعمیرکار_فنی", "کارجو", "مرز_و_بار")


def quality(c) -> dict:
    from app.channels.metrics import score
    m = dict(c.metrics or {})
    if (getattr(c, "platform", None) or "telegram") == "rubika":
        m["view_rate"] = None          # عدد عضو روبیکا کلاً بادکرده است؛ نسبت بازدید به عضو آنجا معنی ندارد
    pf = getattr(c, "platform", None) or "telegram"
    mv, mem = (m.get("median_views") or 0), (c.members or 0)
    ig = pf == "instagram"
    if ig:
        m["view_rate"] = None          # پخش ریلز با «بازدید» تلگرام هم‌جنس نیست؛ سلامت فالوئر را نرخ تعامل می‌سنجد
    s, flags, _ = score(m, c.members)
    # روبیکا: بازدید بیش از ۵ برابر عضو = مشکوک (قاعده‌ی تأییدشده؛ شبکه‌ی «هواشناسی/دیوار/فوری استان»)
    if pf == "rubika" and mem and mv > 5 * mem and mv > 1000:
        flags.append(f"روبیکا: بازدید {mv // mem} برابر عضو؛ احتمال بازدید خریدنی (کانال حذف نمی‌شود، فقط برچسب مشکوک)")
    elif pf != "instagram" and mem and mv > 10 * mem and mv > 3000:
        flags.append(f"بازدید {mv // mem} برابر عضو؛ احتمال بازدید خریدنی (کانال حذف نمی‌شود، فقط برچسب مشکوک)")
    if ig:
        er, fol = m.get("engagement_rate"), c.members or 0
        if er is not None and fol >= 5000:
            if er < 0.002:
                s = round(s * 0.35, 1)
                flags.append(f"تعامل فقط {er * 100:.2f}٪ فالوئر؛ احتمال فالوئر فیک")
            elif er < 0.005:
                s = round(s * 0.7, 1)
                flags.append(f"تعامل کم ({er * 100:.2f}٪ فالوئر)")
            elif er > 0.25:
                flags.append("لایک بیشتر از حد معمول؛ احتمال لایک خریدنی")
    return {"score": s, "flags": flags, "view_rate": m.get("view_rate"), "ad_view_ratio": m.get("ad_view_ratio"),
            "ads_per_day": m.get("ads_per_day"), "last_post_days": m.get("last_post_days"),
            "engagement_rate": m.get("engagement_rate"),
            "suspect": any("خریدنی" in f or "فیک" in f for f in flags)}


def dialect(c) -> str | None:
    """فقط برای کانال‌هایی که کردی دارند."""
    posts = [p.get("t") or "" for p in (c.posts or [])]
    lat = sum(1 for t in posts if len(_LATIN_KU.findall(t)) >= 2 or _KURMANJI_WORDS.search(t))
    if posts and lat / len(posts) >= 0.05:
        return "کرمانجی"
    if (c.city or "") in KURMANJI_CITIES:
        return "کرمانجی"
    if (c.city or "") in SORANI_CITIES:
        return "سورانی"
    return None


def _shares(c) -> dict:
    b = dict(((c.metrics or {}).get("buyer") or {}))
    texts = [p.get("t") or "" for p in (c.posts or []) if p.get("t")]
    b["مرز_و_بار"] = round(sum(1 for t in texts if BORDER_RX.search(t)) / len(texts), 3) if texts else 0
    return b


def city_economy(chans: list) -> dict:
    """شهر ← سهم وزنی (به تعداد پست) هر گروه + نوع غالب. شهرهای با کمتر از ۸۰ پست کنار می‌روند."""
    acc, n = defaultdict(Counter), Counter()
    for c in chans:
        k = len([p for p in (c.posts or []) if p.get("t")])
        if not k or not c.city:
            continue
        for key, v in _shares(c).items():
            acc[c.city][key] += v * k
        n[c.city] += k
    base = Counter()
    for city in acc:
        for key in ECON:
            base[key] += acc[city][key]
    tot = sum(n.values()) or 1
    avg = {k: base[k] / tot for k in ECON}
    out = {}
    for city, k in n.items():
        if k < 80:
            continue
        sh = {key: round(acc[city][key] / k, 3) for key in ECON}
        # نوع غالب = بیشترین «چند برابر میانگین استان»، نه بیشترین سهم خام (کار و کشاورزی همه‌جا زیاد است)
        rel = {key: (sh[key] / avg[key]) if avg[key] else 0 for key in ECON if key != "کارجو"}
        top = sorted(rel.items(), key=lambda x: -x[1])
        out[city] = {"posts": k, "shares": sh, "lead": [key for key, r in top if r >= 1.25][:2], "rel": {k2: round(v, 2) for k2, v in rel.items()}}
    return dict(sorted(out.items(), key=lambda x: -x[1]["posts"]))


def reach(chans: list) -> dict:
    """مخاطب تخمینی هر شهر: بزرگ‌ترین کانال کامل + کانال‌های بعدی با کسر هم‌پوشانی.
    (هر کانال بعدی ۵۰٪، ۳۵٪، سپس ۲۵٪ تازه اضافه می‌کند — تخمین، نه شمارش)"""
    by = defaultdict(list)
    for c in chans:
        q = quality(c)
        v = (c.metrics or {}).get("median_views") or 0
        if v and not q["suspect"] and (q["last_post_days"] or 0) <= 30:
            by[c.city or "?"].append(v)
    out = {}
    for city, vs in by.items():
        vs.sort(reverse=True)
        w = [1, 0.5, 0.35] + [0.25] * max(0, len(vs) - 3)
        out[city] = {"channels": len(vs), "views_sum": sum(vs), "reach_est": round(sum(a * b for a, b in zip(vs, w)))}
    return dict(sorted(out.items(), key=lambda x: -x[1]["reach_est"]))


def coverage(chans: list) -> dict:
    import jdatetime
    months = Counter()
    for c in chans:
        for p in c.posts or []:
            try:
                months[jdatetime.date.fromgregorian(date=datetime.fromisoformat(p["ts"]).date()).month] += 1
            except Exception:  # noqa: BLE001
                pass
    return {m: months.get(m, 0) for m in range(1, 13)}


def confidence(ev: dict) -> str:
    """اعتبار شاهد یک لنگر."""
    if not ev or not ev.get("posts"):
        return "بی‌شاهد"
    ch, lifts, top = ev.get("channels", 0), ev.get("measured", 0), ev.get("top_channel_share", 1)
    if ch >= 8 and lifts >= 60 and top <= 0.35:
        return "خوب"
    if ch >= 4 and lifts >= 20 and top <= 0.5:
        return "متوسط"
    return "کم"


def platforms(chans: list) -> dict:
    """هر پلتفرم: چند کانال، چند کانال سالم و فعال، میانه‌ی «بازدید معمول»، جمع بازدید سالم، و پوشش شهرها."""
    from statistics import median
    out = {}
    by = defaultdict(list)
    for c in chans:
        by[getattr(c, "platform", None) or "telegram"].append(c)
    for pf, cs in by.items():
        ok = [c for c in cs if c.kind != "group" and (c.metrics or {}).get("median_views")
              and not quality(c)["suspect"] and ((c.metrics or {}).get("last_post_days") or 0) <= 30]
        vs = [(c.metrics or {})["median_views"] for c in ok]
        out[pf] = {"channels": len(cs), "groups": sum(1 for c in cs if c.kind == "group"), "healthy": len(ok),
                   "median_views": round(median(vs)) if vs else None, "views_sum": sum(vs),
                   "cities": len({c.city for c in ok if c.city})}
    return out
