import io
import os
import shutil
import tempfile
import uuid
import zipfile
from unittest import mock

from accounts.models import Customer, Role, User, UserAccess
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from PIL import Image
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from .files import sanitize_filename
from .models import Attachment, Conversation, Message
from .storage import PrivateFileSystemStorage


def client_for(user):
    c = APIClient()
    t = RefreshToken.for_user(user)
    t["actor"] = "customer" if isinstance(user, Customer) else "user"
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {t.access_token}")
    return c


def make_staff(username, perms=None):
    role, _ = Role.objects.get_or_create(code="sales", defaults={"name": "Sales"})
    u = User.objects.create_user(username, "pw", role=role, first_name=username)
    UserAccess.objects.create(user=u, permissions=perms if perms is not None else {"chat": {"view": True, "create": True}})
    return u


def png_bytes(size=(10, 10), fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", size, "red").save(buf, fmt)
    return buf.getvalue()


def zip_bytes(names):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n in names:
            z.writestr(n, "x")
    return buf.getvalue()


def upload(name, data, ct="application/octet-stream"):
    return SimpleUploadedFile(name, data, content_type=ct)


class Base(TestCase):
    def setUp(self):
        # فایل‌های تست در یک پوشه‌ی موقت می‌روند و فقط همان پاک می‌شود (به مسیر واقعی پروژه دست نمی‌زنیم)
        self.files_root = tempfile.mkdtemp(prefix="chat_test_")
        field = Attachment._meta.get_field("file")
        self._old_storage = field.storage
        field.storage = PrivateFileSystemStorage(location=self.files_root)
        self.addCleanup(lambda: setattr(field, "storage", self._old_storage))
        self.addCleanup(shutil.rmtree, self.files_root, ignore_errors=True)
        self.admin = User.objects.create_superuser("admin", "pw")
        self.ali = Customer.objects.create(phone="09121111111", first_name="علی", last_name="رضایی")
        self.sara = Customer.objects.create(phone="09352222222", first_name="سارا")
        self.s1, self.s2, self.s3 = make_staff("s1"), make_staff("s2"), make_staff("s3")
        self.reader = make_staff("reader", {"chat": {"view": True}})  # فقط خواندن
        self.nochat = make_staff("nochat", {"orders": {"view": True}})
        self.cc = client_for(self.ali)
        self.c1, self.c2, self.c3 = client_for(self.s1), client_for(self.s2), client_for(self.s3)
        self.rc, self.nc, self.ac = client_for(self.reader), client_for(self.nochat), client_for(self.admin)

    def conv_id(self, client=None):
        return (client or self.cc).get("/chat/conversations/").data["results"][0]["id"]

    def send(self, client, cid, text="سلام", **kw):
        r = client.post(f"/chat/conversations/{cid}/messages/", {"text": text, **kw}, format="json")
        self.assertIn(r.status_code, (200, 201), r.data)
        return r.data

    def send_files(self, client, cid, files, text=""):
        return client.post(f"/chat/conversations/{cid}/messages/", {"text": text, "files": files}, format="multipart")

    def direct(self, a, b_user):
        r = a.post("/chat/direct/", {"user_id": b_user.id}, format="json")
        self.assertIn(r.status_code, (200, 201), r.data)
        return r.data["id"]


class SupportChatTests(Base):
    def test_customer_gets_single_conversation(self):
        r = self.cc.get("/chat/conversations/")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["count"], 1)
        item = r.data["results"][0]
        self.assertEqual((item["type"], item["peer"]["name"], item["unread_count"], item["last_message"]), ("support", "پشتیبانی", 0, None))
        self.assertEqual(self.cc.get("/chat/conversations/").data["results"][0]["id"], item["id"])  # دوباره نمی‌سازد
        self.assertEqual(Conversation.objects.count(), 1)

    def test_full_flow_and_names(self):
        cid = self.conv_id()
        m1 = self.send(self.cc, cid, "سلام، سفارشم کجاست؟")
        self.assertEqual((m1["sender"]["type"], m1["is_mine"]), ("customer", True))
        # کارمند در صندوق می‌بیند
        inbox = self.c1.get("/chat/conversations/").data["results"]
        self.assertEqual(len(inbox), 1)
        self.assertEqual((inbox[0]["unread_count"], inbox[0]["needs_reply"]), (1, True))
        self.assertEqual(inbox[0]["peer"], {"type": "customer", "id": self.ali.id, "name": "علی رضایی", "phone": "9121111111"})
        # دیدن پیام‌ها توسط کارمند
        msgs = self.c1.get(f"/chat/conversations/{cid}/messages/").data
        self.assertEqual((msgs["results"][0]["sender"]["name"], msgs["results"][0]["is_mine"]), ("علی رضایی", False))
        # دو کارمند: خواندن یکی برای همه
        self.assertEqual(self.c1.post(f"/chat/conversations/{cid}/read/", {}, format="json").data["unread_count"], 0)
        self.assertEqual(self.c2.get("/chat/conversations/").data["results"][0]["unread_count"], 0)
        # پاسخ کارمند؛ مشتری فقط «پشتیبانی» می‌بیند
        m2 = self.send(self.c1, cid, "در حال ارسال است")
        self.assertEqual(m2["sender"], {"type": "user", "id": self.s1.id, "name": "s1"})
        cm = self.cc.get(f"/chat/conversations/{cid}/messages/").data
        self.assertEqual(cm["results"][1]["sender"], {"type": "staff", "id": None, "name": "پشتیبانی"})
        self.assertNotIn("s1", str(cm))
        item = self.cc.get("/chat/conversations/").data["results"][0]
        self.assertEqual((item["unread_count"], item["last_message"]["sender_type"], item["last_message"]["is_mine"]), (1, "staff", False))
        self.assertFalse(self.c2.get("/chat/conversations/").data["results"][0]["needs_reply"])
        # اشاره‌گرها: مشتری هنوز نخوانده، کارمندان تا آخر خوانده‌اند (فرستادن = خواندن)
        self.assertEqual((cm["my_last_read_id"], cm["peer_last_read_id"]), (m1["id"], m2["id"]))
        self.cc.post(f"/chat/conversations/{cid}/read/", {}, format="json")
        cm = self.cc.get(f"/chat/conversations/{cid}/messages/").data
        self.assertEqual(cm["my_last_read_id"], m2["id"])
        self.assertEqual(self.cc.get("/chat/unread-count/").data["unread_count"], 0)
        # کارمند: پیام مشتری خوانده‌شده را می‌بیند
        sm = self.c1.get(f"/chat/conversations/{cid}/messages/").data
        self.assertEqual(sm["peer_last_read_id"], m2["id"])

    def test_read_pointer_forward_only_and_clamped(self):
        cid = self.conv_id()
        ids = [self.send(self.cc, cid, f"m{i}")["id"] for i in range(3)]
        r = self.c1.post(f"/chat/conversations/{cid}/read/", {"last_read_id": ids[1]}, format="json")
        self.assertEqual((r.data["my_last_read_id"], r.data["unread_count"]), (ids[1], 1))
        r = self.c1.post(f"/chat/conversations/{cid}/read/", {"last_read_id": ids[0]}, format="json")
        self.assertEqual(r.data["my_last_read_id"], ids[1])  # عقب نمی‌رود
        r = self.c1.post(f"/chat/conversations/{cid}/read/", {"last_read_id": 999999}, format="json")
        self.assertEqual(r.data["my_last_read_id"], ids[2])  # از آخرین پیام جلوتر نمی‌رود
        self.assertEqual(self.c1.post(f"/chat/conversations/{cid}/read/", {"last_read_id": 0}, format="json").status_code, 400)

    def test_inbox_filters(self):
        cid_a = self.conv_id()
        cid_s = self.conv_id(client_for(self.sara))
        self.assertEqual(self.c1.get("/chat/conversations/").data["count"], 0)  # گفتگوی بدون پیام نمایش داده نمی‌شود
        self.send(self.cc, cid_a, "از علی")
        self.send(client_for(self.sara), cid_s, "از سارا")
        self.send(self.c1, cid_a, "پاسخ به علی")
        g = lambda q: self.c1.get("/chat/conversations/", q).data
        self.assertEqual(g({})["count"], 2)
        self.assertEqual(g({})["results"][0]["id"], cid_a)  # جدیدترین فعالیت اول
        self.assertEqual([c["id"] for c in g({"unanswered": "true"})["results"]], [cid_s])
        self.assertEqual([c["id"] for c in g({"unread": "true"})["results"]], [cid_s])
        self.assertEqual(g({"search": "علی رضایی"})["count"], 1)
        self.assertEqual(g({"search": "09352222222"})["count"], 1)
        self.assertEqual(g({"search": "nobody"})["count"], 0)
        self.assertEqual(g({"type": "direct"})["count"], 0)
        self.assertEqual(self.c1.get("/chat/conversations/?type=zzz").status_code, 400)
        self.assertEqual(self.c1.get("/chat/conversations/?page_size=1").data["total_pages"], 2)

    def test_permissions(self):
        cid = self.conv_id()
        self.send(self.cc, cid, "hi")
        # بدون chat.view هیچ‌چیز
        for url in ("/chat/conversations/", f"/chat/conversations/{cid}/", f"/chat/conversations/{cid}/messages/", "/chat/staff/", "/chat/unread-count/"):
            self.assertEqual(self.nc.get(url).status_code, 403, url)
            self.assertEqual(APIClient().get(url).status_code, 401, url)
        # فقط view: می‌خواند، نمی‌فرستد
        self.assertEqual(self.rc.get(f"/chat/conversations/{cid}/messages/").status_code, 200)
        self.assertEqual(self.rc.post(f"/chat/conversations/{cid}/messages/", {"text": "x"}, format="json").status_code, 403)
        self.assertEqual(self.rc.post("/chat/direct/", {"user_id": self.s1.id}, format="json").status_code, 403)
        # ادمین صندوق پشتیبانی را می‌بیند
        self.assertEqual(self.ac.get(f"/chat/conversations/{cid}/messages/").status_code, 200)
        # مشتری دیگر
        other = client_for(self.sara)
        self.assertEqual(other.get(f"/chat/conversations/{cid}/messages/").status_code, 404)
        self.assertEqual(other.post(f"/chat/conversations/{cid}/messages/", {"text": "x"}, format="json").status_code, 404)
        self.assertEqual(other.post(f"/chat/conversations/{cid}/read/", {}, format="json").status_code, 404)
        # مشتری به endpointهای کارمندی دسترسی ندارد
        self.assertEqual(self.cc.get("/chat/staff/").status_code, 403)
        self.assertEqual(self.cc.post("/chat/direct/", {"user_id": self.s1.id}, format="json").status_code, 403)
        # مشتری غیرفعال
        self.ali.is_active = False
        self.ali.save()
        self.assertEqual(self.cc.get("/chat/conversations/").status_code, 401)
        # کارمندی که دسترسی‌اش را از دست داد
        UserAccess.objects.filter(user=self.s1).update(permissions={})
        self.assertEqual(self.c1.get("/chat/conversations/").status_code, 403)

    def test_message_validation_and_sanitizing(self):
        cid = self.conv_id()
        url = f"/chat/conversations/{cid}/messages/"
        for bad in ({}, {"text": ""}, {"text": "   "}, {"text": "x" * 4001}, {"client_id": "not-uuid", "text": "a"}, {"text": "\u202e\x01\x02"}):
            self.assertEqual(self.cc.post(url, bad, format="json").status_code, 400, bad)
        self.assertEqual(self.cc.post(url, {"text": "a\x00b"}, format="json").status_code, 400)  # NUL رد می‌شود
        m = self.send(self.cc, cid, "  سلام\u202e\x07 خوب\u200cی\r\nخط دوم  ")
        self.assertEqual(m["text"], "سلام خوب\u200cی\nخط دوم")  # bidi override و کنترلی حذف؛ ZWNJ و خط جدید می‌ماند
        m = self.send(self.cc, cid, "<script>alert(1)</script> ' OR 1=1 --")
        self.assertEqual(m["text"], "<script>alert(1)</script> ' OR 1=1 --")  # خام و بدون تغییر ذخیره می‌شود (escape با فرانت)
        self.assertEqual(Message.objects.count(), 2)

    def test_client_id_idempotent(self):
        cid = self.conv_id()
        cl = str(uuid.uuid4())
        r1 = self.cc.post(f"/chat/conversations/{cid}/messages/", {"text": "یک", "client_id": cl}, format="json")
        r2 = self.cc.post(f"/chat/conversations/{cid}/messages/", {"text": "یک", "client_id": cl}, format="json")
        self.assertEqual((r1.status_code, r2.status_code), (201, 200))
        self.assertEqual(r1.data["id"], r2.data["id"])
        self.assertEqual(Message.objects.count(), 1)
        # کارمند با همان client_id پیام جدا می‌سازد (دامنه‌ی یکتایی: فرستنده)
        r3 = self.c1.post(f"/chat/conversations/{cid}/messages/", {"text": "دو", "client_id": cl}, format="json")
        self.assertEqual(r3.status_code, 201)
        self.assertEqual(Message.objects.count(), 2)

    def test_cursor_pagination(self):
        cid = self.conv_id()
        ids = [self.send(self.cc, cid, f"m{i}")["id"] for i in range(10)]
        url = f"/chat/conversations/{cid}/messages/"
        r = self.cc.get(url, {"limit": 4}).data
        self.assertEqual([m["id"] for m in r["results"]], ids[6:])  # صعودی
        self.assertEqual((r["has_more"], r["next_before"], r["next_after"]), (True, ids[6], None))
        r = self.cc.get(url, {"limit": 4, "before": r["next_before"]}).data
        self.assertEqual([m["id"] for m in r["results"]], ids[2:6])
        r = self.cc.get(url, {"limit": 4, "before": r["next_before"]}).data
        self.assertEqual(([m["id"] for m in r["results"]], r["has_more"], r["next_before"]), (ids[:2], False, None))
        r = self.cc.get(url, {"limit": 3, "after": ids[4]}).data
        self.assertEqual(([m["id"] for m in r["results"]], r["has_more"], r["next_after"]), (ids[5:8], True, ids[7]))
        r = self.cc.get(url, {"after": ids[9]}).data
        self.assertEqual((r["results"], r["has_more"]), ([], False))
        self.assertEqual(self.cc.get(url, {"before": 5, "after": 3}).status_code, 400)
        self.assertEqual(self.cc.get(url, {"limit": 101}).status_code, 400)
        self.assertEqual(self.cc.get(url, {"before": 0}).status_code, 400)

    def test_edit_and_delete_rules(self):
        cid = self.conv_id()
        mc = self.send(self.cc, cid, "اصلی")["id"]
        ms = self.send(self.c1, cid, "از کارمند")["id"]
        # ویرایش
        r = self.cc.patch(f"/chat/messages/{mc}/", {"text": "  ویرایش‌شده\u202e "}, format="json")
        self.assertEqual((r.status_code, r.data["text"]), (200, "ویرایش‌شده"))
        self.assertIsNotNone(r.data["edited_at"])
        for bad in ({}, {"text": ""}, {"text": "  "}, {"text": "x" * 4001}):
            self.assertEqual(self.cc.patch(f"/chat/messages/{mc}/", bad, format="json").status_code, 400)
        # فقط خودِ فرستنده: نه همکار، نه ادمین، نه مشتری برای پیام کارمند
        for c in (self.c2, self.ac):
            self.assertEqual(c.patch(f"/chat/messages/{ms}/", {"text": "x"}, format="json").status_code, 403)
            self.assertEqual(c.delete(f"/chat/messages/{ms}/").status_code, 403)
            self.assertEqual(c.patch(f"/chat/messages/{mc}/", {"text": "x"}, format="json").status_code, 403)
        self.assertEqual(self.cc.patch(f"/chat/messages/{ms}/", {"text": "x"}, format="json").status_code, 403)
        # کارمندِ بدون دسترسی به گفتگو (DM دیگران) 404
        dm = self.direct(self.c1, self.s2)
        md = self.send(self.c1, dm, "خصوصی")["id"]
        self.assertEqual(self.c3.patch(f"/chat/messages/{md}/", {"text": "x"}, format="json").status_code, 404)
        self.assertEqual(self.ac.delete(f"/chat/messages/{md}/").status_code, 404)
        self.assertEqual(self.c1.patch("/chat/messages/99999/", {"text": "x"}, format="json").status_code, 404)
        # حذف نرم
        self.assertEqual(self.cc.delete(f"/chat/messages/{mc}/").status_code, 204)
        self.assertEqual(self.cc.delete(f"/chat/messages/{mc}/").status_code, 204)  # تکراری مشکلی ندارد
        m = Message.objects.get(pk=mc)
        self.assertEqual((m.is_deleted, m.text), (True, ""))
        out = self.c1.get(f"/chat/conversations/{cid}/messages/").data["results"][0]
        self.assertEqual((out["is_deleted"], out["text"], out["attachments"], out["id"]), (True, "", [], mc))
        self.assertEqual(self.cc.patch(f"/chat/messages/{mc}/", {"text": "x"}, format="json").status_code, 400)
        # پیام حذف‌شده در شمارنده‌ی خوانده‌نشده حساب نمی‌شود
        self.assertEqual(self.c1.get("/chat/unread-count/").data["unread_count"], 0)
        item = self.c1.get("/chat/conversations/").data["results"][0]
        self.assertFalse(item["needs_reply"] and item["last_message"]["id"] == mc)

    def test_last_message_preview_updates_on_delete(self):
        cid = self.conv_id()
        m = self.send(self.cc, cid, "محرمانه " * 30)
        item = self.cc.get("/chat/conversations/").data["results"][0]
        self.assertEqual(len(item["last_message"]["text"]), 100)
        self.cc.delete(f"/chat/messages/{m['id']}/")
        item = self.cc.get("/chat/conversations/").data["results"][0]
        self.assertEqual((item["last_message"]["is_deleted"], item["last_message"]["text"]), (True, ""))


