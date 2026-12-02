"""Short tokens for the "Audioni yuklab olish" / search result buttons: Telegram callback data is limited to 64 bytes, so the
link itself is kept here in memory (never in the DB). Old tokens fall out after TTL / when full."""

import secrets
import time
from collections import OrderedDict
from typing import Optional, Tuple

TTL_SEC = 24 * 3600
MAX_ITEMS = 5000

_links: "OrderedDict[str, Tuple[str, float]]" = OrderedDict()


def remember(url_key: str) -> str:
    """Store the link and return a short token for callback data (`aud:<token>`)."""
    now = time.monotonic()
    while _links and (len(_links) >= MAX_ITEMS or next(iter(_links.values()))[1] < now - TTL_SEC):
        _links.popitem(last=False)
    token = secrets.token_urlsafe(9)
    _links[token] = (url_key, now)
    return token


def recall(token: str) -> Optional[str]:
    item = _links.get(token)
    if not item or item[1] < time.monotonic() - TTL_SEC:
        return None
    return item[0]
