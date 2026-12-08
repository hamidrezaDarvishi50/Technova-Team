# chat/presence.py
# وضعیت آنلاین (در Redis/cache، بدون مایگریشن).
#  - برای هر هویت یک «شمارنده‌ی اتصال» با TTL کوتاه: چند تب = شمارنده‌ی بیشتر.
#  - کلاینت با ping هر ≤۳۰ ثانیه TTL را تمدید می‌کند؛ اگر اتصال بدون disconnect قطع شود، حداکثر
#    PRESENCE_TTL ثانیه بعد خودبه‌خود آفلاین می‌شود.
#  - last_seen هم در cache نگه داشته می‌شود (با Redis ریستارت شود پاک می‌شود؛ مهم نیست).

from django.core.cache import cache
from django.utils import timezone

PRESENCE_TTL = 75  # ثانیه
LAST_SEEN_TTL = 60 * 60 * 24 * 30


def _key(kind, pk) -> str:
    return f"chat:presence:{kind}:{int(pk)}"


def _seen_key(kind, pk) -> str:
    return f"chat:lastseen:{kind}:{int(pk)}"


def connect(kind, pk) -> bool:
    """True اگر با این اتصال از آفلاین به آنلاین رفت."""
    key = _key(kind, pk)
    cache.add(key, 0, PRESENCE_TTL)
    try:
        count = cache.incr(key)
    except ValueError:  # بین add و incr منقضی شد
        cache.set(key, 1, PRESENCE_TTL)
        return True
    cache.touch(key, PRESENCE_TTL)
    return count == 1


def refresh(kind, pk) -> bool:
    """تمدید با ping. True اگر کلید منقضی شده بود و دوباره آنلاین شد."""
    if cache.touch(_key(kind, pk), PRESENCE_TTL):
        return False
    cache.set(_key(kind, pk), 1, PRESENCE_TTL)
    return True


def disconnect(kind, pk):
    """last_seen (رشته‌ی ISO) اگر با این قطع شدن کاملاً آفلاین شد، وگرنه None."""
    key = _key(kind, pk)
    try:
        count = cache.decr(key)
    except ValueError:  # قبلاً منقضی شده
        count = 0
    if count > 0:
        return None
    cache.delete(key)
    return mark_seen(kind, pk)


def mark_seen(kind, pk) -> str:
    now = timezone.now().isoformat()
    cache.set(_seen_key(kind, pk), now, LAST_SEEN_TTL)
    return now


def snapshot(kind, pk) -> dict:
    online = bool(cache.get(_key(kind, pk)))
    return {"online": online, "last_seen": None if online else cache.get(_seen_key(kind, pk))}
