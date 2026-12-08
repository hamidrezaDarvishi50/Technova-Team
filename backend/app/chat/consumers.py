# chat/consumers.py
# یک WebSocket برای هر کلاینت: /ws/chat/?ticket=<one-time-ticket>
#
# سرور -> کلاینت:
#   {"type": "ready"}
#   {"type": "message.new" | "message.updated", "conversation_id", "message": {...مثل REST...}, "unread_count"}
#   {"type": "message.deleted", "conversation_id", "message_id", "unread_count"}
#   {"type": "conversation.read", "conversation_id", "my_last_read_id", "peer_last_read_id", "unread_count"}
#   {"type": "typing", "conversation_id", "sender": {"type","id","name"}, "state": true|false}
#   {"type": "presence", "kind": "user"|"customer", "id", "online", "last_seen"}   (فقط برای کارمندان)
#   {"type": "pong"}
# کلاینت -> سرور:
#   {"type": "ping"}                                     (هر ≤۳۰ ثانیه؛ حضور را تمدید می‌کند)
#   {"type": "typing", "conversation_id": N, "state": true|false}
# کدهای بسته‌شدن: 4401 تیکت نامعتبر/منقضی یا دسترسی ندارد، 4400 پیام نامعتبر.

import json
from urllib.parse import parse_qs

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.core.cache import cache

from . import events, presence
from .payloads import build_payload, build_typing, can_type
from .ws_tickets import consume_ticket, load_actor

MAX_FRAME = 2048  # بایت؛ کلاینت فقط پیام‌های کوچک می‌فرستد
TYPING_MIN_INTERVAL = 2  # ثانیه: حداکثر یک رویداد typing(true) در هر ۲ ثانیه برای هر گفتگو


def _display(actor) -> str:
    return getattr(actor, "full_name", "") or getattr(actor, "username", "") or getattr(actor, "phone", "")


class ChatConsumer(AsyncWebsocketConsumer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.kind = None
        self.actor_id = None
        self.name = ""
        self.joined = []
        self.registered = False

    async def connect(self):
        await self.accept()
        query = parse_qs(self.scope.get("query_string", b"").decode("utf-8", "ignore"))
        ticket = (query.get("ticket") or [None])[0]
        data = await database_sync_to_async(consume_ticket)(ticket)  # cache sync است
        actor = await database_sync_to_async(load_actor)(data["kind"], data["id"]) if data else None
        if actor is None:
            await self.close(code=4401)
            return

        self.kind, self.actor_id, self.name = data["kind"], data["id"], _display(actor)
        if self.kind == "customer":
            self.joined = [events.customer_group(self.actor_id)]
        else:
            self.joined = [events.user_group(self.actor_id), events.STAFF_GROUP]
        for group in self.joined:
            await self.channel_layer.group_add(group, self.channel_name)
        await self.send(text_data=json.dumps({"type": "ready"}))

        self.registered = True
        if await database_sync_to_async(presence.connect)(self.kind, self.actor_id):
            await self._broadcast_presence(True, None)

    async def disconnect(self, code):
        for group in self.joined:
            await self.channel_layer.group_discard(group, self.channel_name)
        self.joined = []
        if self.registered:
            self.registered = False
            last_seen = await database_sync_to_async(presence.disconnect)(self.kind, self.actor_id)
            if last_seen is not None:
                await self._broadcast_presence(False, last_seen)

    async def _broadcast_presence(self, online, last_seen):
        try:
            await self.channel_layer.group_send(
                events.STAFF_GROUP, events.presence_message(self.kind, self.actor_id, online, last_seen)
            )
        except Exception:  # noqa: BLE001  خرابی Redis نباید اتصال را بشکند
            pass

    async def receive(self, text_data=None, bytes_data=None):
        if self.kind is None:
            return
        if text_data is None or len(text_data) > MAX_FRAME:
            await self.close(code=4400)
            return
        try:
            content = json.loads(text_data)
        except ValueError:
            await self.close(code=4400)
            return
        if not isinstance(content, dict):
            return

        kind = content.get("type")
        if kind == "ping":
            if await database_sync_to_async(presence.refresh)(self.kind, self.actor_id):
                await self._broadcast_presence(True, None)
            await self.send(text_data=json.dumps({"type": "pong"}))
        elif kind == "typing":
            await self._handle_typing(content)

    async def _handle_typing(self, content):
        conversation_id = content.get("conversation_id")
        if not isinstance(conversation_id, int) or isinstance(conversation_id, bool) or conversation_id < 1:
            return
        state = content.get("state", True)
        if not isinstance(state, bool):
            return
        # محدودیت نرخ: spam رها می‌شود (برای false هم همین‌طور؛ کلید جدا)
        limit_key = f"chat:typing:{self.kind}:{self.actor_id}:{conversation_id}:{int(state)}"
        if not await database_sync_to_async(cache.add)(limit_key, 1, TYPING_MIN_INTERVAL):
            return
        if not await database_sync_to_async(can_type)(self.kind, self.actor_id, conversation_id):
            return  # بی‌صدا: وجود گفتگو فاش نمی‌شود
        groups = await database_sync_to_async(self._groups_for)(conversation_id)
        message = events.typing_message(conversation_id, self.kind, self.actor_id, self.name, state)
        try:
            for group in groups:
                await self.channel_layer.group_send(group, message)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _groups_for(conversation_id):
        from .models import Conversation

        conversation = Conversation.objects.filter(pk=conversation_id).first()
        return events.groups_for(conversation) if conversation else []

    async def chat_event(self, message):
        """رویداد از Channel Layer؛ برای همین بیننده ساخته و دسترسی دوباره بررسی می‌شود."""
        if self.kind is None:
            return
        payload = await database_sync_to_async(build_payload)(
            self.kind, self.actor_id, message["event"], message["conversation_id"], message.get("message_id")
        )
        if payload is not None:
            await self.send(text_data=json.dumps(payload, ensure_ascii=False))

    async def chat_typing(self, message):
        if self.kind is None:
            return
        payload = await database_sync_to_async(build_typing)(self.kind, self.actor_id, message)
        if payload is not None:
            await self.send(text_data=json.dumps(payload, ensure_ascii=False))

    async def chat_presence(self, message):
        """حضور فقط به کارمند می‌رسد (مشتری هرگز نمی‌فهمد کدام کارمند آنلاین است)؛ دسترسی دوباره بررسی می‌شود."""
        if self.kind != "user" or (self.kind, self.actor_id) == (message["kind"], message["id"]):
            return
        actor = await database_sync_to_async(load_actor)(self.kind, self.actor_id)
        if actor is None:
            return
        await self.send(
            text_data=json.dumps(
                {
                    "type": "presence",
                    "kind": message["kind"],
                    "id": message["id"],
                    "online": message["online"],
                    "last_seen": message["last_seen"],
                }
            )
        )
