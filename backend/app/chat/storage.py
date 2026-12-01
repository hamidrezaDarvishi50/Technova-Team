# chat/storage.py
# فایل‌های چت در یک مسیر خصوصی ذخیره می‌شوند، نه زیر MEDIA_ROOT.
# base_url=None یعنی هیچ آدرس عمومی‌ای برای این فایل‌ها ساخته نمی‌شود؛
# تنها راه دانلود، endpoint کنترل‌شده‌ی /chat/attachments/<id>/ است.

import os
import uuid
from pathlib import Path

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils import timezone


class PrivateFileSystemStorage(FileSystemStorage):
    """بدون URL: FileSystemStorage در نبود base_url به MEDIA_URL برمی‌گردد که این‌جا گمراه‌کننده است."""

    def url(self, name):
        raise ValueError("فایل‌های چت آدرس عمومی ندارند؛ از /chat/attachments/<id>/ استفاده کن.")


def get_private_storage():
    root = getattr(settings, "CHAT_FILES_ROOT", None) or (
        Path(settings.BASE_DIR) / "private_media" / "chat"
    )
    return PrivateFileSystemStorage(location=str(root))


def attachment_upload_to(instance, filename):
    # نام ذخیره‌شده تصادفی است؛ نام کاربر هرگز در مسیر دیسک نمی‌آید.
    # پسوند قبلاً با لیست مجاز بررسی شده است.
    ext = os.path.splitext(filename)[1].lower()
    return f"{timezone.now():%Y/%m}/{uuid.uuid4().hex}{ext}"
