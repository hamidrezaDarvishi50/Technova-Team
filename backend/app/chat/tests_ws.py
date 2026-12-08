# تست‌های فاز ۲ (WebSocket). با TransactionTestCase چون on_commit باید واقعاً اجرا شود.
import asyncio

from accounts.models import Customer
from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.core.cache import cache
from django.test import TransactionTestCase, override_settings
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework.test import APIClient

from config.asgi import application

from .tests import make_staff
from .ws_tickets import consume_ticket, issue_ticket

LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}


def api(user):
    c = APIClient()
    t = RefreshToken.for_user(user)
    t["actor"] = "customer" if isinstance(user, Customer) else "user"
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {t.access_token}")
    return c


def _is_presence(output) -> bool:
    return output.get("type") == "websocket.send" and '"type": "presence"' in (output.get("text") or "")


class QuietCommunicator(WebsocketCommunicator):
    """تست‌های فاز ۱/۲ به رویدادهای حضور (فاز ۳) کاری ندارند؛ آن‌ها را نادیده می‌گیرد."""

    async def receive_output(self, timeout=1):
        while True:
            out = await super().receive_output(timeout)
            if not _is_presence(out):
                return out

    async def receive_nothing(self, timeout=0.1, interval=0.01):
        while True:
            if await super().receive_nothing(timeout, interval):
                return True
            out = self.output_queue.get_nowait()
            if not _is_presence(out):
                self.output_queue.put_nowait(out)
                return False


async def connect(user, origin=b"http://localhost:3000", ticket=None, quiet=True):
    ticket = ticket or await sync_to_async(issue_ticket)(user)
    comm = (QuietCommunicator if quiet else WebsocketCommunicator)(
        application, f"/ws/chat/?ticket={ticket}", headers=[(b"origin", origin)] if origin else []
    )
    ok, code = await comm.connect()
    return comm, ok, code


async def nothing(comm, wait=0.3):
    return await comm.receive_nothing(timeout=wait)


