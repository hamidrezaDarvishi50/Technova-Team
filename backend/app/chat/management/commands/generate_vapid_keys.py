# python manage.py generate_vapid_keys
# یک جفت کلید VAPID برای Web Push می‌سازد. فقط یک بار اجرا کن و خروجی را در .env بگذار
# (کلید خصوصی را جایی منتشر نکن؛ با عوض شدن کلیدها همه‌ی اشتراک‌های قبلی بی‌اثر می‌شوند).

import base64

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.core.management.base import BaseCommand


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def generate_keys() -> tuple[str, str]:
    """(public, private) هر دو base64url بدون padding. private = DER/PKCS8 (فرمتی که pywebpush می‌پذیرد)."""
    key = ec.generate_private_key(ec.SECP256R1())
    private = key.private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return _b64(public), _b64(private)


class Command(BaseCommand):
    help = "Generate a VAPID key pair for chat Web Push notifications."

    def handle(self, *args, **options):
        public, private = generate_keys()
        self.stdout.write("# این سه خط را در فایل .env بگذار:")
        self.stdout.write(f"CHAT_VAPID_PUBLIC_KEY={public}")
        self.stdout.write(f"CHAT_VAPID_PRIVATE_KEY={private}")
        self.stdout.write("CHAT_VAPID_SUBJECT=mailto:you@example.com")
