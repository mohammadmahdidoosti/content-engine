import logging

from app.config import get_settings


def setup_logging() -> None:
    logging.basicConfig(
        level=get_settings().log_level.upper(),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )
    for noisy in ("httpx", "httpcore", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


class _Ring(logging.Handler):
    """آخرین ۴۰۰ پیام لاگ در حافظه، برای دیدن خطاهای کارهای پس‌زمینه از پنل."""
    def __init__(self):
        super().__init__(level=logging.INFO)
        self.buf: list[str] = []

    def emit(self, record):
        try:
            msg = self.format(record)
            if record.exc_info:
                import traceback
                msg += "\n" + "".join(traceback.format_exception(*record.exc_info))[-1500:]
            self.buf = (self.buf + [msg])[-400:]
        except Exception:  # noqa: BLE001
            pass


RING = _Ring()
RING.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S"))
logging.getLogger().addHandler(RING)
