# chat/payloads.py
# ساخت محتوای رویداد برای «یک بیننده‌ی مشخص» (sync؛ از داخل consumer با database_sync_to_async صدا زده می‌شود).

from .access import has_access
from .models import Conversation, Message
from .permissions import can_send
from .serializers import MessageSerializer
from .services import read_pointers, unread_counts
from .ws_tickets import load_actor


class _RequestShim:
    """سریالایزرها request می‌خواهند؛ در WebSocket آدرس فایل نسبی (path) برگردانده می‌شود."""

    def __init__(self, user):
        self.user = user

    def build_absolute_uri(self, location):
        return location


def build_payload(kind, actor_id, event, conversation_id, message_id=None):
    actor = load_actor(kind, actor_id)
    if actor is None:
        return None
    conversation = Conversation.objects.filter(pk=conversation_id).first()
    if conversation is None or not has_access(actor, conversation):
        return None

    payload = {"type": event, "conversation_id": conversation.pk}

    if event in ("message.new", "message.updated"):
        message = (
            Message.objects.select_related("sender_user", "sender_customer")
            .prefetch_related("attachments")
            .filter(pk=message_id, conversation=conversation)
            .first()
        )
        if message is None:
            return None
        payload["message"] = MessageSerializer(message, context={"request": _RequestShim(actor)}).data
        payload["unread_count"] = unread_counts(actor, [conversation.pk]).get(conversation.pk, 0)
    elif event == "message.deleted":
        payload["message_id"] = message_id
        payload["unread_count"] = unread_counts(actor, [conversation.pk]).get(conversation.pk, 0)
    elif event == "conversation.read":
        mine, peer = read_pointers(conversation, actor)
        payload.update(
            my_last_read_id=mine,
            peer_last_read_id=peer,
            unread_count=unread_counts(actor, [conversation.pk]).get(conversation.pk, 0),
        )
    else:
        return None
    return payload


SUPPORT_NAME = "پشتیبانی"


def can_type(kind, actor_id, conversation_id) -> bool:
    """فرستنده‌ی typing: باید به گفتگو دسترسی داشته و اجازه‌ی ارسال پیام داشته باشد."""
    actor = load_actor(kind, actor_id)
    if actor is None or not can_send(actor):
        return False
    conversation = Conversation.objects.filter(pk=conversation_id).first()
    return conversation is not None and has_access(actor, conversation)


def build_typing(kind, actor_id, message):
    """رویداد typing برای «یک بیننده»؛ None اگر نباید دیده شود. مشتری هرگز هویت کارمند را نمی‌بیند."""
    if (kind, actor_id) == (message["sender_kind"], message["sender_id"]):
        return None  # خودم / تب‌های دیگر خودم
    actor = load_actor(kind, actor_id)
    if actor is None:
        return None
    conversation = Conversation.objects.filter(pk=message["conversation_id"]).first()
    if conversation is None or not has_access(actor, conversation):
        return None
    if kind == "customer":
        sender = {"type": "support", "id": None, "name": SUPPORT_NAME}
    else:
        sender = {"type": message["sender_kind"], "id": message["sender_id"], "name": message["sender_name"]}
    return {
        "type": "typing",
        "conversation_id": conversation.pk,
        "sender": sender,
        "state": message["state"],
    }
