"""نقشه‌ی گروه‌های یک شهر — فقط در سطح گروه/کانال عمومی.

از متن پست‌های ذخیره‌شده‌ی کانال‌های همان شهر، لینک‌های t.me و آیدی‌های @ را بیرون می‌کشد،
می‌شمارد چند کانال محلی به هر کدام اشاره کرده‌اند و جدا می‌کند کدام‌ها هنوز در پایگاه نیستند.
هیچ داده‌ای درباره‌ی افراد جمع نمی‌شود: فقط آیدی‌هایی که در پست‌های عمومی کانال‌ها تبلیغ شده‌اند.
"""
from __future__ import annotations

import re
from collections import defaultdict

from app.db.session import get_session
from app.research.profile import ResearchChannel

_LINK = re.compile(r"(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z][A-Za-z0-9_]{4,31})\b|(?<![\w@.])@([A-Za-z][A-Za-z0-9_]{4,31})\b")
_JOIN = re.compile(r"(?:t\.me|telegram\.me)/(?:joinchat/|\+)([A-Za-z0-9_\-]{10,})")
_SKIP = {"joinchat", "share", "addstickers", "proxy", "socks", "iv", "c", "s", "addlist", "boost"}


def _norm(s: str) -> str:
    return (s or "").replace("ي", "ی").replace("ك", "ک").replace("‌", "").replace(" ", "")


def build(province: str, city: str, limit: int = 300) -> dict:
    cn = _norm(city)
    mentions: dict[str, set] = defaultdict(set)
    invites: dict[str, set] = defaultdict(set)
    with get_session() as db:
        allc = db.query(ResearchChannel).filter(ResearchChannel.province == province).all()
        known = {(c.username or "").lower() for c in db.query(ResearchChannel.username).all()}
        src = [c for c in allc if (c.platform or "telegram") == "telegram"
               and (cn in _norm(c.city or "") or cn in _norm(c.title or ""))]
        for c in src:
            me = (c.username or "").lower()
            for p in c.posts or []:
                t = p.get("t") or ""
                for a, b in _LINK.findall(t):
                    u = (a or b).lower()
                    if u and u != me and u not in _SKIP and not u.endswith("bot"):
                        mentions[u].add(c.username)
                for j in _JOIN.findall(t):
                    invites[j].add(c.username)
    # پست‌ها کوتاه‌شده ذخیره شده‌اند؛ آیدیِ بریده‌شده (پیشوندِ یک آیدی کامل‌تر) حذف می‌شود
    full = set(mentions) | known
    rows = [{"u": u, "by": sorted(v)[:8], "n": len(v), "known": u in known} for u, v in mentions.items()
            if u in known or not any(x != u and x.startswith(u) for x in full)]
    rows.sort(key=lambda r: (-r["n"], r["u"]))
    return {"province": province, "city": city, "sources": len(src),
            "mentions": len(rows), "new": sum(1 for r in rows if not r["known"]),
            "invites": len(invites), "rows": rows[:limit]}
