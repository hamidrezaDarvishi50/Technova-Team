# chat/events.py
# سرویس‌ها بعد از commit موفق publish را صدا می‌زنند. این‌جا فقط یک «سیگنال سبک» (شناسه‌ها) به گروه‌های
# Channel Layer فرستاده می‌شود؛ محتوای نهایی را هر consumer برای بیننده‌ی خودش می‌سازد
# (تا نام کارمند برای مشتری فاش نشود و دسترسی دوباره چک شود).
#
# گروه‌ها:
#   chat.user.<id>      کارمند (گفتگوهای direct)
#   chat.customer.<id>  مشتری (گفتگوی پشتیبانی خودش)
#   chat.staff          همه‌ی کارمندان دارای chat.view (گفتگوهای پشتیبانی)

import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer

from .models import Conversation

logger = logging.getLogger(__name__)

STAFF_GROUP = "chat.staff"


def user_group(user_id) -> str:
    return f"chat.user.{int(user_id)}"


def customer_group(customer_id) -> str:
    return f"chat.customer.{int(customer_id)}"


def groups_for(conversation) -> list[str]:
    if conversation.type == Conversation.Type.SUPPORT:
        return [customer_group(conversation.customer_id), STAFF_GROUP]
    return [user_group(uid) for uid in conversation.members.values_list("user_id", flat=True)]


def publish(event: str, **payload) -> None:
    """event: message.new | message.updated | message.deleted | conversation.read
    هیچ‌وقت exception نمی‌دهد: خرابی Redis نباید ارسال پیام را خراب کند (پیام در دیتابیس ثبت شده است)."""
    try:
        layer = get_channel_layer()
        if layer is None:
            return
        conversation = Conversation.objects.filter(pk=payload["conversation_id"]).first()
        if conversation is None:
            return
        message = {
            "type": "chat.event",  # -> ChatConsumer.chat_event
            "event": event,
            "conversation_id": conversation.pk,
            "message_id": payload.get("message_id"),
        }
        send = async_to_sync(layer.group_send)
        for group in groups_for(conversation):
            send(group, message)
    except Exception:  # noqa: BLE001
        logger.exception("chat event publish failed: %s", event)


# --------------------------------------------------------------------------
# حضور و «در حال تایپ» (فاز ۳). این‌ها پیام Channel Layer می‌سازند؛ ارسال در consumer انجام می‌شود.
# --------------------------------------------------------------------------
def presence_message(kind, pk, online, last_seen=None) -> dict:
    return {
        "type": "chat.presence",  # -> ChatConsumer.chat_presence (فقط کارمندان می‌گیرند)
        "kind": kind,
        "id": int(pk),
        "online": bool(online),
        "last_seen": last_seen,
    }


def typing_message(conversation_id, sender_kind, sender_id, sender_name, state) -> dict:
    return {
        "type": "chat.typing",  # -> ChatConsumer.chat_typing
        "conversation_id": int(conversation_id),
        "sender_kind": sender_kind,
        "sender_id": int(sender_id),
        "sender_name": sender_name,
        "state": bool(state),
    }