class DirectChatTests(Base):
    def test_direct_flow_and_privacy(self):
        a = self.direct(self.c1, self.s2)
        self.assertEqual(self.direct(self.c2, self.s1), a)  # از هر دو طرف همان گفتگو
        self.assertEqual(self.direct(self.c1, self.s2), a)
        self.assertEqual(Conversation.objects.filter(type="direct").count(), 1)
        # شروع اول 201، تکراری 200
        r = self.c1.post("/chat/direct/", {"user_id": self.s3.id}, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(self.c1.post("/chat/direct/", {"user_id": self.s3.id}, format="json").status_code, 200)
        m = self.send(self.c1, a, "سلام همکار")
        self.assertEqual(m["sender"], {"type": "user", "id": self.s1.id, "name": "s1"})
        # دیگران و ادمین دسترسی ندارند
        for c in (self.c3, self.ac, self.rc):
            self.assertEqual(c.get(f"/chat/conversations/{a}/messages/").status_code, 404)
            self.assertEqual(c.get(f"/chat/conversations/{a}/").status_code, 404)
            self.assertEqual(c.post(f"/chat/conversations/{a}/messages/", {"text": "x"}, format="json").status_code, 404)
            self.assertEqual(c.post(f"/chat/conversations/{a}/read/", {}, format="json").status_code, 404)
        self.assertEqual(self.cc.get(f"/chat/conversations/{a}/messages/").status_code, 404)  # مشتری هم نه
        # در صندوق ادمین و ثالث دیده نمی‌شود
        for c in (self.c3, self.ac):
            self.assertEqual([x for x in c.get("/chat/conversations/").data["results"] if x["type"] == "direct"], [])
        # شمارنده و خواندن اختصاصی هر نفر
        i2 = self.c2.get("/chat/conversations/").data["results"][0]
        self.assertEqual((i2["unread_count"], i2["peer"], i2["needs_reply"]), (1, {"type": "user", "id": self.s1.id, "name": "s1"}, False))
        self.assertEqual(self.c1.get("/chat/conversations/").data["results"][0]["unread_count"], 0)
        self.c2.post(f"/chat/conversations/{a}/read/", {}, format="json")
        r = self.c1.get(f"/chat/conversations/{a}/messages/").data
        self.assertEqual((r["my_last_read_id"], r["peer_last_read_id"]), (m["id"], m["id"]))
        # پاسخ طرف دوم
        self.send(self.c2, a, "سلام")
        self.assertEqual(self.c1.get("/chat/unread-count/").data, {"unread_count": 1, "conversations": 1})

    def test_direct_validation(self):
        self.assertEqual(self.c1.post("/chat/direct/", {"user_id": self.s1.id}, format="json").status_code, 400)  # خودش
        self.assertEqual(self.c1.post("/chat/direct/", {"user_id": self.nochat.id}, format="json").status_code, 400)  # بدون chat
        self.assertEqual(self.c1.post("/chat/direct/", {"user_id": 99999}, format="json").status_code, 400)
        self.assertEqual(self.c1.post("/chat/direct/", {}, format="json").status_code, 400)
        self.s2.is_active = False
        self.s2.save()
        self.assertEqual(self.c1.post("/chat/direct/", {"user_id": self.s2.id}, format="json").status_code, 400)

    def test_inbox_search_and_type(self):
        a = self.direct(self.c1, self.s2)
        self.send(self.c1, a, "x")
        cid = self.conv_id()
        self.send(self.cc, cid, "y")
        g = lambda q: self.c1.get("/chat/conversations/", q).data
        self.assertEqual(g({})["count"], 2)
        self.assertEqual([c["id"] for c in g({"type": "direct"})["results"]], [a])
        self.assertEqual([c["id"] for c in g({"search": "s2"})["results"]], [a])
        self.assertEqual(g({"search": "s1"})["count"], 0)  # اسم خودم حساب نمی‌شود
        self.assertEqual(g({"unread": "true"})["count"], 1)
        # DM خالی (بدون پیام) در صندوق نمی‌آید
        self.direct(self.c1, self.s3)
        self.assertEqual(g({})["count"], 2)

    def test_staff_list(self):
        r = self.c1.get("/chat/staff/")
        names = [u["name"] for u in r.data]
        self.assertEqual(sorted(names), ["admin", "reader", "s2", "s3"] if "admin" in names else ["reader", "s2", "s3"])
        self.assertNotIn("nochat", names)
        self.assertNotIn("s1", names)
        self.assertEqual(r.data[0].keys(), {"id", "name", "role", "online", "last_seen"})
        self.assertEqual([u["name"] for u in self.c1.get("/chat/staff/", {"search": "s2"}).data], ["s2"])
        self.s3.is_active = False
        self.s3.save()
        self.assertNotIn("s3", [u["name"] for u in self.c1.get("/chat/staff/").data])


class FileTests(Base):
    def setUp(self):
        super().setUp()
        self.cid = self.conv_id()

    def ok(self, *files, text=""):
        r = self.send_files(self.cc, self.cid, list(files), text)
        self.assertEqual(r.status_code, 201, r.data)
        return r.data

    def bad(self, *files, text=""):
        r = self.send_files(self.cc, self.cid, list(files), text)
        self.assertEqual(r.status_code, 400, r.data)
        self.assertEqual(Message.objects.count(), self._count)  # هیچ پیام نیمه‌کاره‌ای ساخته نمی‌شود
        return r

    @property
    def _count(self):
        return getattr(self, "_c", 0)

    def test_valid_types(self):
        docx = zip_bytes(["[Content_Types].xml", "word/document.xml"])
        files = [
            upload("عکس.png", png_bytes(), "text/html"),  # content_type کلاینت نادیده گرفته می‌شود
            upload("a.JPG", png_bytes(fmt="JPEG")),
            upload("a.webp", png_bytes(fmt="WEBP")),
            upload("a.gif", png_bytes(fmt="GIF")),
            upload("report.pdf", b"%PDF-1.4 hello"),
        ]
        d = self.ok(*files, text="فایل‌ها")
        self.assertEqual([a["kind"] for a in d["attachments"]], ["image", "image", "image", "image", "file"])
        self.assertEqual(d["attachments"][0]["content_type"], "image/png")
        self.assertEqual(d["attachments"][0]["name"], "عکس.png")
        d = self.ok(upload("sheet.xlsx", zip_bytes(["[Content_Types].xml", "xl/workbook.xml"])), upload("a.docx", docx),
                    upload("p.pptx", zip_bytes(["[Content_Types].xml", "ppt/presentation.xml"])),
                    upload("n.txt", "متن فارسی".encode()), upload("d.csv", b"a,b\n1,2\n"))
        self.assertEqual(len(d["attachments"]), 5)
        d = self.ok(upload("ok.zip", zip_bytes(["a.txt", "dir/b.png"])))
        self.assertEqual(d["attachments"][0]["content_type"], "application/zip")
        self.assertEqual(self.send_files(self.cc, self.cid, [upload("only.png", png_bytes())]).data["text"], "")  # فقط فایل بدون متن
        # نام ذخیره‌شده تصادفی است و نام کاربر در مسیر دیسک نیست
        for att in Attachment.objects.all():
            self.assertNotIn("a.JPG", att.file.name)
            self.assertRegex(os.path.basename(att.file.name), r"^[0-9a-f]{32}\.[a-z]+$")

    def test_rejections(self):
        pdf = b"%PDF-1.4"
        cases = {
            "exe": upload("setup.exe", b"MZ\x90\x00"),
            "svg": upload("x.svg", b"<svg onload=alert(1)/>"),
            "html": upload("x.html", b"<script>1</script>"),
            "php": upload("x.php", b"<?php ?>"),
            "no_ext": upload("noext", b"hello"),
            "double_ext": upload("evil.exe.pdf", pdf),
            "double_ext2": upload("evil.pdf.exe", pdf),
            "js_in_name": upload("a.js.txt", b"x"),
            "empty": upload("e.pdf", b""),
            "png_is_text": upload("fake.png", b"not an image"),
            "png_is_gif": upload("fake.png", png_bytes(fmt="GIF")),
            "pdf_is_text": upload("fake.pdf", b"hello"),
            "docx_plain_zip": upload("a.docx", zip_bytes(["a.txt"])),
            "docx_is_text": upload("a.docx", b"hello"),
            "xlsx_wrong_dir": upload("a.xlsx", zip_bytes(["[Content_Types].xml", "word/document.xml"])),
            "zip_with_exe": upload("a.zip", zip_bytes(["ok.txt", "tools/setup.EXE"])),
            "zip_with_html": upload("a.zip", zip_bytes(["index.html"])),
            "zip_traversal": upload("a.zip", zip_bytes(["../../etc/passwd"])),
            "zip_fake": upload("a.zip", b"PKnot really"),
            "text_binary": upload("a.txt", b"abc\x00def"),
            "old_doc": upload("a.doc", b"\xd0\xcf\x11\xe0"),
            "macro_xlsm": upload("a.xlsm", zip_bytes(["[Content_Types].xml", "xl/a"])),
            "big": upload("big.pdf", b"%PDF-" + b"0" * (10 * 1024 * 1024)),
        }
        for label, f in cases.items():
            r = self.send_files(self.cc, self.cid, [f])
            self.assertEqual(r.status_code, 400, (label, r.data))
        self.assertEqual(Message.objects.count(), 0)
        self.assertEqual(Attachment.objects.count(), 0)
        # یک فایل بد کل پیام را رد می‌کند (حتی با فایل خوب کنارش)
        r = self.send_files(self.cc, self.cid, [upload("ok.png", png_bytes()), upload("bad.exe", b"MZ")], "متن")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(Message.objects.count(), 0)
        # بیش از ۵ فایل
        r = self.send_files(self.cc, self.cid, [upload(f"{i}.txt", b"x") for i in range(6)])
        self.assertEqual(r.status_code, 400)
        # تصویر با ابعاد خیلی بزرگ (decompression bomb)
        big = io.BytesIO()
        Image.new("1", (8000, 8000)).save(big, "PNG")
        with mock.patch("chat.files.MAX_IMAGE_PIXELS", 1_000_000):
            self.assertEqual(self.send_files(self.cc, self.cid, [upload("b.png", big.getvalue())]).status_code, 400)
        self.assertEqual(Message.objects.count(), 0)
        self.assertEqual([f for _, _, fs in os.walk(self.files_root) for f in fs], [])

    def test_filename_sanitizing(self):
        self.assertEqual(sanitize_filename("../../etc/passwd.txt"), "passwd.txt")
        self.assertEqual(sanitize_filename("C:\\Users\\x\\y.PDF"), "y.pdf")
        self.assertEqual(sanitize_filename("report\u202etxt.exe"), "reporttxt.exe")  # RLO حذف می‌شود
        self.assertEqual(sanitize_filename("a\x00b\x1f.txt"), "ab.txt")
        self.assertEqual(sanitize_filename('we<>ird:"na|me?.txt'), "we__ird__na_me_.txt")
        self.assertEqual(sanitize_filename("می\u200cخواهم.txt"), "می\u200cخواهم.txt")  # نیم‌فاصله می‌ماند
        self.assertEqual(sanitize_filename("..."), "file")
        self.assertLessEqual(len(sanitize_filename("a" * 500 + ".pdf")), 104)
        d = self.ok(upload("gap\u202efdp.pdf", b"%PDF-1.4"))
        self.assertEqual(d["attachments"][0]["name"], "gapfdp.pdf")

    def test_download_security(self):
        d = self.ok(upload("p.png", png_bytes()), upload("doc.pdf", b"%PDF-1.4 secret"))
        img, pdf = d["attachments"]
        # دانلود: اعضا بله
        for c in (self.cc, self.c1, self.ac):
            r = c.get(f"/chat/attachments/{pdf['id']}/")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(b"".join(r.streaming_content), b"%PDF-1.4 secret")
            self.assertIn("attachment", r["Content-Disposition"])
            self.assertEqual(r["X-Content-Type-Options"], "nosniff")
            self.assertIn("sandbox", r["Content-Security-Policy"])
            self.assertEqual(r["Content-Type"], "application/pdf")
            self.assertEqual(r["Cache-Control"], "private, no-store")
        # inline فقط برای تصویر
        self.assertIn("inline", self.cc.get(f"/chat/attachments/{img['id']}/?inline=1")["Content-Disposition"])
        self.assertIn("attachment", self.cc.get(f"/chat/attachments/{pdf['id']}/?inline=1")["Content-Disposition"])
        self.assertIn("attachment", self.cc.get(f"/chat/attachments/{img['id']}/")["Content-Disposition"])
        # غریبه‌ها
        other = client_for(self.sara)
        for c in (other, self.nc):
            self.assertEqual(c.get(f"/chat/attachments/{pdf['id']}/").status_code, 404 if c is other else 403)
        self.assertEqual(APIClient().get(f"/chat/attachments/{pdf['id']}/").status_code, 401)
        self.assertEqual(self.cc.get("/chat/attachments/99999/").status_code, 404)
        # فایل خصوصی است و آدرس عمومی ندارد
        att = Attachment.objects.get(pk=pdf["id"])
        with self.assertRaises(ValueError):
            att.file.url
        self.assertTrue(att.file.path.startswith(self.files_root))
        # DM: فایل برای ثالث و ادمین 404
        dm = self.direct(self.c1, self.s2)
        r = self.send_files(self.c1, dm, [upload("s.pdf", b"%PDF-1.4")])
        aid = r.data["attachments"][0]["id"]
        self.assertEqual(self.c2.get(f"/chat/attachments/{aid}/").status_code, 200)
        for c in (self.c3, self.ac, self.cc):
            self.assertEqual(c.get(f"/chat/attachments/{aid}/").status_code, 404)

    def test_delete_removes_files(self):
        d = self.ok(upload("p.png", png_bytes()), upload("doc.pdf", b"%PDF-1.4"))
        paths = [a.file.path for a in Attachment.objects.all()]
        self.assertTrue(all(os.path.exists(p) for p in paths))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.cc.delete(f"/chat/messages/{d['id']}/").status_code, 204)
        self.assertEqual(Attachment.objects.count(), 0)
        self.assertFalse(any(os.path.exists(p) for p in paths))

    def test_edit_keeps_attachments(self):
        d = self.ok(upload("p.png", png_bytes()), text="قبل")
        r = self.cc.patch(f"/chat/messages/{d['id']}/", {"text": "بعد"}, format="json")
        self.assertEqual((r.data["text"], len(r.data["attachments"])), ("بعد", 1))

    def test_failure_cleans_up_saved_files(self):
        with mock.patch("chat.services.advance_read_pointer", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.send_files(self.cc, self.cid, [upload("p.png", png_bytes()), upload("d.pdf", b"%PDF-1.4")])
        self.assertEqual((Message.objects.count(), Attachment.objects.count()), (0, 0))
        self.assertEqual([f for _, _, fs in os.walk(self.files_root) for f in fs], [])


class MiscTests(Base):
    def test_query_counts_constant(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def count(client, url):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(client.get(url).status_code, 200)
            return len(ctx)

        counter = iter(range(10_000))

        def populate(n):
            for _ in range(n):
                cust = Customer.objects.create(phone=f"91000{next(counter):05d}")
                cid = self.conv_id(client_for(cust))
                self.send(client_for(cust), cid, "hi")
                self.send_files(client_for(cust), cid, [upload("a.png", png_bytes())])
            for _ in range(n):
                u = make_staff(f"d{next(counter)}")
                self.send(self.c1, self.direct(self.c1, u), "dm")

        populate(2)
        cid = self.conv_id()
        for i in range(3):
            self.send(self.cc, cid, f"m{i}")
            self.send(self.c1, cid, f"r{i}")
        urls = [(self.c1, "/chat/conversations/?page_size=100"), (self.c1, f"/chat/conversations/{cid}/messages/"), (self.cc, f"/chat/conversations/{cid}/messages/"), (self.c1, "/chat/unread-count/")]
        before = [count(c, u) for c, u in urls]
        populate(10)
        for i in range(20):
            self.send(self.cc, cid, f"n{i}")
        self.assertEqual([count(c, u) for c, u in urls], before)  # بدون N+1

    def test_schema(self):
        r = APIClient().get("/schema/")
        self.assertEqual(r.status_code, 200)
        r.render()
        for needle in (b"/chat/conversations/{id}/messages/", b"/chat/attachments/{id}/", b"/chat/messages/{id}/"):
            self.assertIn(needle, r.content)
