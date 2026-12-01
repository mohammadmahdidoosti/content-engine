"""
جمع‌آوری فروشگاه‌های دیوار روی سرور (بدون مرورگر).
فقط داده‌ی عمومی دیوار: فهرست آگهی‌ها، صفحه‌ی آگهی و شناسه‌ی صفحه‌ی فروشگاه (divar.ir/pro/...).
شماره‌ی تماس از دکمه‌ی «اطلاعات تماس» گرفته نمی‌شود؛ فقط اگر خود فروشگاه در متن آگهی نوشته باشد.
هر فروشنده (شناسه‌ی ثابت صاحب آگهی) یک ردیف؛ پس از هر شهر در لیدها ذخیره می‌شود تا با قطع شدن چیزی از دست نرود.
"""
import json
import logging
import re
import time

import httpx

from app.research import leads

log = logging.getLogger(__name__)
API = "https://api.divar.ir"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Content-Type": "application/json", "Origin": "https://divar.ir", "Referer": "https://divar.ir/"}
CATS = {"tools-materials-equipment": "ابزارآلات", "toolbox": "ابزار", "building-equipment": "مصالح و تجهیزات ساختمانی",
        "industrial-machinery": "ماشین‌آلات صنعتی", "work-equipment": "تجهیزات کسب‌وکار/کارگاه", "wholesale": "عمده‌فروشی",
        "ventilation-cooling-heating": "گرمایش و سرمایش", "bathrooms": "شیرآلات و سرویس بهداشتی"}
PM = {"آذربایجان غربی": ["ارومیه", "بوکان", "خوی", "میاندوآب", "مهاباد"], "اردبیل": ["اردبیل", "پارس‌آباد"],
      "سیستان و بلوچستان": ["زاهدان", "زابل"], "خراسان شمالی": ["بجنورد"], "چهارمحال و بختیاری": ["شهرکرد"],
      "کردستان": ["سنندج", "سقز"], "تهران": ["تهران"], "البرز": ["کرج"], "اصفهان": ["اصفهان", "کاشان"],
      "فارس": ["شیراز", "مرودشت"], "خراسان رضوی": ["مشهد", "نیشابور"], "آذربایجان شرقی": ["تبریز", "مراغه"],
      "خوزستان": ["اهواز", "دزفول"], "کرمانشاه": ["کرمانشاه"], "گیلان": ["رشت", "لاهیجان"], "مازندران": ["ساری", "آمل", "بابل"],
      "قزوین": ["قزوین"], "قم": ["قم"], "مرکزی": ["اراک", "ساوه"], "همدان": ["همدان", "ملایر"], "لرستان": ["خرم‌آباد", "بروجرد"],
      "ایلام": ["ایلام"], "بوشهر": ["بوشهر", "برازجان"], "هرمزگان": ["بندرعباس"], "کرمان": ["کرمان", "رفسنجان", "سیرجان"],
      "یزد": ["یزد"], "سمنان": ["سمنان", "شاهرود"], "گلستان": ["گرگان", "گنبد کاووس"], "خراسان جنوبی": ["بیرجند"],
      "کهگیلویه و بویراحمد": ["یاسوج", "دهدشت"], "زنجان": ["زنجان", "ابهر"]}
STATE = {"running": False, "log": [], "province": "", "city": "", "shops": 0, "requests": 0, "throttled": 0}
_FA = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_PH = re.compile(r"0?9\d{9}|0\d{10}")
_BULK = re.compile(r"پخش|عمده|نمایندگی|تولید|واردکننده|وارد کننده|کارخانه")


class _C:
    def __init__(self, gap: float = 1.2):
        self.c = httpx.Client(timeout=30, headers=UA, follow_redirects=True)
        self.gap = gap

    def req(self, method: str, url: str, body=None):
        for _ in range(6):
            STATE["requests"] += 1
            r = self.c.request(method, url, content=json.dumps(body) if body is not None else None)
            if r.status_code == 429 or r.status_code >= 500:
                STATE["throttled"] += 1
                self.gap = min(4.0, self.gap + 0.3)
                time.sleep(15)
                continue
            time.sleep(self.gap)
            if r.status_code == 404:
                return None
            if r.status_code >= 400:
                raise RuntimeError(f"{r.status_code} {r.text[:120]}")
            return r.json()
        raise RuntimeError("throttled")


