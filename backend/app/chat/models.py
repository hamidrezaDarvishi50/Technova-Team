# chat/models.py

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.db.models.signals import post_delete
from django.db import transaction
from django.dispatch import receiver

from .storage import attachment_upload_to, get_private_storage


class Conversation(models.Model):
    class Type(models.TextChoices):
        SUPPORT = "support", "Support"  # یک گفتگو برای هر مشتری، مشترک بین کارمندان دارای دسترسی chat
        DIRECT = "direct", "Direct"  # گفتگوی خصوصی دو کارمند

    type = models.CharField(max_length=10, choices=Type.choices, db_index=True)
    customer = models.OneToOneField(
        "accounts.Customer",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="support_conversation",
    )
    # برای direct: "کوچکترشناسه-بزرگترشناسه"؛ یکتایی گفتگوی دو نفر را تضمین می‌کند
    direct_key = models.CharField(max_length=30, unique=True, null=True, blank=True)

    last_message = models.ForeignKey(
        "Message", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    last_message_at = models.DateTimeField(null=True, blank=True, db_index=True)

    # اشاره‌گر خوانده‌شدن در گفتگوی پشتیبانی (شناسه‌ی آخرین پیام خوانده‌شده)
    customer_last_read_id = models.PositiveBigIntegerField(default=0)
    staff_last_read_id = models.PositiveBigIntegerField(default=0)  # مشترک بین همه‌ی کارمندان

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-last_message_at", "-id"]

    def __str__(self):
        return f"Conversation({self.pk}, {self.type})"


class ConversationMember(models.Model):
    """اعضای گفتگوی direct و اشاره‌گر خوانده‌شدن هرکدام."""

    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="members")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="chat_memberships"
    )
    last_read_id = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["conversation", "user"], name="unique_chat_member")
        ]


class Message(models.Model):
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="messages")
    # فرستنده یا کارمند است یا مشتری (دقیقاً یکی؛ اگر حساب بعداً حذف شود هر دو خالی می‌شوند)
    sender_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    sender_customer = models.ForeignKey(
        "accounts.Customer", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    text = models.TextField(blank=True)

    # شناسه‌ی ساخته‌شده توسط فرانت؛ ارسال مجدد همان پیام (مثلاً بعد از قطعی نت) پیام تکراری نمی‌سازد
    client_id = models.UUIDField(null=True, blank=True)

    is_deleted = models.BooleanField(default=False)  # حذف نرم: متن و فایل‌ها پاک می‌شوند، ردیف می‌ماند
    deleted_at = models.DateTimeField(null=True, blank=True)
    edited_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        indexes = [models.Index(fields=["conversation", "id"])]
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "sender_user", "client_id"],
                condition=Q(client_id__isnull=False, sender_user__isnull=False),
                name="unique_user_client_id",
            ),
            models.UniqueConstraint(
                fields=["conversation", "sender_customer", "client_id"],
                condition=Q(client_id__isnull=False, sender_customer__isnull=False),
                name="unique_customer_client_id",
            ),
        ]

    def __str__(self):
        return f"Message({self.pk})"


class Attachment(models.Model):
    class Kind(models.TextChoices):
        IMAGE = "image", "Image"
        FILE = "file", "File"

    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="attachments")
    file = models.FileField(
        storage=get_private_storage, upload_to=attachment_upload_to, max_length=255
    )
    kind = models.CharField(max_length=10, choices=Kind.choices)
    original_name = models.CharField(max_length=150)  # فقط برای نمایش و نام دانلود (پاک‌سازی‌شده)
    size = models.PositiveIntegerField()
    content_type = models.CharField(max_length=100)  # از روی محتوای تأییدشده، نه ادعای کلاینت
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]


@receiver(post_delete, sender=Attachment)
def delete_attachment_file(sender, instance, **kwargs):
    # با هر حذف (حذف پیام، حذف نرم، cascade) فایل روی دیسک هم پاک شود
    name, storage = instance.file.name, instance.file.storage
    if name:
        transaction.on_commit(lambda: storage.delete(name))


class PushSubscription(models.Model):
    """اشتراک Web Push یک دستگاه/مرورگر (برای کارمند یا مشتری)."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE, related_name="chat_push_subscriptions"
    )
    customer = models.ForeignKey(
        "accounts.Customer", null=True, blank=True, on_delete=models.CASCADE, related_name="chat_push_subscriptions"
    )
    endpoint = models.CharField(max_length=1000, unique=True)
    p256dh = models.CharField(max_length=200)
    auth = models.CharField(max_length=100)
    user_agent = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    failure_count = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(Q(user__isnull=False, customer__isnull=True) | Q(user__isnull=True, customer__isnull=False)),
                name="chat_push_exactly_one_owner",
            )
        ]

    def __str__(self):
        return f"PushSubscription({self.pk})"
