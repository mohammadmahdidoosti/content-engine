"""
لیدها: (۱) تأمین‌کننده‌ها (فروشگاه/پخش/نمایندگی از تلگرام، دیوار، ترب، ...) و (۲) گروه‌های تخصصی با هشدار تقاضا.
فقط داده‌ی کسب‌وکار؛ شماره و آیدی افراد عادی ذخیره نمی‌شود. در تنظیم research.leads نگه داشته می‌شود.
"""
import json
import re

from app.db.session import get_setting, set_setting

COLS = ["نوع", "منبع", "شهر", "نام/عنوان", "شناسه/لینک", "عضو/اندازه", "دسته", "امتیاز", "نشانه‌ها", "یادداشت"]
KEYS = ["kind", "source", "city", "name", "ref", "size", "cat", "score", "signals", "note"]
_PHONE = re.compile(r"(\+98|0)?9[0-9۰-۹]{9}|[۰0][۹9][۰-۹0-9]{9}")


def _load() -> dict:
    raw = get_setting("research.leads")
    return (json.loads(raw) if isinstance(raw, str) else raw) or {}


def add(province: str, rows: list[dict]) -> dict:
    d = _load()
    cur = {(r.get("source"), r.get("ref")): r for r in d.get(province, [])}
    n = 0
    for r in rows[:1000]:
        r = {k: (str(r.get(k, ""))[:300] if k not in ("size", "score") else r.get(k)) for k in KEYS}
        r["note"] = _PHONE.sub("[شماره]", r["note"] or "")
        key = (r["source"], r["ref"])
        if key not in cur:
            n += 1
        cur[key] = r
    d[province] = sorted(cur.values(), key=lambda r: -(r.get("score") or 0))
    set_setting("research.leads", json.dumps(d, ensure_ascii=False))
    return {"added": n, "total": len(d[province])}


def get(province: str) -> list[dict]:
    return _load().get(province, [])


def rows(province: str) -> list[list]:
    return [COLS] + [[r.get(k, "") for k in KEYS] for r in get(province)]
