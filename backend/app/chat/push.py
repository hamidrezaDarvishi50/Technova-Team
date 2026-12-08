# chat/push.py
# اعلان Web Push برای کاربر «آفلاین» (بدون اتصال WebSocket).
#
# امنیت:
#  - SSRF: سرور به آدرسی که مرورگر داده POST می‌زند؛ پس endpoint فقط به سرویس‌های Push شناخته‌شده (allowlist) و
#    فقط https مجاز است، وگرنه کاربر می‌توانست سرور را به شبکه‌ی داخلی وصل کند.
#  - محتوای اعلان رمزنگاری‌شده می‌رود؛ متن پیام به ۸۰ کاراکتر محدود است (CHAT_PUSH_SHOW_TEXT=False آن را پنهان می‌کند).
#  - مشتری هرگز نام کارمند را نمی‌بیند (فقط «پشتیبانی»).

import json
import logging
import re
from urllib.parse import urlsplit

from accounts.models import Customer, User
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from . import presence
from .models import Conversation, Message, PushSubscription
from .permissions import CHAT_SECTION

logger = logging.getLogger(__name__)

DEFAULT_ALLOWED_HOSTS = (
    "fcm.googleapis.com",
    "updates.push.services.mozilla.com",
    "push.services.mozilla.com",
    "notify.windows.com",
    "push.apple.com",
)
MAX_SUBSCRIPTIONS_PER_ACTOR = 10
DEBOUNCE_SECONDS = 20  # برای هر (گیرنده، گفتگو) حداکثر یک push در هر ۲۰ ثانیه
MAX_BODY = 80
MAX_FAILURES = 10
_B64URL = re.compile(r"^[A-Za-z0-9_\-=+/]+$")

SUPPORT_NAME = "پشتیبانی"


def is_enabled() -> bool:
    return bool(getattr(settings, "CHAT_VAPID_PRIVATE_KEY", "") and getattr(settings, "CHAT_VAPID_PUBLIC_KEY", ""))


def allowed_hosts():
    return tuple(getattr(settings, "CHAT_PUSH_ALLOWED_HOSTS", None) or DEFAULT_ALLOWED_HOSTS)


# --------------------------------------------------------------------------
# اشتراک‌ها
# --------------------------------------------------------------------------
def validate_endpoint(endpoint: str) -> str:
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        raise ValidationError({"endpoint": "آدرس نامعتبر است."})
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host or parts.username or parts.password or parts.port not in (None, 443):
        raise ValidationError({"endpoint": "آدرس endpoint باید https معتبر باشد."})
    if not any(host == h or host.endswith("." + h) for h in allowed_hosts()):
        raise ValidationError({"endpoint": "این سرویس Push مجاز نیست."})
    return endpoint


def validate_key(name: str, value: str, max_len: int) -> str:
    if not isinstance(value, str) or not value or len(value) > max_len or not _B64URL.match(value):
        raise ValidationError({"keys": f"«{name}» نامعتبر است."})
    return value


def subscribe(actor, endpoint, p256dh, auth, user_agent="") -> PushSubscription:
    owner = {"user": actor, "customer": None} if isinstance(actor, User) else {"user": None, "customer": actor}
    sub, _ = PushSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults={**owner, "p256dh": p256dh, "auth": auth, "user_agent": (user_agent or "")[:300], "failure_count": 0},
    )
    # سقف تعداد دستگاه؛ قدیمی‌ترها حذف می‌شوند
    mine = PushSubscription.objects.filter(**{("user" if isinstance(actor, User) else "customer"): actor})
    extra = mine.order_by("-created_at", "-id").values_list("pk", flat=True)[MAX_SUBSCRIPTIONS_PER_ACTOR:]
    PushSubscription.objects.filter(pk__in=list(extra)).delete()
    return sub


def unsubscribe(actor, endpoint) -> int:
    field = "user" if isinstance(actor, User) else "customer"
    return PushSubscription.objects.filter(endpoint=endpoint, **{field: actor}).delete()[0]


# --------------------------------------------------------------------------
# تعیین گیرنده‌ها
# --------------------------------------------------------------------------
def _offline_and_new(kind, pk, conversation_id) -> bool:
    if presence.snapshot(kind, pk)["online"]:
        return False
    return cache.add(f"chat:push:{kind}:{pk}:{conversation_id}", 1, DEBOUNCE_SECONDS)  # debounce


