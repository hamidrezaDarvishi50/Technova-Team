# chat/files.py
# اعتبارسنجی امن فایل‌های آپلودی: لیست مجاز (allowlist) + بررسی محتوای واقعی + پاک‌سازی نام.
# هیچ چیزی از ادعای کلاینت (content_type یا پسوند) به‌تنهایی پذیرفته نمی‌شود.

import os
import re
import unicodedata
import zipfile
from dataclasses import dataclass

from PIL import Image

MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB
MAX_FILES_PER_MESSAGE = 5
MAX_IMAGE_PIXELS = 50_000_000  # محافظ در برابر decompression bomb
MAX_ZIP_ENTRIES = 5000
MAX_NAME_STEM = 100

IMAGE_TYPES = {
    ".jpg": ("JPEG", "image/jpeg"),
    ".jpeg": ("JPEG", "image/jpeg"),
    ".png": ("PNG", "image/png"),
    ".webp": ("WEBP", "image/webp"),
    ".gif": ("GIF", "image/gif"),
}
OOXML_TYPES = {
    ".docx": ("word/", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ".xlsx": ("xl/", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ".pptx": ("ppt/", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
}
OTHER_TYPES = {
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".zip": "application/zip",
}
ALLOWED_EXTENSIONS = set(IMAGE_TYPES) | set(OOXML_TYPES) | set(OTHER_TYPES)

# علاوه بر allowlist: اگر هرجای نام (مثل evil.exe.pdf) یا داخل zip پسوند اجرایی باشد رد می‌شود
DANGEROUS_EXTENSIONS = {
    "exe", "dll", "bat", "cmd", "com", "msi", "scr", "pif", "cpl", "lnk", "hta", "reg",
    "js", "jse", "vbs", "vbe", "wsf", "wsh", "ps1", "psm1", "sh", "bash", "jar", "apk",
    "app", "bin", "run", "php", "phtml", "py", "pl", "rb", "asp", "aspx", "jsp", "cgi",
    "html", "htm", "xhtml", "svg", "docm", "xlsm", "pptm", "iso", "dmg", "msp", "gadget",
}  # fmt: skip


class FileRejected(ValueError):
    pass


@dataclass
class CheckedFile:
    kind: str  # image | file
    content_type: str
    ext: str
    safe_name: str
    size: int


def sanitize_filename(name: str) -> str:
    """نام نمایشی امن: بدون مسیر، کاراکتر کنترلی و کاراکترهای وارونه‌کننده‌ی جهت (مثل U+202E)."""
    name = os.path.basename((name or "").replace("\\", "/"))
    name = unicodedata.normalize("NFC", name)
    # حذف Cc/Cf (شامل bidi override و zero-width)؛ نیم‌فاصله‌ی فارسی (ZWNJ) می‌ماند
    name = "".join(
        ch for ch in name if ch == "‌" or unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn")
    )
    name = re.sub(r'[<>:"/\\|?*]', "_", name).strip(" .")
    stem, ext = os.path.splitext(name)
    stem = stem.strip(" .")[:MAX_NAME_STEM]
    return f"{stem or 'file'}{ext.lower()}"


def _segments_dangerous(name: str) -> bool:
    parts = name.lower().split(".")[1:]  # بخش‌های بعد از اولین نقطه
    return any(p.strip() in DANGEROUS_EXTENSIONS for p in parts)


def _check_image(f, ext):
    expected_format, content_type = IMAGE_TYPES[ext]
    try:
        f.seek(0)
        with Image.open(f) as img:
            if img.format != expected_format:
                raise FileRejected("محتوای تصویر با پسوند آن نمی‌خواند.")
            if img.width * img.height > MAX_IMAGE_PIXELS:
                raise FileRejected("ابعاد تصویر بیش از حد بزرگ است.")
            img.verify()
    except FileRejected:
        raise
    except Exception:  # فایل خراب، decompression bomb و ...
        raise FileRejected("تصویر معتبر نیست.")
    return content_type


def _check_zip(f, ext):
    f.seek(0)
    if not zipfile.is_zipfile(f):
        raise FileRejected("فایل zip معتبر نیست.")
    f.seek(0)
    try:
        with zipfile.ZipFile(f) as zf:
            names = zf.namelist()
    except Exception:
        raise FileRejected("فایل zip معتبر نیست.")
    if len(names) > MAX_ZIP_ENTRIES:
        raise FileRejected("تعداد فایل‌های داخل zip بیش از حد است.")
    for n in names:
        if n.startswith(("/", "\\")) or ".." in n.replace("\\", "/").split("/"):
            raise FileRejected("مسیر نامعتبر داخل zip.")
    if ext == ".zip":
        if any(_segments_dangerous("x." + n.rsplit("/", 1)[-1].lower()) for n in names):
            raise FileRejected("zip حاوی فایل اجرایی یا خطرناک است.")
        return OTHER_TYPES[".zip"]
    prefix, content_type = OOXML_TYPES[ext]
    if "[Content_Types].xml" not in names or not any(n.startswith(prefix) for n in names):
        raise FileRejected("ساختار فایل با پسوند آن نمی‌خواند.")
    return content_type


def check_upload(f) -> CheckedFile:
    """فایل را بررسی می‌کند؛ در صورت مشکل FileRejected با پیام فارسی."""
    if f.size == 0:
        raise FileRejected("فایل خالی است.")
    if f.size > MAX_FILE_SIZE:
        raise FileRejected("حجم هر فایل نباید بیشتر از ۱۰ مگابایت باشد.")

    safe_name = sanitize_filename(f.name)
    ext = os.path.splitext(safe_name)[1]
    if ext not in ALLOWED_EXTENSIONS:
        raise FileRejected("فرمت فایل مجاز نیست.")
    if _segments_dangerous(safe_name):
        raise FileRejected("نام فایل شامل پسوند اجرایی یا خطرناک است.")

    kind = "file"
    if ext in IMAGE_TYPES:
        content_type, kind = _check_image(f, ext), "image"
    elif ext == ".pdf":
        f.seek(0)
        if not f.read(5) == b"%PDF-":
            raise FileRejected("فایل PDF معتبر نیست.")
        content_type = OTHER_TYPES[".pdf"]
    elif ext in OOXML_TYPES or ext == ".zip":
        content_type = _check_zip(f, ext)
    else:  # txt / csv
        f.seek(0)
        if b"\x00" in f.read():
            raise FileRejected("فایل متنی معتبر نیست.")
        content_type = OTHER_TYPES[ext]

    f.seek(0)
    return CheckedFile(kind=kind, content_type=content_type, ext=ext, safe_name=safe_name, size=f.size)


# --------------------------------------------------------------------------
# متن پیام
# --------------------------------------------------------------------------
# کاراکترهای کنترلی (به‌جز \t \n \r) و bidi embedding/override (U+202A..U+202E) حذف می‌شوند.
# ZWNJ و LRM/RLM که در متن فارسی لازم‌اند می‌مانند.
_BAD_TEXT_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f‪-‮]")


def clean_text(value: str) -> str:
    value = (value or "").replace("\r\n", "\n").replace("\r", "\n")
    return _BAD_TEXT_CHARS.sub("", value).strip()