@override_settings(CHANNEL_LAYERS=LAYERS)
class WebSocketTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.alice = make_staff("alice")
        self.bob = make_staff("bob")
        self.carol = make_staff("carol")
        self.customer = Customer.objects.create(phone="09120000001", first_name="Cust")
        self.customer2 = Customer.objects.create(phone="09120000002", first_name="Cust2")

    # ---------- تیکت ----------
    def test_ticket_endpoint_requires_auth_and_issues(self):
        self.assertEqual(APIClient().post("/chat/ws-ticket/").status_code, 401)
        r = api(self.alice).post("/chat/ws-ticket/")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data["ticket"])
        self.assertEqual(r.data["expires_in"], 30)

    def test_staff_without_chat_cannot_get_ticket(self):
        u = make_staff("nochat", perms={})
        self.assertEqual(api(u).post("/chat/ws-ticket/").status_code, 403)

    def test_ticket_is_single_use(self):
        t = issue_ticket(self.alice)
        self.assertIsNotNone(consume_ticket(t))
        self.assertIsNone(consume_ticket(t))

    # ---------- اتصال ----------
    async def test_connect_ok_and_ping(self):
        comm, ok, _ = await connect(self.alice)
        self.assertTrue(ok)
        self.assertEqual((await comm.receive_json_from())["type"], "ready")
        await comm.send_json_to({"type": "ping"})
        self.assertEqual((await comm.receive_json_from())["type"], "pong")
        await comm.disconnect()

    async def test_bad_ticket_closed_4401(self):
        comm, ok, _ = await connect(self.alice, ticket="bogus")
        self.assertTrue(ok)
        out = await comm.receive_output()
        self.assertEqual(out["type"], "websocket.close")
        self.assertEqual(out["code"], 4401)

    async def test_ticket_cannot_be_reused(self):
        t = await sync_to_async(issue_ticket)(self.alice)
        c1, _, _ = await connect(self.alice, ticket=t)
        self.assertEqual((await c1.receive_json_from())["type"], "ready")
        c2, _, _ = await connect(self.alice, ticket=t)
        self.assertEqual((await c2.receive_output())["code"], 4401)
        await c1.disconnect()

    async def test_wrong_origin_rejected(self):
        comm, ok, _ = await connect(self.alice, origin=b"http://evil.example")
        self.assertFalse(ok)

    async def test_oversized_frame_closes(self):
        comm, _, _ = await connect(self.alice)
        await comm.receive_json_from()
        await comm.send_to(text_data="x" * 5000)
        self.assertEqual((await comm.receive_output())["code"], 4400)

    # ---------- رویدادها ----------
    async def test_direct_message_pushed_to_both_not_to_third(self):
        conv = (await sync_to_async(api(self.alice).post)("/chat/direct/", {"user_id": self.bob.id}, format="json")).data
        ca, _, _ = await connect(self.alice)
        cb, _, _ = await connect(self.bob)
        cc, _, _ = await connect(self.carol)
        for c in (ca, cb, cc):
            await c.receive_json_from()

        r = await sync_to_async(api(self.alice).post)(
            f"/chat/conversations/{conv['id']}/messages/", {"text": "hi"}, format="json"
        )
        self.assertEqual(r.status_code, 201)

        ev_b = await cb.receive_json_from()
        self.assertEqual(ev_b["type"], "message.new")
        self.assertEqual(ev_b["message"]["text"], "hi")
        self.assertFalse(ev_b["message"]["is_mine"])
        self.assertEqual(ev_b["unread_count"], 1)
        ev_a = await ca.receive_json_from()
        self.assertTrue(ev_a["message"]["is_mine"])
        self.assertEqual(ev_a["unread_count"], 0)
        self.assertTrue(await cc.receive_nothing(timeout=0.3))  # شخص سوم چیزی نمی‌گیرد
        for c in (ca, cb, cc):
            await c.disconnect()

    async def test_support_flow_customer_never_sees_staff_name(self):
        cust_ws, _, _ = await connect(self.customer)
        staff_ws, _, _ = await connect(self.alice)
        other_ws, _, _ = await connect(self.customer2)
        for c in (cust_ws, staff_ws, other_ws):
            await c.receive_json_from()

        r = await sync_to_async(api(self.customer).post)("/chat/conversations/", {}, format="json")
        cid = r.data["id"] if r.status_code in (200, 201) else None
        if cid is None:  # اگر مسیر ساخت گفتگوی مشتری فرق دارد
            from .models import Conversation
            from .services import get_or_create_support

            cid = (await sync_to_async(get_or_create_support)(self.customer)).pk

        await sync_to_async(api(self.customer).post)(f"/chat/conversations/{cid}/messages/", {"text": "help"}, format="json")
        ev_staff = await staff_ws.receive_json_from()
        self.assertEqual(ev_staff["message"]["sender"]["type"], "customer")
        ev_cust = await cust_ws.receive_json_from()
        self.assertTrue(ev_cust["message"]["is_mine"])

        await sync_to_async(api(self.alice).post)(f"/chat/conversations/{cid}/messages/", {"text": "ok"}, format="json")
        reply = await cust_ws.receive_json_from()
        self.assertEqual(reply["message"]["sender"], {"type": "staff", "id": None, "name": "پشتیبانی"})
        self.assertEqual(reply["unread_count"], 1)
        self.assertTrue(await other_ws.receive_nothing(timeout=0.3))  # مشتری دیگر چیزی نمی‌بیند
        for c in (cust_ws, staff_ws, other_ws):
            await c.disconnect()

    async def test_edit_delete_read_events(self):
        conv = (await sync_to_async(api(self.alice).post)("/chat/direct/", {"user_id": self.bob.id}, format="json")).data
        cid = conv["id"]
        cb, _, _ = await connect(self.bob)
        await cb.receive_json_from()
        m = (await sync_to_async(api(self.alice).post)(f"/chat/conversations/{cid}/messages/", {"text": "v1"}, format="json")).data
        await cb.receive_json_from()

        await sync_to_async(api(self.alice).patch)(f"/chat/messages/{m['id']}/", {"text": "v2"}, format="json")
        ev = await cb.receive_json_from()
        self.assertEqual((ev["type"], ev["message"]["text"]), ("message.updated", "v2"))

        await sync_to_async(api(self.alice).delete)(f"/chat/messages/{m['id']}/")
        ev = await cb.receive_json_from()
        self.assertEqual((ev["type"], ev["message_id"], ev["unread_count"]), ("message.deleted", m["id"], 0))

        m2 = (await sync_to_async(api(self.bob).post)(f"/chat/conversations/{cid}/messages/", {"text": "yo"}, format="json")).data
        await cb.receive_json_from()
        ca, _, _ = await connect(self.alice)
        await ca.receive_json_from()
        await sync_to_async(api(self.alice).post)(f"/chat/conversations/{cid}/read/", {}, format="json")
        ev_b = await cb.receive_json_from()
        self.assertEqual(ev_b["type"], "conversation.read")
        self.assertEqual(ev_b["peer_last_read_id"], m2["id"])
        ev_a = await ca.receive_json_from()
        self.assertEqual((ev_a["my_last_read_id"], ev_a["unread_count"]), (m2["id"], 0))
        await ca.disconnect()
        await cb.disconnect()

    async def test_revoked_permission_stops_events(self):
        from accounts.models import UserAccess

        conv = (await sync_to_async(api(self.alice).post)("/chat/direct/", {"user_id": self.bob.id}, format="json")).data
        cb, _, _ = await connect(self.bob)
        await cb.receive_json_from()

        def revoke():
            a = UserAccess.objects.get(user=self.bob)
            a.permissions = {}
            a.save()

        await sync_to_async(revoke)()
        await sync_to_async(api(self.alice).post)(f"/chat/conversations/{conv['id']}/messages/", {"text": "x"}, format="json")
        self.assertTrue(await cb.receive_nothing(timeout=0.3))
        await cb.disconnect()

    async def test_publish_failure_does_not_break_sending(self):
        from unittest import mock

        conv = (await sync_to_async(api(self.alice).post)("/chat/direct/", {"user_id": self.bob.id}, format="json")).data
        with mock.patch("chat.events.get_channel_layer", side_effect=RuntimeError("redis down")):
            r = await sync_to_async(api(self.alice).post)(
                f"/chat/conversations/{conv['id']}/messages/", {"text": "still saved"}, format="json"
            )
        self.assertEqual(r.status_code, 201)


