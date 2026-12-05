from __future__ import annotations

import logging
import logging.handlers

from jarvis.core.config import LOG_DIR


def setup_logging(level: int = logging.INFO) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(level)
    if any(getattr(h, "_jarvis", False) for h in root.handlers):
        return
    fh = logging.handlers.RotatingFileHandler(
        LOG_DIR / "jarvis.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    from jarvis.security.credentials import RedactFilter

    fh.addFilter(RedactFilter())     # API keys never reach the log
    fh._jarvis = True  # type: ignore[attr-defined]
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    sh.addFilter(RedactFilter())
    sh._jarvis = True  # type: ignore[attr-defined]
    root.addHandler(fh)
    if sh.stream is not None:  # a windowed (packaged) app has no console stream
        root.addHandler(sh)
    for noisy in ("httpx", "httpcore", "anthropic", "urllib3", "comtypes", "PIL"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
