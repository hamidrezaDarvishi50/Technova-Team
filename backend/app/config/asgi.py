"""
ASGI config for config project.

HTTP -> Django؛ WebSocket -> Channels (با کنترل Origin).
"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

# باید قبل از import کردن کدی که مدل‌ها را می‌خواند، اجرا شود
django_asgi_app = get_asgi_application()

from channels.routing import ProtocolTypeRouter, URLRouter  # noqa: E402
from channels.security.websocket import OriginValidator  # noqa: E402
from chat.routing import websocket_urlpatterns  # noqa: E402
from django.conf import settings  # noqa: E402

application = ProtocolTypeRouter(
    {
        "http": django_asgi_app,
        "websocket": OriginValidator(URLRouter(websocket_urlpatterns), settings.CHAT_WS_ALLOWED_ORIGINS),
    }
)
