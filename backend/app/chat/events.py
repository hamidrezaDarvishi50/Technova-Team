# chat/events.py
# نقطه‌ی اتصال به WebSocket (فاز ۲). سرویس‌ها بعد از commit موفق این تابع را صدا می‌زنند.
# فعلاً کاری نمی‌کند؛ در فاز ۲ این‌جا رویداد به Channel Layer فرستاده می‌شود.


def publish(event: str, **payload) -> None:
    """event: message.new | message.updated | message.deleted | conversation.read"""
    return None