def _norm(s: str) -> str:
    return re.sub(r"[‌ ]", "", s).replace("ي", "ی").replace("ك", "ک")


def probe() -> dict:
    c = _C(0.3)
    out = {}
    try:
        cities = c.req("GET", f"{API}/v8/places/cities")["cities"]
        out["cities"] = len(cities)
        cid = next(str(x["id"]) for x in cities if _norm(x["name"]) == _norm("شیراز"))
        r = c.req("POST", f"{API}/v8/postlist/w/search", _body("toolbox", cid))
        ws = [w.get("data") or {} for w in r.get("list_widgets") or []]
        shop = [d for d in ws if "فروشگاه" in (d.get("red_text") or "")]
        out["listings"], out["shops"] = len(ws), len(shop)
        if shop:
            tok = shop[0]["token"]
            d = c.req("GET", f"{API}/v8/posts-v2/web/{tok}")
            out["detail"] = bool(d)
            b = c.req("POST", f"{API}/v8/premium-user/post-page/business-data/{tok}/lazy", {})
            out["brand"] = bool(re.search(r'"brand_token":"([^"]+)"', json.dumps(b or {})))
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)[:300]
    return out


def _body(slug: str, cid: str, pag=None) -> dict:
    b = {"search_data": {"form_data": {"data": {"category": {"str": {"value": slug}}}},
                         "server_payload": {"@type": "type.googleapis.com/widgets.SearchData.ServerPayload",
                                            "additional_form_data": {"data": {"sort": {"str": {"value": "sort_date"}}}}}},
         "city_ids": [cid]}
    if pag:
        b["pagination_data"] = pag
    return b


def _known(province: str) -> tuple[set, set]:
    toks, brands = set(), set()
    for r in leads.get(province):
        if r.get("source") != "divar":
            continue
        for u in [r.get("ref") or ""] + (r.get("links") or "").split():
            m = re.search(r"/v/([^/?#]+)$", u)
            if m:
                toks.add(m.group(1))
            if "/pro/" in u:
                brands.add(u)
    return toks, brands


def run(provinces: list[str] | None = None, pages: int = 3, workers: int = 4) -> dict:
    """چند استان هم‌زمان (هر کدام اتصال و فاصله‌ی جدا؛ با ۴۲۹ خودش کند می‌شود)."""
    if STATE["running"]:
        return {"error": "در حال اجراست"}
    STATE.update(running=True, log=[], shops=0, requests=0, throttled=0, active={})
    try:
        cities = {_norm(x["name"]): str(x["id"]) for x in _C(0.3).req("GET", f"{API}/v8/places/cities")["cities"]}
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=max(1, min(6, workers))) as ex:
            list(ex.map(lambda p: _province(p, cities, pages), provinces or list(PM)))
    except Exception as e:  # noqa: BLE001
        log.exception("divar run")
        STATE["log"].append(f"خطا: {str(e)[:200]}")
    finally:
        STATE["running"] = False
    return {"shops": STATE["shops"]}


