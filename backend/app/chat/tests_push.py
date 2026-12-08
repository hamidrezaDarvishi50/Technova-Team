# تست‌های فاز ۴: Web Push + سخت‌تر کردن دانلود
import json
from unittest import mock

from accounts.models import Customer
from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings

from . import presence, push
from .management.commands.generate_vapid_keys import generate_keys
from .models import PushSubscription
from .tests import Base, client_for, make_staff, png_bytes, upload

EP = "https://fcm.googleapis.com/fcm/send/abc123"
KEYS = {"p256dh": "BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA_0QTpQtUbVlUls0VJXg7A8u-Ts1XbjhazAkj7I99e8QcYP7DkM", "auth": "tBHItJI5svbpez7KI4CCXg"}
VAPID = {"CHAT_VAPID_PUBLIC_KEY": "pub", "CHAT_VAPID_PRIVATE_KEY": "priv"}


def sub_body(endpoint=EP, **keys):
    return {"endpoint": endpoint, "keys": {**KEYS, **keys}}


class PushBase(Base):
    def setUp(self):
        super().setUp()
        cache.clear()


class VapidKeyTests(PushBase):
    def test_generated_keys_are_loadable_by_pywebpush_and_match(self):
        import base64

        from cryptography.hazmat.primitives import serialization
        from py_vapid import Vapid

        public, private = generate_keys()
        vapid = Vapid.from_string(private)
        raw = vapid.public_key.public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        self.assertEqual(base64.urlsafe_b64encode(raw).rstrip(b"=").decode(), public)

    def test_management_command_prints_env_lines(self):
        from io import StringIO

        out = StringIO()
        call_command("generate_vapid_keys", stdout=out)
        text = out.getvalue()
        for name in ("CHAT_VAPID_PUBLIC_KEY=", "CHAT_VAPID_PRIVATE_KEY=", "CHAT_VAPID_SUBJECT="):
            self.assertIn(name, text)