def recipient_subscriptions(message):
    """[(subscription, recipient_kind)] برای گیرنده‌های آفلاینِ این پیام (بدون خود فرستنده)."""
    conversation = message.conversation
    subs = []
    if conversation.type == Conversation.Type.DIRECT:
        qs = PushSubscription.objects.filter(
            user__chat_memberships__conversation=conversation, user__is_active=True
        ).exclude(user_id=message.sender_user_id).select_related("user", "user__role", "user__access")
        candidates = [(s, "user", s.user_id, s.user) for s in qs]
    elif message.sender_customer_id:  # مشتری -> همه‌ی کارمندان دارای chat.view
        qs = PushSubscription.objects.filter(user__isnull=False, user__is_active=True).select_related(
            "user", "user__role", "user__access"
        )
        candidates = [(s, "user", s.user_id, s.user) for s in qs]
    else:  # کارمند -> مشتریِ همین گفتگو
        qs = PushSubscription.objects.filter(customer_id=conversation.customer_id, customer__is_active=True)
        candidates = [(s, "customer", s.customer_id, s.customer) for s in qs]

    decided = {}
    for sub, kind, pk, owner in candidates:
        if kind == "user":
            if message.sender_user_id == pk or not owner.has_permission(CHAT_SECTION, "view"):
                continue
        key = (kind, pk)
        if key not in decided:
            decided[key] = _offline_and_new(kind, pk, conversation.pk)
        if decided[key]:
            subs.append((sub, kind))
    return subs


def _display(person) -> str:
    return getattr(person, "full_name", "") or getattr(person, "username", "") or getattr(person, "phone", "")


def build_payload(message, recipient_kind) -> dict:
    if recipient_kind == "customer":
        title = SUPPORT_NAME
    elif message.sender_customer_id:
        title = _display(message.sender_customer)
    else:
        title = _display(message.sender_user)
    if getattr(settings, "CHAT_PUSH_SHOW_TEXT", True) and message.text:
        body = " ".join(message.text.split())[:MAX_BODY]
    elif message.attachments.exists():
        body = "فایل ارسال شد"
    else:
        body = "پیام جدید"
    return {
        "type": "chat.message",
        "title": title,
        "body": body,
        "conversation_id": message.conversation_id,
        "message_id": message.pk,
        "tag": f"chat-{message.conversation_id}",  # اعلان‌های یک گفتگو روی هم جایگزین می‌شوند
    }


# --------------------------------------------------------------------------
# ارسال
# --------------------------------------------------------------------------
def _send(subscription, payload):
    from pywebpush import webpush  # import تنبل: بدون پکیج هم پروژه بالا می‌آید

    webpush(
        subscription_info={
            "endpoint": subscription.endpoint,
            "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth},
        },
        data=json.dumps(payload, ensure_ascii=False),
        vapid_private_key=settings.CHAT_VAPID_PRIVATE_KEY,
        vapid_claims={"sub": getattr(settings, "CHAT_VAPID_SUBJECT", "mailto:admin@example.com")},
        ttl=60 * 60 * 24,
        timeout=10,
    )


def notify_message(message_id) -> int:
    """تعداد push ارسال‌شده. خطای یک دستگاه بقیه را متوقف نمی‌کند."""
    if not is_enabled():
        return 0
    message = (
        Message.objects.select_related("conversation", "sender_user", "sender_customer")
        .filter(pk=message_id, is_deleted=False)
        .first()
    )
    if message is None:
        return 0
    sent = 0
    for sub, kind in recipient_subscriptions(message):
        try:
            _send(sub, build_payload(message, kind))
        except Exception as exc:  # noqa: BLE001
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (404, 410):  # اشتراک منقضی/لغوشده
                sub.delete()
            else:
                logger.warning("chat push failed (status=%s): %s", status, type(exc).__name__)
                sub.failure_count += 1
                if sub.failure_count >= MAX_FAILURES:
                    sub.delete()
                else:
                    sub.save(update_fields=["failure_count"])
            continue
        sent += 1
        PushSubscription.objects.filter(pk=sub.pk).update(last_success_at=timezone.now(), failure_count=0)
    return sent


def enqueue(message_id) -> None:
    """بعد از commit صدا زده می‌شود. هیچ‌وقت exception نمی‌دهد (خرابی broker نباید ارسال پیام را خراب کند)."""
    if not is_enabled():
        return
    try:
        from .tasks import send_push_notification

        send_push_notification.delay(message_id)
    except Exception:  # noqa: BLE001
        logger.exception("chat push enqueue failed")
