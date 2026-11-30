"""
خروجی CSV پژوهش هر استان برای گوگل‌شیت (با فرمول IMPORTDATA، خودکار به‌روز می‌شود).

فقط داده‌ی عمومی کانال‌ها و جمع‌بندی‌ها؛ هیچ متن پیام گروه یا اطلاعات شخصی بیرون نمی‌رود.
دسترسی با یک کلید جدای فقط‌خواندنی (research.export_key) که فقط همین خروجی را باز می‌کند و قابل عوض کردن است.
"""
import csv
import io
import secrets

from app.db.session import get_session, get_setting, set_setting
from app.research import quality as Q
from app.research.profile import URLS, ResearchChannel, ResearchProfile, province_stats

TABLES = ("ideas", "channels", "anchors", "cities", "platforms", "outside", "summary")
PF = {"telegram": "تلگرام", "eitaa": "ایتا", "rubika": "روبیکا", "bale": "بله", "instagram": "اینستاگرام"}
SCOPE = {"city": "بومی شهر", "province": "بومی استان", "other_province": "استان دیگر", "iraq_kurdistan": "اقلیم کردستان عراق",
         "national": "سراسری", "foreign": "خارجی"}
STATUS = {"analyzed": "تحلیل‌شده", "low": "کم‌بازدید/مرده (نگه داشته شده)", "measured": "اندازه‌گیری‌شده", "new": "در صف",
          "error": "خطا/بدون پیش‌نمایش", "skip": "گروه (خوانده نشد)"}
BUY = ("کشاورز", "کارگاه_صنعتی", "ساختمان_پیمانکار", "تعمیرکار_فنی", "کارجو")


def export_key(rotate: bool = False) -> str:
    k = get_setting("research.export_key")
    if rotate or not k:
        k = secrets.token_urlsafe(18)
        set_setting("research.export_key", k)
    return k


def check_key(k: str) -> bool:
    cur = get_setting("research.export_key")
    return bool(cur) and secrets.compare_digest(str(k or ""), str(cur))