class SubscriptionApiTests(PushBase):
    def test_public_key_disabled_then_enabled(self):
        self.assertEqual(self.c1.get("/chat/push/public-key/").data, {"enabled": False, "public_key": None})
        with override_settings(**VAPID):
            self.assertEqual(self.c1.get("/chat/push/public-key/").data, {"enabled": True, "public_key": "pub"})

    def test_requires_auth_and_chat_access(self):
        from rest_framework.test import APIClient

        self.assertEqual(APIClient().post("/chat/push/subscribe/", sub_body(), format="json").status_code, 401)
        self.assertEqual(self.nc.post("/chat/push/subscribe/", sub_body(), format="json").status_code, 403)

    def test_subscribe_staff_and_customer(self):
        self.assertEqual(self.c1.post("/chat/push/subscribe/", sub_body(), format="json").status_code, 204)
        self.assertEqual(
            self.cc.post("/chat/push/subscribe/", sub_body("https://updates.push.services.mozilla.com/x/1"), format="json").status_code,
            204,
        )
        self.assertEqual(PushSubscription.objects.filter(user=self.s1).count(), 1)
        self.assertEqual(PushSubscription.objects.filter(customer=self.ali).count(), 1)

    def test_ssrf_and_bad_endpoints_rejected(self):
        bad = [
            "http://fcm.googleapis.com/x",  # http
            "https://evil.example/x",  # سرویس ناشناخته
            "https://127.0.0.1/x",
            "https://localhost/x",
            "https://169.254.169.254/latest/meta-data",
            "https://fcm.googleapis.com.evil.com/x",  # تقلید پسوند
            "https://evilfcm.googleapis.com.evil.io/x",
            "https://fcm.googleapis.com@evil.com/x",  # userinfo
            "https://fcm.googleapis.com:8443/x",  # پورت غیراستاندارد
            "ftp://fcm.googleapis.com/x",
            "not a url",
            "",
        ]
        for ep in bad:
            r = self.c1.post("/chat/push/subscribe/", sub_body(ep), format="json")
            self.assertEqual(r.status_code, 400, ep)
        self.assertEqual(PushSubscription.objects.count(), 0)

    def test_subdomain_of_allowed_host_ok(self):
        r = self.c1.post("/chat/push/subscribe/", sub_body("https://wns2-par02p.notify.windows.com/w/?token=1"), format="json")
        self.assertEqual(r.status_code, 204)

    def test_bad_keys_rejected(self):
        for keys in ({"p256dh": "<script>"}, {"auth": "x" * 101}, {"p256dh": ""}):
            r = self.c1.post("/chat/push/subscribe/", sub_body(**keys), format="json")
            self.assertEqual(r.status_code, 400, keys)

    def test_missing_fields_400(self):
        self.assertEqual(self.c1.post("/chat/push/subscribe/", {"endpoint": EP}, format="json").status_code, 400)

    def test_resubscribe_updates_and_moves_between_accounts(self):
        self.c1.post("/chat/push/subscribe/", sub_body(), format="json")
        self.c2.post("/chat/push/subscribe/", sub_body(auth="newauth"), format="json")  # همان مرورگر، حساب دیگر
        s = PushSubscription.objects.get()
        self.assertEqual((s.user_id, s.auth), (self.s2.id, "newauth"))

    def test_per_actor_cap(self):
        for i in range(push.MAX_SUBSCRIPTIONS_PER_ACTOR + 3):
            self.c1.post("/chat/push/subscribe/", sub_body(f"https://fcm.googleapis.com/fcm/send/{i}"), format="json")
        self.assertEqual(PushSubscription.objects.filter(user=self.s1).count(), push.MAX_SUBSCRIPTIONS_PER_ACTOR)
        self.assertFalse(PushSubscription.objects.filter(endpoint__endswith="/send/0").exists())  # قدیمی‌ترین حذف شد

    def test_unsubscribe_only_own(self):
        self.c1.post("/chat/push/subscribe/", sub_body(), format="json")
        self.assertEqual(self.c2.post("/chat/push/unsubscribe/", {"endpoint": EP}, format="json").status_code, 204)
        self.assertEqual(PushSubscription.objects.count(), 1)  # مال دیگری حذف نشد
        self.assertEqual(self.c1.post("/chat/push/unsubscribe/", {"endpoint": EP}, format="json").status_code, 204)
        self.assertEqual(PushSubscription.objects.count(), 0)


