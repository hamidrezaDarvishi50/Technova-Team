# chat/services.py

from accounts.models import Customer, User
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Max, Q
from django.utils import timezone

from . import events, push
from .files import CheckedFile
from .models import Attachment, Conversation, ConversationMember, Message


# --------------------------------------------------------------------------
# گفتگوها
# --------------------------------------------------------------------------
def get_or_create_support(customer) -> Conversation:
    try:
        return Conversation.objects.get(customer=customer)
    except Conversation.DoesNotExist:
        pass
    try:
        with transaction.atomic():
            return Conversation.objects.create(type=Conversation.Type.SUPPORT, customer=customer)
    except IntegrityError:  # درخواست همزمان دیگری ساخته است
        return Conversation.objects.get(customer=customer)


def get_or_create_direct(user_a, user_b) -> tuple[Conversation, bool]:
    low, high = sorted([user_a.id, user_b.id])
    key = f"{low}-{high}"
    existing = Conversation.objects.filter(direct_key=key).first()
    if existing:
        return existing, False
    try:
        with transaction.atomic():
            conversation = Conversation.objects.create(type=Conversation.Type.DIRECT, direct_key=key)
            ConversationMember.objects.bulk_create(
                [
                    ConversationMember(conversation=conversation, user=user_a),
                    ConversationMember(conversation=conversation, user=user_b),
                ]
            )
            return conversation, True
    except IntegrityError:
        return Conversation.objects.get(direct_key=key), False


# --------------------------------------------------------------------------
# خوانده شدن
# --------------------------------------------------------------------------
def advance_read_pointer(conversation, actor, up_to) -> None:
    """اشاره‌گر فقط رو به جلو می‌رود (به‌روزرسانی شرطی؛ مقاوم در برابر درخواست همزمان)."""
    if isinstance(actor, Customer):
        Conversation.objects.filter(pk=conversation.pk, customer_last_read_id__lt=up_to).update(
            customer_last_read_id=up_to
        )
    elif conversation.type == Conversation.Type.SUPPORT:
        Conversation.objects.filter(pk=conversation.pk, staff_last_read_id__lt=up_to).update(
            staff_last_read_id=up_to
        )
    else:
        ConversationMember.objects.filter(
            conversation=conversation, user=actor, last_read_id__lt=up_to
        ).update(last_read_id=up_to)


def mark_read(conversation, actor, up_to=None) -> None:
    latest = conversation.messages.aggregate(m=Max("id"))["m"] or 0
    target = latest if up_to is None else min(up_to, latest)
    if target > 0:
        advance_read_pointer(conversation, actor, target)
        transaction.on_commit(lambda: events.publish("conversation.read", conversation_id=conversation.pk))


def read_pointers(conversation, actor) -> tuple[int, int]:
    """(اشاره‌گر خودم، اشاره‌گر طرف مقابل) از روی داده‌ی تازه‌ی دیتابیس."""
    conv = Conversation.objects.get(pk=conversation.pk)
    if isinstance(actor, Customer):
        return conv.customer_last_read_id, conv.staff_last_read_id
    if conv.type == Conversation.Type.SUPPORT:
        return conv.staff_last_read_id, conv.customer_last_read_id
    mine = peer = 0
    for m in conv.members.all():
        if m.user_id == actor.id:
            mine = m.last_read_id
        else:
            peer = m.last_read_id
    return mine, peer


