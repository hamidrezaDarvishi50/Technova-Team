# chat/serializers.py

from accounts.models import Customer
from django.urls import reverse
from rest_framework import serializers

from . import presence
from .files import MAX_FILES_PER_MESSAGE, FileRejected, check_upload, clean_text
from .models import Attachment, Conversation, Message

MAX_TEXT_LENGTH = 4000
SUPPORT_NAME = "پشتیبانی"  # مشتری فقط همین را می‌بیند، نه نام کارمند
DELETED_NAME = "کاربر حذف‌شده"


def display_name(person) -> str:
    return getattr(person, "full_name", "") or getattr(person, "username", "") or getattr(person, "phone", "")


# --------------------------------------------------------------------------
# پیام
# --------------------------------------------------------------------------
class AttachmentSerializer(serializers.ModelSerializer):
    name = serializers.CharField(source="original_name", read_only=True)
    url = serializers.SerializerMethodField()

    class Meta:
        model = Attachment
        fields = ["id", "kind", "name", "size", "content_type", "url"]
        read_only_fields = fields

    def get_url(self, obj) -> str:
        # آدرس endpoint کنترل‌شده؛ برای دانلود باید هدر Authorization فرستاده شود
        return self.context["request"].build_absolute_uri(reverse("chat-attachment", args=[obj.pk]))


class MessageSerializer(serializers.ModelSerializer):
    sender = serializers.SerializerMethodField()
    is_mine = serializers.SerializerMethodField()
    attachments = AttachmentSerializer(many=True, read_only=True)

    class Meta:
        model = Message
        fields = [
            "id",
            "conversation",
            "sender",
            "is_mine",
            "text",
            "attachments",
            "is_deleted",
            "edited_at",
            "created_at",
            "client_id",
        ]
        read_only_fields = fields

    def get_sender(self, obj) -> dict:
        viewer = self.context["request"].user
        if obj.sender_customer_id:
            customer = obj.sender_customer
            return {"type": "customer", "id": customer.id, "name": display_name(customer)}
        if obj.sender_user_id:
            if isinstance(viewer, Customer):
                return {"type": "staff", "id": None, "name": SUPPORT_NAME}
            user = obj.sender_user
            return {"type": "user", "id": user.id, "name": display_name(user)}
        return {"type": "unknown", "id": None, "name": DELETED_NAME}

    def get_is_mine(self, obj) -> bool:
        viewer = self.context["request"].user
        if isinstance(viewer, Customer):
            return obj.sender_customer_id == viewer.id
        return obj.sender_user_id == viewer.id

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.is_deleted:  # محتوای پیام حذف‌شده هیچ‌وقت برنمی‌گردد
            data["text"], data["attachments"] = "", []
        return data


class MessageCreateSerializer(serializers.Serializer):
    text = serializers.CharField(required=False, allow_blank=True, max_length=MAX_TEXT_LENGTH)
    client_id = serializers.UUIDField(required=False, help_text="شناسه‌ی یکتا از فرانت برای جلوگیری از پیام تکراری")
    files = serializers.ListField(
        child=serializers.FileField(allow_empty_file=True),
        required=False,
        max_length=MAX_FILES_PER_MESSAGE,
        help_text=f"حداکثر {MAX_FILES_PER_MESSAGE} فایل، هرکدام تا ۱۰ مگابایت (multipart)",
    )

    def validate_text(self, value):
        return clean_text(value)

    def validate_files(self, files):
        checked = []
        for f in files:
            try:
                checked.append((f, check_upload(f)))
            except FileRejected as exc:
                raise serializers.ValidationError(f"«{f.name[:60]}»: {exc}")
        return checked

    def validate(self, attrs):
        if not attrs.get("text") and not attrs.get("files"):
            raise serializers.ValidationError("پیام باید متن یا فایل داشته باشد.")
        return attrs


class MessageEditSerializer(serializers.Serializer):
    text = serializers.CharField(allow_blank=False, max_length=MAX_TEXT_LENGTH)

    def validate_text(self, value):
        value = clean_text(value)
        if not value:
            raise serializers.ValidationError("متن نمی‌تواند خالی باشد.")
        return value


class MessageQuerySerializer(serializers.Serializer):
    before = serializers.IntegerField(required=False, min_value=1, help_text="پیام‌های قدیمی‌تر از این شناسه")
    after = serializers.IntegerField(required=False, min_value=1, help_text="پیام‌های جدیدتر از این شناسه (برای همگام‌سازی)")
    limit = serializers.IntegerField(required=False, min_value=1, max_value=100, default=30)

    def validate(self, attrs):
        if "before" in attrs and "after" in attrs:
            raise serializers.ValidationError("before و after را همزمان نفرست.")
        return attrs


class MessagePageSerializer(serializers.Serializer):
    """فقط برای مستندات swagger."""

    results = MessageSerializer(many=True)
    has_more = serializers.BooleanField()
    next_before = serializers.IntegerField(allow_null=True)
    next_after = serializers.IntegerField(allow_null=True)
    my_last_read_id = serializers.IntegerField()
    peer_last_read_id = serializers.IntegerField()


class ReadSerializer(serializers.Serializer):
    last_read_id = serializers.IntegerField(required=False, min_value=1, help_text="خالی = تا آخرین پیام")