@override_settings(**VAPID)
class NotifyTests(PushBase):
    def sub(self, actor, n=1):
        ep = f"https://fcm.googleapis.com/fcm/send/{type(actor).__name__}{actor.pk}-{n}"
        owner = {"customer": actor} if isinstance(actor, Customer) else {"user": actor}
        return PushSubscription.objects.create(endpoint=ep, p256dh="a", auth="b", **owner)

    def notify(self, message_id):
        sent = []
        with mock.patch("chat.push._send", side_effect=lambda s, p: sent.append((s, p))):
            push.notify_message(message_id)
        return sent

    def test_direct_offline_recipient_gets_push(self):
        cid = self.direct(self.c1, self.s2)
        self.sub(self.s2), self.sub(self.s1), self.sub(self.s3)
        m = self.send(self.c1, cid, "سلام  \n  دوست   من")
        sent = self.notify(m["id"])
        self.assertEqual([s.user_id for s, _ in sent], [self.s2.id])  # نه فرستنده، نه شخص سوم
        payload = sent[0][1]
        self.assertEqual((payload["title"], payload["body"]), ("s1", "سلام دوست من"))
        self.assertEqual((payload["conversation_id"], payload["message_id"]), (cid, m["id"]))

    def test_online_recipient_not_pushed(self):
        cid = self.direct(self.c1, self.s2)
        self.sub(self.s2)
        presence.connect("user", self.s2.id)
        self.assertEqual(self.notify(self.send(self.c1, cid)["id"]), [])
        presence.disconnect("user", self.s2.id)
        self.assertEqual(len(self.notify(self.send(self.c1, cid)["id"])), 1)

    def test_debounce_per_recipient_and_conversation(self):
        cid = self.direct(self.c1, self.s2)
        self.sub(self.s2)
        self.assertEqual(len(self.notify(self.send(self.c1, cid, "1")["id"])), 1)
        self.assertEqual(self.notify(self.send(self.c1, cid, "2")["id"]), [])  # داخل ۲۰ ثانیه
        cache.clear()
        self.assertEqual(len(self.notify(self.send(self.c1, cid, "3")["id"])), 1)

    def test_multiple_devices_one_debounce_slot(self):
        cid = self.direct(self.c1, self.s2)
        self.sub(self.s2, 1), self.sub(self.s2, 2)
        self.assertEqual(len(self.notify(self.send(self.c1, cid)["id"])), 2)  # هر دو دستگاه

    def test_customer_message_notifies_offline_staff_with_chat_view_only(self):
        cid = self.conv_id()
        self.sub(self.s1), self.sub(self.s2), self.sub(self.nochat), self.sub(self.reader)
        presence.connect("user", self.s2.id)  # s2 آنلاین
        sent = self.notify(self.send(self.cc, cid, "کمک")["id"])
        self.assertEqual(sorted(s.user_id for s, _ in sent), sorted([self.s1.id, self.reader.id]))
        self.assertTrue(all(p["title"] == "علی رضایی" for _, p in sent))

    def test_staff_reply_notifies_customer_without_staff_name(self):
        cid = self.conv_id()
        self.sub(self.ali), self.sub(self.sara)
        m = self.send(self.c1, cid, "جواب شما")
        sent = self.notify(m["id"])
        self.assertEqual([s.customer_id for s, _ in sent], [self.ali.id])  # مشتری دیگر نه
        self.assertEqual(sent[0][1]["title"], "پشتیبانی")
        self.assertNotIn("s1", json.dumps(sent[0][1], ensure_ascii=False))

    def test_attachment_only_and_hidden_text(self):
        cid = self.conv_id()
        self.sub(self.s1)
        r = self.send_files(self.cc, cid, [upload("a.png", png_bytes())])
        self.assertEqual(self.notify(r.data["id"])[0][1]["body"], "فایل ارسال شد")
        cache.clear()
        with override_settings(CHAT_PUSH_SHOW_TEXT=False):
            self.assertEqual(self.notify(self.send(self.cc, cid, "رمز من 1234")["id"])[0][1]["body"], "پیام جدید")

    def test_long_text_truncated(self):
        cid = self.conv_id()
        self.sub(self.s1)
        self.assertEqual(len(self.notify(self.send(self.cc, cid, "x" * 500)["id"])[0][1]["body"]), push.MAX_BODY)

    def test_deleted_message_not_pushed(self):
        cid = self.direct(self.c1, self.s2)
        self.sub(self.s2)
        m = self.send(self.c1, cid)
        self.c1.delete(f"/chat/messages/{m['id']}/")
        self.assertEqual(self.notify(m["id"]), [])

    def test_gone_subscription_removed_other_errors_counted(self):
        cid = self.direct(self.c1, self.s2)
        s_gone, s_flaky = self.sub(self.s2, 1), self.sub(self.s2, 2)

        def fake(sub, payload):
            exc = Exception("boom")
            exc.response = mock.Mock(status_code=410 if sub.pk == s_gone.pk else 500)
            raise exc

        with mock.patch("chat.push._send", side_effect=fake):
            push.notify_message(self.send(self.c1, cid)["id"])
        self.assertFalse(PushSubscription.objects.filter(pk=s_gone.pk).exists())
        s_flaky.refresh_from_db()
        self.assertEqual(s_flaky.failure_count, 1)

    def test_one_failure_does_not_block_others(self):
        cid = self.direct(self.c1, self.s2)
        bad, good = self.sub(self.s2, 1), self.sub(self.s2, 2)
        sent = []

        def fake(sub, payload):
            if sub.pk == bad.pk:
                raise RuntimeError("network")
            sent.append(sub.pk)

        with mock.patch("chat.push._send", side_effect=fake):
            push.notify_message(self.send(self.c1, cid)["id"])
        self.assertEqual(sent, [good.pk])

    def test_too_many_failures_deletes_subscription(self):
        cid = self.direct(self.c1, self.s2)
        s = self.sub(self.s2)
        PushSubscription.objects.filter(pk=s.pk).update(failure_count=push.MAX_FAILURES - 1)
        with mock.patch("chat.push._send", side_effect=RuntimeError("x")):
            push.notify_message(self.send(self.c1, cid)["id"])
        self.assertFalse(PushSubscription.objects.filter(pk=s.pk).exists())


