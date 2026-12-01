"""
لیدها: (۱) تأمین‌کننده‌ها (فروشگاه/پخش/نمایندگی از تلگرام، دیوار، ترب، ...) و (۲) گروه‌های تخصصی با هشدار تقاضا.
فقط داده‌ی کسب‌وکار؛ شماره و آیدی افراد عادی ذخیره نمی‌شود. در تنظیم research.leads نگه داشته می‌شود.
"""
import json
import re
import threading

from app.db.session import get_setting, set_setting

COLS = ["نوع", "منبع", "شهر", "نام/عنوان", "شناسه/لینک", "عضو/اندازه", "دسته", "امتیاز", "نشانه‌ها", "یادداشت", "تلفن کسب‌وکار", "لینک‌های دیگر"]
KEYS = ["kind", "source", "city", "name", "ref", "size", "cat", "score", "signals", "note", "phone", "links"]
_LOCK = threading.Lock()
_PHONE = re.compile(r"(\+98|0)?9[0-9۰-۹]{9}|[۰0][۹9][۰-۹0-9]{9}")


def _load() -> dict:
    raw = get_setting("research.leads")
    return (json.loads(raw) if isinstance(raw, str) else raw) or {}


def add(province: str, rows: list[dict], replace_source: str = "") -> dict:
    with _LOCK:
        return _add(province, rows, replace_source)


def _add(province: str, rows: list[dict], replace_source: str = "") -> dict:
    """replace_source: همه‌ی لیدهای قبلی این منبع در این استان پاک و با rows جایگزین می‌شوند (مثلاً یکی کردن آگهی‌های دیوار به فروشگاه)."""
    d = _load()
    old = [r for r in d.get(province, []) if not (replace_source and r.get("source") == replace_source)]
    cur = {(r.get("source"), r.get("ref")): r for r in old}
    n = 0
    for r in rows[:1000]:
        r = {k: (str(r.get(k, ""))[:600 if k == "links" else 300] if k not in ("size", "score") else r.get(k)) for k in KEYS}
        r["note"] = _PHONE.sub("[شماره]", r["note"] or "")
        # تلفن فقط برای فروشگاه/کسب‌وکار و فقط وقتی خودش در آگهی یا صفحه‌ی عمومی‌اش نوشته
        r["phone"] = r["phone"] if r["kind"] == "تأمین‌کننده" else ""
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