def _province(p: str, cities: dict, pages: int) -> None:
    c = _C()
    try:
        if True:
            known, brands = _known(p)
            for city in PM.get(p, []):
                cid = cities.get(_norm(city))
                if not cid:
                    continue
                STATE.update(province=p, city=city)
                STATE.setdefault("active", {})[p] = city
                toks: dict[str, dict] = {}
                for slug, lab in CATS.items():
                    pag = None
                    for _ in range(pages):
                        try:
                            r = c.req("POST", f"{API}/v8/postlist/w/search", _body(slug, cid, pag))
                        except Exception as e:  # noqa: BLE001
                            log.info("divar list %s %s: %s", city, slug, e)
                            break
                        for w in r.get("list_widgets") or []:
                            d = w.get("data") or {}
                            if "فروشگاه" in (d.get("red_text") or "") and d.get("token") not in known:
                                t = toks.setdefault(d["token"], {"t": d.get("title") or "", "b": bool(re.search("نردبان|پله", d["red_text"])),
                                                                 "p": d.get("middle_description_text") or "", "cats": set()})
                                t["cats"].add(lab)
                        pag = (r.get("pagination") or {}).get("data")
                        if not pag:
                            break
                shops: dict[str, dict] = {}
                for tok, s in toks.items():
                    known.add(tok)
                    try:
                        d = c.req("GET", f"{API}/v8/posts-v2/web/{tok}")
                    except Exception:  # noqa: BLE001
                        continue
                    if not d:
                        continue
                    J = json.dumps(d, ensure_ascii=False)
                    owner = (re.search(r'"hashed_post_owner_user_id": ?"([0-9a-f]{16})', J) or [None, "t" + tok])[1]
                    descs = sorted(re.findall(r'"DescriptionRowData", ?"text": ?"((?:[^"\\]|\\.)*)"', J), key=len, reverse=True)
                    desc = re.sub(r"\s+", " ", json.loads(f'"{descs[0]}"')) if descs else ""
                    dist = (re.search(r'"district_persian": ?"([^"]*)"', J) or [None, ""])[1]
                    sh = shops.setdefault(owner, {"dist": dist, "toks": [], "titles": [], "cats": set(), "b": False,
                                                  "ph": set(), "desc": "", "brand": "", "bt": "", "ba": ""})
                    sh["toks"].append(tok)
                    sh["titles"].append(s["t"])
                    sh["cats"] |= s["cats"]
                    sh["b"] = sh["b"] or s["b"]
                    sh["ph"] |= set(_PH.findall(re.sub(r"[\s\-]", "", (desc + " " + s["t"]).translate(_FA))))
                    if len(desc) > len(sh["desc"]):
                        sh["desc"] = desc
                    if not sh["brand"] and "BUSINESS_SECTION" in J:
                        try:
                            b = json.dumps(c.req("POST", f"{API}/v8/premium-user/post-page/business-data/{tok}/lazy", {}) or {}, ensure_ascii=False)
                            bt = re.search(r'"brand_token": ?"([^"]+)"', b)
                            if bt:
                                sh["brand"] = "https://divar.ir/pro/" + bt.group(1)
                                sh["bt"] = (re.search(r'"title": ?"([^"]{2,80})"', b) or [None, ""])[1]
                                sh["ba"] = (re.search(r'"subtitle": ?"([^"]*آگهی[^"]*)"', b) or [None, ""])[1]
                        except Exception:  # noqa: BLE001
                            pass
                rows = []
                for sh in shops.values():
                    if sh["brand"] and sh["brand"] in brands:
                        continue
                    if sh["brand"]:
                        brands.add(sh["brand"])
                    txt = " ".join(sh["titles"]) + " " + sh["desc"]
                    n = len(sh["toks"])
                    bulk = bool(_BULK.search(txt))
                    sc = (3 if sh["b"] else 0) + 3 + (3 if n >= 3 else 2 if n >= 2 else 0) + (2 if bulk else 0) + (2 if sh["brand"] else 0)
                    tier = "A" if sc >= 8 else "B" if sc >= 5 else "C"
                    rows.append({"kind": "تأمین‌کننده", "source": "divar", "city": city + (" / " + sh["dist"] if sh["dist"] else ""),
                                 "name": (sh["bt"] + " — " if sh["bt"] else "") + sh["titles"][0][:70],
                                 "ref": sh["brand"] or f"https://divar.ir/v/{sh['toks'][0]}", "size": n, "cat": "، ".join(sorted(sh["cats"])),
                                 "score": sc, "signals": "، ".join(x for x in [f"اولویت {tier}", ("صفحه‌ی فروشگاه دیوار" + (f" ({sh['ba']})" if sh["ba"] else "")) if sh["brand"] else "",
                                                                             "نردبان/پله" if sh["b"] else "", f"{n} آگهی" if n > 1 else "", "پخش/عمده/تولید" if bulk else ""] if x),
                                 "phone": " ".join(sorted(sh["ph"])[:3]), "links": " ".join(f"https://divar.ir/v/{t}" for t in sh["toks"][:6]),
                                 "note": (" | ".join(sh["titles"][:3]) + " · " + _PH.sub("", sh["desc"]))[:300]})
                if rows:
                    leads.add(p, rows)
                STATE["shops"] += len(rows)
                STATE["log"].append(f"{p}/{city}: {len(toks)} آگهی تازه → {len(rows)} فروشگاه")
    except Exception as e:  # noqa: BLE001
        log.exception("divar %s", p)
        STATE["log"].append(f"خطا {p}: {str(e)[:200]}")
    finally:
        STATE.get("active", {}).pop(p, None)