# --------------------------------------------------------------------------
# گفتگو
# --------------------------------------------------------------------------
class ConversationSerializer(serializers.ModelSerializer):
    """context لازم: request، unread (دیکشنری شناسه‌ی گفتگو -> تعداد)."""

    peer = serializers.SerializerMethodField()
    peer_presence = serializers.SerializerMethodField()
    unread_count = serializers.SerializerMethodField()
    last_message = serializers.SerializerMethodField()
    needs_reply = serializers.SerializerMethodField()
    my_last_read_id = serializers.SerializerMethodField()
    peer_last_read_id = serializers.SerializerMethodField()

    class Meta:
        model = Conversation
        fields = [
            "id",
            "type",
            "peer",
            "peer_presence",
            "unread_count",
            "needs_reply",
            "last_message",
            "last_message_at",
            "my_last_read_id",
            "peer_last_read_id",
        ]
        read_only_fields = fields

    @property
    def viewer(self):
        return self.context["request"].user

    def get_peer(self, obj) -> dict:
        if isinstance(self.viewer, Customer):
            return {"type": "support", "id": None, "name": SUPPORT_NAME}
        if obj.type == Conversation.Type.SUPPORT:
            customer = obj.customer
            return {"type": "customer", "id": customer.id, "name": display_name(customer), "phone": customer.phone}
        other = next((m.user for m in obj.members.all() if m.user_id != self.viewer.id), None)
        if other is None:
            return {"type": "user", "id": None, "name": DELETED_NAME}
        return {"type": "user", "id": other.id, "name": display_name(other)}

    def get_peer_presence(self, obj):
        """{online, last_seen} فقط برای کارمند؛ مشتری هرگز وضعیت کارمندان را نمی‌بیند."""
        if isinstance(self.viewer, Customer):
            return None
        if obj.type == Conversation.Type.SUPPORT:
            return presence.snapshot("customer", obj.customer_id)
        other = next((m.user_id for m in obj.members.all() if m.user_id != self.viewer.id), None)
        return presence.snapshot("user", other) if other else None

    def get_unread_count(self, obj) -> int:
        return self.context.get("unread", {}).get(obj.id, 0)

    def get_last_message(self, obj):
        message = obj.last_message
        if message is None:
            return None
        viewer = self.viewer
        if isinstance(viewer, Customer):
            sender_type = "customer" if message.sender_customer_id else "staff"
            is_mine = message.sender_customer_id == viewer.id
        else:
            sender_type = "customer" if message.sender_customer_id else "user"
            is_mine = message.sender_user_id == viewer.id
        return {
            "id": message.id,
            "text": "" if message.is_deleted else message.text[:100],
            "has_attachments": False if message.is_deleted else bool(message.attachments.all()),
            "is_deleted": message.is_deleted,
            "sender_type": sender_type,
            "is_mine": is_mine,
            "created_at": message.created_at,
        }

    def get_needs_reply(self, obj) -> bool:
        """گفتگوی پشتیبانی که آخرین پیامش از مشتری است (فقط برای کارمند معنا دارد)."""
        if isinstance(self.viewer, Customer) or obj.type != Conversation.Type.SUPPORT:
            return False
        message = obj.last_message
        return bool(message and message.sender_customer_id and not message.is_deleted)

    def _pointers(self, obj):
        viewer = self.viewer
        if isinstance(viewer, Customer):
            return obj.customer_last_read_id, obj.staff_last_read_id
        if obj.type == Conversation.Type.SUPPORT:
            return obj.staff_last_read_id, obj.customer_last_read_id
        mine = peer = 0
        for member in obj.members.all():
            if member.user_id == viewer.id:
                mine = member.last_read_id
            else:
                peer = member.last_read_id
        return mine, peer

    def get_my_last_read_id(self, obj) -> int:
        return self._pointers(obj)[0]

    def get_peer_last_read_id(self, obj) -> int:
        return self._pointers(obj)[1]


class ConversationFilterSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=Conversation.Type.choices, required=False)
    # default=None: بدون آن، DRF پارامتر غایب query را false حساب می‌کند (رفتار checkbox)
    unread = serializers.BooleanField(required=False, allow_null=True, default=None)
    unanswered = serializers.BooleanField(
        required=False, allow_null=True, default=None, help_text="فقط پشتیبانی‌هایی که آخرین پیامشان از مشتری است"
    )
    search = serializers.CharField(required=False, allow_blank=True, help_text="نام یا شماره‌ی مشتری / نام کارمند")


class PaginatedConversationSerializer(serializers.Serializer):
    """فقط برای مستندات swagger."""

    count = serializers.IntegerField()
    total_pages = serializers.IntegerField()
    page = serializers.IntegerField()
    page_size = serializers.IntegerField()
    next = serializers.CharField(allow_null=True)
    previous = serializers.CharField(allow_null=True)
    results = ConversationSerializer(many=True)


class DirectCreateSerializer(serializers.Serializer):
    user_id = serializers.IntegerField(min_value=1)


class StaffBriefSerializer(serializers.Serializer):
    """فقط برای مستندات swagger."""

    id = serializers.IntegerField()
    name = serializers.CharField()
    role = serializers.CharField()
    online = serializers.BooleanField()
    last_seen = serializers.DateTimeField(allow_null=True)


class PushKeysSerializer(serializers.Serializer):
    p256dh = serializers.CharField(max_length=200)
    auth = serializers.CharField(max_length=100)


class PushSubscribeSerializer(serializers.Serializer):
    """همان خروجی `subscription.toJSON()` مرورگر."""

    endpoint = serializers.CharField(max_length=1000)
    keys = PushKeysSerializer()
    expirationTime = serializers.FloatField(required=False, allow_null=True)


class PushUnsubscribeSerializer(serializers.Serializer):
    endpoint = serializers.CharField(max_length=1000)
