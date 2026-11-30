"""
پایش روزانه‌ی قیمت providerهای OpenRouter برای مدل‌هایی که استفاده می‌کنیم (روش «ارزان‌ترین تست‌شده»).
فقط گزارش می‌دهد؛ چیزی خودکار عوض نمی‌شود جز درون فهرست تأییدشده (که خود OpenRouter با sort=price انجام می‌دهد).
قیمت مقایسه = ورودی + ۰.۶۵ × خروجی (دلار برای هر میلیون توکن).
"""
import json
import urllib.request
from datetime import datetime, timezone

from app.db.session import get_setting, set_setting


def _endpoints(model: str) -> list[dict]:
    with urllib.request.urlopen(f"https://openrouter.ai/api/v1/models/{model}/endpoints", timeout=30) as r:
        d = json.loads(r.read().decode("utf-8"))
    out = []
    for e in (d.get("data") or {}).get("endpoints") or []:
        p = e.get("pricing") or {}
        try:
            price = float(p.get("prompt", 0)) * 1e6 + 0.65 * float(p.get("completion", 0)) * 1e6
        except (TypeError, ValueError):
            continue
        tag = e.get("tag") or e.get("provider_name")
        out.append({"tag": tag, "price": round(price, 4), "json": "response_format" in (e.get("supported_parameters") or [])})
    return out


def run() -> dict:
    raw = get_setting("openrouter.approved")
    approved = (json.loads(raw) if isinstance(raw, str) else raw) or {}
    last = get_setting("llm.price_last")
    last = (json.loads(last) if isinstance(last, str) else last) or {}
    report, now = [], datetime.now(timezone.utc).isoformat()
    for model, tags in approved.items():
        try:
            eps = [e for e in _endpoints(model) if e["json"]]
        except Exception as ex:  # noqa: BLE001
            report.append({"model": model, "error": str(ex)[:200]})
            continue
        appr = [e for e in eps if e["tag"] in tags]
        best = min((e["price"] for e in appr), default=None)
        cheaper = [e for e in eps if e["tag"] not in tags and best is not None and e["price"] < best]
        changed = [{"tag": e["tag"], "from": last.get(model, {}).get(e["tag"]), "to": e["price"]} for e in appr
                   if last.get(model, {}).get(e["tag"]) not in (None, e["price"])]
        last[model] = {e["tag"]: e["price"] for e in eps}
        report.append({"model": model, "approved_best": best,
                       "CHEAPER_untested": sorted(cheaper, key=lambda e: e["price"])[:5], "CHANGED": changed})
    set_setting("llm.price_last", json.dumps(last))
    log = get_setting("llm.price_log")
    log = (json.loads(log) if isinstance(log, str) else log) or []
    log = (log + [{"at": now, "report": report}])[-60:]
    set_setting("llm.price_log", json.dumps(log, ensure_ascii=False))
    return {"at": now, "report": report}
