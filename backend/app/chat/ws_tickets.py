# chat/ws_tickets.py
# مرورگر نمی‌تواند هدر Authorization را برای WebSocket بفرستد و توکن اصلی هم نباید در URL بیاید.
# پس کلاینت با توکن عادی یک «تیکت» یک‌بارمصرف و کوتاه‌عمر می‌گیرد و فقط همان را در URL می‌گذارد.

import secrets

from accounts.models import Customer, User
from django.core.cache import cache

from .permissions import CHAT_SECTION

TICKET_TTL = 30  # ثانیه
_PREFIX = "chat:wsticket:"


def actor_kind(actor) -> str:
    return "customer" if isinstance(actor, Customer) else "user"


def issue_ticket(actor) -> str:
    token = secrets.token_urlsafe(32)
    cache.set(_PREFIX + token, {"kind": actor_kind(actor), "id": actor.pk}, TICKET_TTL)
    return token


def consume_ticket(token):
    """{'kind','id'} یا None. تیکت دقیقاً یک بار قابل استفاده است."""
    if not token or len(token) > 100:
        return None
    key = _PREFIX + token
    data = cache.get(key)
    if not data:
        return None
    if not cache.delete(key):  # اگر همزمان کس دیگری برداشته باشد
        return None
    return data


def load_actor(kind, pk):
    """کاربر فعالِ دارای دسترسی چت، یا None. (برای هر رویداد تازه خوانده می‌شود تا لغو دسترسی فوراً اثر کند.)"""
    if kind == "user":
        user = User.objects.select_related("role", "access").filter(pk=pk, is_active=True).first()
        if user is not None and user.has_permission(CHAT_SECTION, "view"):
            return user
        return None
    if kind == "customer":
        return Customer.objects.filter(pk=pk, is_active=True).first()
    return None