# ==========================================================================
# فاز ۳: typing و حضور
# ==========================================================================
async def ready(user, **kw):
    comm, ok, _ = await connect(user, quiet=False, **kw)
    assert ok
    assert (await comm.receive_json_from())["type"] == "ready"
    return comm


async def drain(comm, wait=0.2):
    """رویدادهای حضور و ... را که منتظرشان نیستیم، دور می‌ریزد."""
    while not await comm.receive_nothing(timeout=wait):
        await comm.receive_json_from()


@override_settings(CHANNEL_LAYERS=LAYERS)
class PresenceTypingTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.alice = make_staff("alice")
        self.bob = make_staff("bob")
        self.carol = make_staff("carol")
        self.customer = Customer.objects.create(phone="09120000001", first_name="Cust")
        self.customer2 = Customer.objects.create(phone="09120000002", first_name="Cust2")

    async def _direct(self, a, b):
        return (await sync_to_async(api(a).post)("/chat/direct/", {"user_id": b.id}, format="json")).data["id"]

    # ---------- typing ----------
    async def test_direct_typing_reaches_only_peer(self):
        cid = await self._direct(self.alice, self.bob)
        ca, cb, cc = await ready(self.alice), await ready(self.bob), await ready(self.carol)
        for c in (ca, cb, cc):
            await drain(c)

        await ca.send_json_to({"type": "typing", "conversation_id": cid, "state": True})
        ev = await cb.receive_json_from()
        self.assertEqual(ev["type"], "typing")
        self.assertEqual(ev["conversation_id"], cid)
        self.assertEqual(ev["sender"], {"type": "user", "id": self.alice.id, "name": "alice"})
        self.assertTrue(ev["state"])
        self.assertTrue(await nothing(ca))  # فرستنده خودش نمی‌گیرد
        self.assertTrue(await nothing(cc))  # شخص سوم چیزی نمی‌بیند
        for c in (ca, cb, cc):
            await c.disconnect()

    async def test_typing_stop_event(self):
        cid = await self._direct(self.alice, self.bob)
        ca, cb = await ready(self.alice), await ready(self.bob)
        await drain(ca), await drain(cb)
        await ca.send_json_to({"type": "typing", "conversation_id": cid, "state": True})
        await cb.receive_json_from()
        await ca.send_json_to({"type": "typing", "conversation_id": cid, "state": False})
        ev = await cb.receive_json_from()
        self.assertFalse(ev["state"])
        await ca.disconnect(), await cb.disconnect()

    async def test_typing_rate_limited(self):
        cid = await self._direct(self.alice, self.bob)
        ca, cb = await ready(self.alice), await ready(self.bob)
        await drain(ca), await drain(cb)
        for _ in range(5):
            await ca.send_json_to({"type": "typing", "conversation_id": cid, "state": True})
        await cb.receive_json_from()
        self.assertTrue(await nothing(cb))  # بقیه رها شدند
        await ca.disconnect(), await cb.disconnect()

    async def test_typing_in_foreign_or_invalid_conversation_is_ignored(self):
        other = await self._direct(self.bob, self.carol)  # alice عضو نیست
        ca, cb = await ready(self.alice), await ready(self.bob)
        await drain(ca), await drain(cb)
        for bad in (other, 9999, "x", None, True, -1):
            await ca.send_json_to({"type": "typing", "conversation_id": bad, "state": True})
        await ca.send_json_to({"type": "typing", "conversation_id": other, "state": "yes"})
        self.assertTrue(await nothing(cb))
        self.assertTrue(await nothing(ca))
        await ca.disconnect(), await cb.disconnect()

    async def test_staff_without_create_cannot_type(self):
        ro = await sync_to_async(make_staff)("ro", perms={"chat": {"view": True}})
        cid = await self._direct(self.alice, ro)
        cro, ca = await ready(ro), await ready(self.alice)
        await drain(cro), await drain(ca)
        await cro.send_json_to({"type": "typing", "conversation_id": cid})
        self.assertTrue(await nothing(ca))
        await cro.disconnect(), await ca.disconnect()

    async def test_support_typing_hides_staff_identity_from_customer(self):
        conv = (await sync_to_async(api(self.customer).get)("/chat/conversations/")).data["results"][0]["id"]
        cc, ca, c2 = await ready(self.customer), await ready(self.alice), await ready(self.customer2)
        for c in (cc, ca, c2):
            await drain(c)

        await ca.send_json_to({"type": "typing", "conversation_id": conv})
        ev = await cc.receive_json_from()
        self.assertEqual(ev["sender"], {"type": "support", "id": None, "name": "پشتیبانی"})
        self.assertTrue(await nothing(c2))

        await cc.send_json_to({"type": "typing", "conversation_id": conv})
        ev = await ca.receive_json_from()
        self.assertEqual(ev["sender"]["type"], "customer")
        self.assertEqual(ev["sender"]["id"], self.customer.id)
        for c in (cc, ca, c2):
            await c.disconnect()

    # ---------- حضور ----------
    async def test_presence_online_offline_between_staff(self):
        cb = await ready(self.bob)
        await drain(cb)
        ca = await ready(self.alice)
        ev = await cb.receive_json_from()
        self.assertEqual(
            (ev["type"], ev["kind"], ev["id"], ev["online"], ev["last_seen"]),
            ("presence", "user", self.alice.id, True, None),
        )
        self.assertTrue(await nothing(ca))  # alice خودش را نمی‌بیند

        await ca.disconnect()
        ev = await cb.receive_json_from()
        self.assertEqual((ev["id"], ev["online"]), (self.alice.id, False))
        self.assertTrue(ev["last_seen"])
        await cb.disconnect()

    async def test_second_tab_does_not_flap_presence(self):
        cb = await ready(self.bob)
        await drain(cb)
        t1 = await ready(self.alice)
        await cb.receive_json_from()  # online
        t2 = await ready(self.alice)
        self.assertTrue(await nothing(cb))  # تب دوم رویداد جدید نمی‌سازد
        await t1.disconnect()
        self.assertTrue(await nothing(cb))  # هنوز یک تب باز است
        await t2.disconnect()
        ev = await cb.receive_json_from()
        self.assertFalse(ev["online"])
        await cb.disconnect()

    async def test_customer_presence_visible_to_staff_but_staff_hidden_from_customer(self):
        ca = await ready(self.alice)
        await drain(ca)
        cc = await ready(self.customer)
        ev = await ca.receive_json_from()
        self.assertEqual((ev["kind"], ev["id"], ev["online"]), ("customer", self.customer.id, True))

        cb = await ready(self.bob)  # کارمند آنلاین می‌شود
        await ca.receive_json_from()
        self.assertTrue(await nothing(cc))  # مشتری هیچ حضوری از کارمندان نمی‌گیرد
        for c in (ca, cb, cc):
            await c.disconnect()

    async def test_ping_after_expiry_reannounces_online(self):
        from . import presence

        cb = await ready(self.bob)
        await drain(cb)
        ca = await ready(self.alice)
        await cb.receive_json_from()
        await sync_to_async(cache.delete)(presence._key("user", self.alice.id))  # شبیه‌سازی انقضا
        await ca.send_json_to({"type": "ping"})
        self.assertEqual((await ca.receive_json_from())["type"], "pong")
        ev = await cb.receive_json_from()
        self.assertEqual((ev["id"], ev["online"]), (self.alice.id, True))
        await ca.disconnect(), await cb.disconnect()

    async def test_revoked_staff_stops_getting_presence(self):
        from accounts.models import UserAccess

        cb = await ready(self.bob)
        await drain(cb)

        def revoke():
            a = UserAccess.objects.get(user=self.bob)
            a.permissions = {}
            a.save()

        await sync_to_async(revoke)()
        ca = await ready(self.alice)
        self.assertTrue(await nothing(cb))
        await ca.disconnect(), await cb.disconnect()

    # ---------- REST ----------
    async def test_rest_shows_presence(self):
        cid = await self._direct(self.alice, self.bob)
        cb = await ready(self.bob)
        staff = (await sync_to_async(api(self.alice).get)("/chat/staff/")).data
        by_id = {s["id"]: s for s in staff}
        self.assertTrue(by_id[self.bob.id]["online"])
        self.assertIsNone(by_id[self.bob.id]["last_seen"])
        self.assertFalse(by_id[self.carol.id]["online"])

        await sync_to_async(api(self.alice).post)(f"/chat/conversations/{cid}/messages/", {"text": "hi"}, format="json")
        item = (await sync_to_async(api(self.alice).get)("/chat/conversations/")).data["results"][0]
        self.assertEqual(item["peer_presence"], {"online": True, "last_seen": None})

        await cb.disconnect()
        item = (await sync_to_async(api(self.alice).get)("/chat/conversations/")).data["results"][0]
        self.assertFalse(item["peer_presence"]["online"])
        self.assertTrue(item["peer_presence"]["last_seen"])

    async def test_customer_never_gets_presence_in_rest(self):
        item = (await sync_to_async(api(self.customer).get)("/chat/conversations/")).data["results"][0]
        self.assertIsNone(item["peer_presence"])