def _csv(rows: list[list]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    for r in rows:
        w.writerow(["" if v is None else v for v in r])
    return buf.getvalue().encode("utf-8")


def _seg(c) -> str:
    from app.research.enrich import _segment_of
    return _segment_of(c)


def table(province: str, name: str) -> bytes:
    if name not in TABLES:
        raise ValueError("table")
    if name == "ideas":
        from app.research.profile import ideas
        d = ideas(province)
        return _csv([d["cols"]] + d["ideas"])
    with get_session() as db:
        p = db.get(ResearchProfile, province)
        data = (p.data if p else None) or {}
        updated = ""
        if p and p.updated_at:
            import jdatetime
            from datetime import timedelta
            j = jdatetime.datetime.fromgregorian(datetime=p.updated_at + timedelta(hours=3, minutes=30))
            updated = "‏" + j.strftime("%Y/%m/%d %H:%M")      # با نشانه‌ی جهت تا شیت آن را عدد/تاریخ نخواند
        chans = db.query(ResearchChannel).filter(ResearchChannel.province == province).all() if name == "channels" else []
        db.expunge_all()
    if name == "channels":
        head = ["پلتفرم", "لینک", "عنوان", "نوع", "شهر", "دامنه", "جای مخاطب", "عضو", "بازدید معمول", "پست در روز", "آگهی در روز",
                "بازدید آگهی/پست عادی", "نرخ تعامل اینستاگرام", "کیفیت برای آگهی (۰-۱۰۰)", "هشدارها", "روز از آخرین پست", "گروه زبانی", "گویش",
                *[f"سهم پست {b}" for b in BUY], "زبان (برداشت مدل)", "خلاصه", "وضعیت"]
        rows = [head]
        for c in sorted(chans, key=lambda c: -((c.metrics or {}).get("median_views") or 0)):
            m, a = c.metrics or {}, c.analysis or {}
            g = a.get("geo") or {}
            q = Q.quality(c) if c.status == "analyzed" else {"score": None, "flags": [], "ad_view_ratio": None}
            pf = c.platform or "telegram"
            seg = _seg(c) if c.status == "analyzed" else ""
            rows.append([PF.get(pf, pf), URLS.get(pf, URLS["telegram"]) + c.username, (c.title or "")[:120],
                         "گروه" if c.kind == "group" else "کانال", c.city or "", SCOPE.get(g.get("scope"), ""), g.get("place", ""),
                         c.members, m.get("median_views") or m.get("median_plays"), m.get("posts_per_day"), m.get("ads_per_day"), q.get("ad_view_ratio"), m.get("engagement_rate"),
                         q.get("score"), " · ".join(q.get("flags") or []), m.get("last_post_days"), seg,
                         (Q.dialect(c) or "") if seg == "کردی‌زبان" else "",
                         *[((m.get("buyer") or {}).get(b)) for b in BUY], (a.get("language") or "")[:120],
                         (a.get("summary") or "")[:300], STATUS.get(c.status, c.status)])
        return _csv(rows)
    if name == "anchors":
        rows = [["گروه زبانی", "لنگر", "چرا", "فصل", "ایده‌ی آگهی", "نمونه‌ی جمله‌ی آگهی", "واژه‌ها", "پست شاهد", "کانال شاهد",
                 "شانس پربازدید شدن (×۱ = معمولی)", "اعتبار", "ماه‌های پررنگ"]]
        mn = ["فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور", "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"]
        for seg, s in (data.get("segments") or {}).items():
            for a in s.get("anchors") or []:
                e = a.get("evidence") or {}
                top = sorted((e.get("months") or {}).items(), key=lambda x: -x[1])[:3]
                rows.append([seg, a.get("anchor"), a.get("why"), a.get("season"), a.get("hook_idea"), a.get("example_hook"),
                             "، ".join(a.get("keywords") or []), e.get("posts"), e.get("channels"), e.get("view_lift"),
                             e.get("confidence"), "، ".join(mn[int(m) - 1] for m, _ in top)])
        return _csv(rows)
    if name == "cities":
        st = province_stats(province)
        pop = {c[0]: c[1] for c in st.get("cities_10k") or []}
        econ, reach = data.get("city_economy") or {}, data.get("reach") or {}
        names = sorted(set(pop) | set(econ) | set(reach), key=lambda c: -(pop.get(c) or 0))
        en = {"کشاورز": "کشاورزی", "کارگاه_صنعتی": "صنعت", "ساختمان_پیمانکار": "ساختمان", "تعمیرکار_فنی": "تعمیر/فنی", "مرز_و_بار": "مرز و بار"}
        rows = [["شهر", "جمعیت ۱۳۹۵", "اقتصاد غالب (از پست‌ها)", *[f"{v} (×میانگین استان)" for v in en.values()],
                 "کانال سالم", "جمع بازدید", "مخاطب تخمینی"]]
        for c in names:
            e, r = econ.get(c) or {}, reach.get(c) or {}
            rows.append([c, pop.get(c), "، ".join(en.get(x, x) for x in e.get("lead") or []),
                         *[(e.get("rel") or {}).get(k) for k in en], r.get("channels"), r.get("views_sum"), r.get("reach_est")])
        return _csv(rows)
    if name == "platforms":
        rows = [["پلتفرم", "کانال بومی", "گروه", "کانال سالم", "بازدید معمول (میانه)", "جمع بازدید سالم", "شهر پوشش‌داده"]]
        for k, v in (data.get("platforms") or {}).items():
            rows.append([PF.get(k, k), v.get("channels"), v.get("groups"), v.get("healthy"), v.get("median_views"), v.get("views_sum"), v.get("cities")])
        rows += [[], ["ساعت (تهران)", "شانس پربازدید شدن"]] + [[h, v] for h, v in (data.get("hour_lift") or {}).items()]
        return _csv(rows)
    if name == "outside":
        rows = [["سبد", "پلتفرم", "لینک", "عنوان", "جای مخاطب", "عضو", "بازدید معمول", "خلاصه"]]
        for k, v in (data.get("outside") or {}).items():
            for c in v:
                pf = c.get("platform") or "telegram"
                rows.append([k, PF.get(pf, pf), URLS.get(pf, URLS["telegram"]) + c["u"], c.get("title"), c.get("place"),
                             c.get("members"), c.get("median_views"), c.get("summary")])
        return _csv(rows)
    # summary
    rows = [["استان", province], ["به‌روزرسانی پروفایل", updated], ["کانال بومی", data.get("local_channels")], []]
    for seg, s in (data.get("segments") or {}).items():
        rows += [[f"گروه {seg}", f"{s.get('channels')} کانال"], ["خلاصه", s.get("overview")], ["زبان", s.get("language_advice")],
                 ["لحن", s.get("tone_advice")], ["علاقه‌ها", "، ".join(s.get("interests") or [])],
                 ["دغدغه‌ها", "، ".join(s.get("concerns") or [])]]
        rows += [["فرضیه", h] for h in s.get("hypotheses") or []] + [["پرهیز", h] for h in s.get("avoid") or []] + [[]]
    rows += [["سفارش‌های ما از این استان", ""]] + [[d.get("plan"), d.get("orders")] for d in data.get("demand") or []]
    return _csv(rows)