# --------------------------------------------------------------------------
# شمارنده‌ی خوانده‌نشده‌ها (با چند query ثابت، مستقل از تعداد گفتگوها)
# --------------------------------------------------------------------------
def unread_counts(actor, conversation_ids=None) -> dict[int, int]:
    """{conversation_id: تعداد پیام‌های خوانده‌نشده‌ی دیگران}؛ پیام‌های حذف‌شده حساب نمی‌شوند."""
    base = Message.objects.filter(is_deleted=False)
    if conversation_ids is not None:
        base = base.filter(conversation_id__in=conversation_ids)

    def grouped(qs):
        return {r["conversation_id"]: r["c"] for r in qs.values("conversation_id").annotate(c=Count("id"))}

    if isinstance(actor, Customer):
        return grouped(
            base.filter(
                conversation__customer=actor,
                sender_user__isnull=False,
                id__gt=F("conversation__customer_last_read_id"),
            )
        )

    counts = grouped(
        base.filter(
            conversation__type=Conversation.Type.SUPPORT,
            sender_customer__isnull=False,
            id__gt=F("conversation__staff_last_read_id"),
        )
    )
    counts.update(
        grouped(
            base.filter(
                conversation__type=Conversation.Type.DIRECT,
                conversation__members__user=actor,
                id__gt=F("conversation__members__last_read_id"),
            ).exclude(sender_user=actor)
        )
    )
    return counts


# --------------------------------------------------------------------------
# پیام‌ها
# --------------------------------------------------------------------------
def find_by_client_id(conversation, actor, client_id):
    if client_id is None:
        return None
    sender = {"sender_customer": actor} if isinstance(actor, Customer) else {"sender_user": actor}
    return Message.objects.filter(conversation=conversation, client_id=client_id, **sender).first()


def send_message(conversation, actor, text, checked_files, client_id=None) -> Message:
    """
    checked_files: لیست (UploadedFile, CheckedFile) که قبلاً اعتبارسنجی شده‌اند.
    همه‌چیز در یک تراکنش است؛ اگر چیزی شکست بخورد، فایل‌های نیمه‌ذخیره‌شده هم پاک می‌شوند.
    """
    saved_attachments = []
    try:
        with transaction.atomic():
            message = Message.objects.create(
                conversation=conversation,
                sender_customer=actor if isinstance(actor, Customer) else None,
                sender_user=actor if isinstance(actor, User) else None,
                text=text,
                client_id=client_id,
            )
            for upload, checked in checked_files:
                upload.name = f"upload{checked.ext}"  # نام کاربر وارد ذخیره‌سازی نمی‌شود
                saved_attachments.append(
                    Attachment.objects.create(
                        message=message,
                        file=upload,
                        kind=checked.kind,
                        original_name=checked.safe_name,
                        size=checked.size,
                        content_type=checked.content_type,
                    )
                )
            Conversation.objects.filter(
                Q(last_message__isnull=True) | Q(last_message_id__lt=message.id), pk=conversation.pk
            ).update(last_message=message, last_message_at=message.created_at)
            advance_read_pointer(conversation, actor, message.id)  # فرستنده تا این پیام را «خوانده» است
            transaction.on_commit(
                lambda: events.publish("message.new", conversation_id=conversation.pk, message_id=message.id)
            )
            transaction.on_commit(lambda: push.enqueue(message.id))  # کاربر آفلاین: Web Push
    except Exception:
        for attachment in saved_attachments:
            attachment.file.storage.delete(attachment.file.name)
        raise
    return message


def edit_message(message, text) -> Message:
    message.text = text
    message.edited_at = timezone.now()
    message.save(update_fields=["text", "edited_at"])
    transaction.on_commit(
        lambda: events.publish("message.updated", conversation_id=message.conversation_id, message_id=message.id)
    )
    return message


def delete_message(message) -> None:
    """حذف نرم: متن و فایل‌ها پاک می‌شوند و ردیف به‌صورت «پیام حذف‌شده» می‌ماند."""
    if message.is_deleted:
        return
    with transaction.atomic():
        message.attachments.all().delete()  # سیگنال فایل‌های دیسک را پاک می‌کند
        message.is_deleted = True
        message.deleted_at = timezone.now()
        message.text = ""
        message.save(update_fields=["is_deleted", "deleted_at", "text"])
        transaction.on_commit(
            lambda: events.publish(
                "message.deleted", conversation_id=message.conversation_id, message_id=message.id
            )
        )