class EnqueueTests(PushBase):
    def test_disabled_without_keys_nothing_enqueued(self):
        cid = self.direct(self.c1, self.s2)
        with mock.patch("chat.tasks.send_push_notification.delay") as delay:
            with self.captureOnCommitCallbacks(execute=True):
                self.send(self.c1, cid)
        delay.assert_not_called()

    @override_settings(**VAPID)
    def test_enqueued_after_commit_when_enabled(self):
        cid = self.direct(self.c1, self.s2)
        with mock.patch("chat.tasks.send_push_notification.delay") as delay:
            with self.captureOnCommitCallbacks(execute=True):
                m = self.send(self.c1, cid)
        delay.assert_called_once_with(m["id"])

    @override_settings(**VAPID)
    def test_broker_down_does_not_break_sending(self):
        cid = self.direct(self.c1, self.s2)
        with mock.patch("chat.tasks.send_push_notification.delay", side_effect=ConnectionError("broker")):
            with self.captureOnCommitCallbacks(execute=True):
                r = self.c1.post(f"/chat/conversations/{cid}/messages/", {"text": "x"}, format="json")
        self.assertEqual(r.status_code, 201)


class DownloadHardeningTests(PushBase):
    def setUp(self):
        super().setUp()
        self.cid = self.conv_id()
        r = self.send_files(self.cc, self.cid, [upload("pic.png", png_bytes()), upload("r.pdf", b"%PDF-1.4 hi")])
        self.img, self.pdf = (a["id"] for a in r.data["attachments"])

    def test_headers_and_inline_rules(self):
        r = self.cc.get(f"/chat/attachments/{self.img}/", {"inline": 1})
        self.assertTrue(r["Content-Disposition"].startswith("inline"))
        self.assertEqual(r["X-Content-Type-Options"], "nosniff")
        self.assertEqual(r["X-Frame-Options"], "DENY")
        self.assertEqual(r["Referrer-Policy"], "no-referrer")
        self.assertIn("sandbox", r["Content-Security-Policy"])
        self.assertIn("no-store", r["Cache-Control"])
        r = self.cc.get(f"/chat/attachments/{self.pdf}/", {"inline": 1})  # غیرتصویر هرگز inline نمی‌شود
        self.assertTrue(r["Content-Disposition"].startswith("attachment"))

    def test_non_allowlisted_image_type_never_inline(self):
        from .models import Attachment

        Attachment.objects.filter(pk=self.img).update(content_type="image/svg+xml")
        r = self.cc.get(f"/chat/attachments/{self.img}/", {"inline": 1})
        self.assertTrue(r["Content-Disposition"].startswith("attachment"))

    def test_download_is_audited(self):
        with self.assertLogs("chat.audit", level="INFO") as logs:
            self.cc.get(f"/chat/attachments/{self.pdf}/")
        self.assertIn(f"attachment={self.pdf}", logs.output[0])
        self.assertIn(f"customer:{self.ali.id}", logs.output[0])

    def test_download_rate_limited(self):
        with mock.patch("chat.views.DOWNLOAD_LIMIT", 3):
            codes = [self.cc.get(f"/chat/attachments/{self.pdf}/").status_code for _ in range(5)]
        self.assertEqual(codes, [200, 200, 200, 429, 429])
        self.assertEqual(self.c1.get(f"/chat/attachments/{self.pdf}/").status_code, 200)  # سقف برای هر کاربر جداست

    def test_other_customer_still_404(self):
        self.assertEqual(client_for(self.sara).get(f"/chat/attachments/{self.pdf}/").status_code, 404)
