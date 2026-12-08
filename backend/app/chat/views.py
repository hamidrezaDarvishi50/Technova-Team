# chat/views.py  (فاز ۱: REST)
#
# دسترسی:
#  - مشتری: فقط گفتگوی پشتیبانیِ خودش.
#  - کارمند: نیازمند chat.view؛ ارسال پیام و شروع چت مستقیم نیازمند chat.create.
#  - گفتگوی direct فقط برای دو عضوش است (حتی ادمین هم نمی‌بیند).
#  - ویرایش/حذف پیام فقط توسط خودِ فرستنده.

import logging

from accounts.models import Customer, User
from django.conf import settings
from django.core.cache import cache
from django.db.models import Exists, OuterRef, Prefetch, Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied, Throttled, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from . import presence, push, services
from .access import get_conversation, is_sender
from .authentication import ChatJWTAuthentication
from .models import Attachment, Conversation, ConversationMember, Message
from .pagination import ConversationPagination
from .permissions import CHAT_SECTION, IsChatActor, IsChatStaff, can_send
from .serializers import (
    ConversationFilterSerializer,
    ConversationSerializer,
    DirectCreateSerializer,
    MessageCreateSerializer,
    MessageEditSerializer,
    MessagePageSerializer,
    MessageQuerySerializer,
    MessageSerializer,
    PaginatedConversationSerializer,
    PushSubscribeSerializer,
    PushUnsubscribeSerializer,
    ReadSerializer,
    StaffBriefSerializer,
    display_name,
)
from .ws_tickets import TICKET_TTL, issue_ticket

CHAT_TAG = ["Chat"]
AUTH_ERRORS = {
    401: OpenApiResponse(description="احراز هویت نشده"),
    403: OpenApiResponse(description="دسترسی ندارید (chat)"),
}
PAGE_PARAMS = [
    OpenApiParameter("page", int, description="شماره‌ی صفحه (از ۱)"),
    OpenApiParameter("page_size", int, description="تعداد در صفحه (پیش‌فرض ۲۰، حداکثر ۱۰۰)"),
]


def conversations_queryset():
    return Conversation.objects.select_related("customer", "last_message").prefetch_related(
        "last_message__attachments",
        Prefetch("members", queryset=ConversationMember.objects.select_related("user")),
    )


def messages_queryset(conversation):
    return conversation.messages.select_related("sender_user", "sender_customer").prefetch_related(
        "attachments"
    )


def conversation_response(request, conversation_id, code=status.HTTP_200_OK):
    conversation = conversations_queryset().get(pk=conversation_id)
    unread = services.unread_counts(request.user, [conversation.pk])
    data = ConversationSerializer(conversation, context={"request": request, "unread": unread}).data
    return Response(data, status=code)


class ChatBaseView(APIView):
    authentication_classes = [ChatJWTAuthentication]
    permission_classes = [IsChatActor]
    parser_classes = [JSONParser, MultiPartParser, FormParser]


# --------------------------------------------------------------------------
# صندوق گفتگوها
# --------------------------------------------------------------------------
class ConversationListView(ChatBaseView):
    @extend_schema(
        tags=CHAT_TAG,
        summary="لیست گفتگوها (صندوق)",
        description=(
            "مشتری: فقط یک گفتگوی پشتیبانی (اگر نبود ساخته می‌شود). "
            "کارمند: گفتگوهای پشتیبانی که حداقل یک پیام دارند + گفتگوهای مستقیمِ خودش، "
            "جدیدترین پیام اول."
        ),
        parameters=[ConversationFilterSerializer, *PAGE_PARAMS],
        responses={200: PaginatedConversationSerializer, 400: OpenApiResponse(description="پارامتر نامعتبر"), **AUTH_ERRORS},
    )
    def get(self, request):
        user = request.user
        filters = ConversationFilterSerializer(data=request.query_params)
        filters.is_valid(raise_exception=True)
        params = filters.validated_data

        if isinstance(user, Customer):
            own = services.get_or_create_support(user)
            queryset = conversations_queryset().filter(pk=own.pk)
        else:
            mine = ConversationMember.objects.filter(conversation=OuterRef("pk"), user=user)
            queryset = conversations_queryset().filter(last_message__isnull=False).filter(
                Q(type=Conversation.Type.SUPPORT) | Q(type=Conversation.Type.DIRECT, pk__in=mine.values("conversation"))
            )
            if "type" in params:
                queryset = queryset.filter(type=params["type"])
            if params.get("unanswered"):
                queryset = queryset.filter(
                    type=Conversation.Type.SUPPORT,
                    last_message__sender_customer__isnull=False,
                    last_message__is_deleted=False,
                )
            for token in (params.get("search") or "").split():
                customer_match = (
                    Q(customer__first_name__icontains=token)
                    | Q(customer__last_name__icontains=token)
                    | Q(customer__phone__icontains=token.lstrip("0") or token)
                )
                others = ConversationMember.objects.filter(conversation=OuterRef("pk")).exclude(user=user).filter(
                    Q(user__first_name__icontains=token)
                    | Q(user__last_name__icontains=token)
                    | Q(user__username__icontains=token)
                )
                queryset = queryset.filter(
                    Q(type=Conversation.Type.SUPPORT) & customer_match
                    | Q(type=Conversation.Type.DIRECT) & Exists(others)
                )
            if params.get("unread"):
                unread_ids = list(services.unread_counts(user, None))
                queryset = queryset.filter(pk__in=unread_ids)

        queryset = queryset.order_by("-last_message_at", "-id")
        paginator = ConversationPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        unread = services.unread_counts(user, [c.pk for c in page])
        data = ConversationSerializer(page, many=True, context={"request": request, "unread": unread}).data
        return paginator.get_paginated_response(data)


class ConversationDetailView(ChatBaseView):
    @extend_schema(
        tags=CHAT_TAG,
        summary="جزئیات یک گفتگو",
        responses={200: ConversationSerializer, 404: OpenApiResponse(description="گفتگو پیدا نشد"), **AUTH_ERRORS},
    )
    def get(self, request, pk):
        conversation = get_conversation(request.user, pk)
        return conversation_response(request, conversation.pk)


class DirectCreateView(ChatBaseView):
    permission_classes = [IsChatStaff]

    @extend_schema(
        tags=CHAT_TAG,
        summary="شروع (یا پیدا کردن) گفتگوی مستقیم با یک کارمند (نیازمند chat.create)",
        request=DirectCreateSerializer,
        responses={
            200: ConversationSerializer,
            201: ConversationSerializer,
            400: OpenApiResponse(description="کاربر نامعتبر"),
            **AUTH_ERRORS,
        },
    )
    def post(self, request):
        if not can_send(request.user):
            raise PermissionDenied("برای شروع گفتگو دسترسی chat.create لازم است.")
        serializer = DirectCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        target = User.objects.select_related("role", "access").filter(
            pk=serializer.validated_data["user_id"], is_active=True
        ).first()
        if target is None or not target.has_permission(CHAT_SECTION, "view"):
            raise ValidationError({"user_id": "این کارمند وجود ندارد یا به چت دسترسی ندارد."})
        if target.pk == request.user.pk:
            raise ValidationError({"user_id": "نمی‌توانی با خودت گفتگو کنی."})
        conversation, created = services.get_or_create_direct(request.user, target)
        return conversation_response(
            request, conversation.pk, status.HTTP_201_CREATED if created else status.HTTP_200_OK
        )


class StaffListView(ChatBaseView):
    permission_classes = [IsChatStaff]

    @extend_schema(
        tags=CHAT_TAG,
        summary="لیست کارمندان قابل‌گفتگو (برای شروع چت مستقیم)",
        parameters=[OpenApiParameter("search", str, description="نام یا نام‌کاربری")],
        responses={200: StaffBriefSerializer(many=True), **AUTH_ERRORS},
    )
    def get(self, request):
        users = User.objects.filter(is_active=True).exclude(pk=request.user.pk).select_related("role", "access")
        for token in (request.query_params.get("search") or "").split():
            users = users.filter(
                Q(first_name__icontains=token) | Q(last_name__icontains=token) | Q(username__icontains=token)
            )
        data = [
            {"id": u.id, "name": display_name(u), "role": u.role.name, **presence.snapshot("user", u.id)}
            for u in users.order_by("first_name", "last_name", "id")
            if u.has_permission(CHAT_SECTION, "view")  # دسترسی در JSON ذخیره است، پس در پایتون فیلتر می‌شود
        ]
        return Response(data)


class UnreadCountView(ChatBaseView):
    @extend_schema(
        tags=CHAT_TAG,
        summary="تعداد کل پیام‌های خوانده‌نشده (برای نشان‌گر کنار منو)",
        responses={200: OpenApiResponse(description="{unread_count, conversations}"), **AUTH_ERRORS},
    )
    def get(self, request):
        counts = services.unread_counts(request.user)
        return Response({"unread_count": sum(counts.values()), "conversations": len(counts)})


# --------------------------------------------------------------------------
# پیام‌ها
# --------------------------------------------------------------------------
class MessageListCreateView(ChatBaseView):
    @extend_schema(
        tags=CHAT_TAG,
        summary="تاریخچه‌ی پیام‌های یک گفتگو (cursor)",
        description=(
            "بدون پارامتر: آخرین پیام‌ها. before=<id>: قدیمی‌تر از آن (اسکرول به بالا). "
            "after=<id>: جدیدتر از آن (همگام‌سازی بعد از قطع اتصال). "
            "results همیشه از قدیمی به جدید است. اگر has_more=true بود، next_before (یا next_after) را برای صفحه‌ی بعد بفرست."
        ),
        parameters=[MessageQuerySerializer],
        responses={
            200: MessagePageSerializer,
            404: OpenApiResponse(description="گفتگو پیدا نشد"),
            **AUTH_ERRORS,
        },
    )
    def get(self, request, pk):
        conversation = get_conversation(request.user, pk)
        query = MessageQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        limit = query.validated_data["limit"]
        qs = messages_queryset(conversation)

        next_before = next_after = None
        if "after" in query.validated_data:
            rows = list(qs.filter(id__gt=query.validated_data["after"]).order_by("id")[: limit + 1])
            has_more = len(rows) > limit
            rows = rows[:limit]
            next_after = rows[-1].id if has_more else None
        else:
            if "before" in query.validated_data:
                qs = qs.filter(id__lt=query.validated_data["before"])
            rows = list(qs.order_by("-id")[: limit + 1])
            has_more = len(rows) > limit
            rows = rows[:limit][::-1]  # به ترتیب قدیمی -> جدید
            next_before = rows[0].id if has_more else None

        mine, peer = services.read_pointers(conversation, request.user)
        return Response(
            {
                "results": MessageSerializer(rows, many=True, context={"request": request}).data,
                "has_more": has_more,
                "next_before": next_before,
                "next_after": next_after,
                "my_last_read_id": mine,
                "peer_last_read_id": peer,
            }
        )

    @extend_schema(
        tags=CHAT_TAG,
        summary="ارسال پیام (متن و/یا فایل) — کارمند: نیازمند chat.create",
        description=(
            "برای فایل از multipart/form-data استفاده کن (کلید files، چند بار). "
            "اگر client_id تکراری باشد، پیام قبلی با کد ۲۰۰ برمی‌گردد و پیام تازه ساخته نمی‌شود."
        ),
        request=MessageCreateSerializer,
        responses={
            200: MessageSerializer,
            201: MessageSerializer,
            400: OpenApiResponse(description="پیام یا فایل نامعتبر"),
            404: OpenApiResponse(description="گفتگو پیدا نشد"),
            **AUTH_ERRORS,
        },
    )
    def post(self, request, pk):
        conversation = get_conversation(request.user, pk)
        if not can_send(request.user):
            raise PermissionDenied("برای ارسال پیام دسترسی chat.create لازم است.")

        serializer = MessageCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        client_id = data.get("client_id")

        duplicate = services.find_by_client_id(conversation, request.user, client_id)
        code = status.HTTP_200_OK
        if duplicate is None:
            try:
                duplicate = services.send_message(
                    conversation, request.user, data.get("text", ""), data.get("files", []), client_id
                )
                code = status.HTTP_201_CREATED
            except Exception:
                # ارسال همزمان دو درخواست با یک client_id: دومی به constraint یکتا می‌خورد
                duplicate = services.find_by_client_id(conversation, request.user, client_id)
                if duplicate is None:
                    raise
        message = messages_queryset(conversation).get(pk=duplicate.pk)
        return Response(MessageSerializer(message, context={"request": request}).data, status=code)


class MessageDetailView(ChatBaseView):
    def _load(self, request, pk):
        message = get_object_or_404(
            Message.objects.select_related("conversation", "sender_user", "sender_customer"), pk=pk
        )
        get_conversation(request.user, message.conversation_id)  # دسترسی به گفتگو (وگرنه 404)
        if not is_sender(request.user, message):
            raise PermissionDenied("فقط فرستنده می‌تواند پیامش را ویرایش یا حذف کند.")
        return message

    @extend_schema(
        tags=CHAT_TAG,
        summary="ویرایش متن پیام (فقط فرستنده)",
        request=MessageEditSerializer,
        responses={
            200: MessageSerializer,
            400: OpenApiResponse(description="متن نامعتبر یا پیام حذف شده"),
            404: OpenApiResponse(description="پیام پیدا نشد"),
            **AUTH_ERRORS,
        },
    )
    def patch(self, request, pk):
        message = self._load(request, pk)
        if message.is_deleted:
            raise ValidationError("پیام حذف شده قابل ویرایش نیست.")
        serializer = MessageEditSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        services.edit_message(message, serializer.validated_data["text"])
        message = messages_queryset(message.conversation).get(pk=message.pk)
        return Response(MessageSerializer(message, context={"request": request}).data)

    @extend_schema(
        tags=CHAT_TAG,
        summary="حذف پیام (فقط فرستنده)",
        description="حذف نرم: متن و فایل‌ها پاک می‌شوند و پیام به‌صورت «حذف‌شده» در گفتگو می‌ماند.",
        responses={204: OpenApiResponse(description="حذف شد"), 404: OpenApiResponse(description="پیام پیدا نشد"), **AUTH_ERRORS},
    )
    def delete(self, request, pk):
        services.delete_message(self._load(request, pk))
        return Response(status=status.HTTP_204_NO_CONTENT)


class ConversationReadView(ChatBaseView):
    @extend_schema(
        tags=CHAT_TAG,
        summary="علامت‌گذاری خوانده‌شدن تا یک پیام",
        description="اشاره‌گر فقط رو به جلو می‌رود. در گفتگوی پشتیبانی، خواندنِ هر کارمند برای همه‌ی کارمندان اعمال می‌شود.",
        request=ReadSerializer,
        responses={
            200: OpenApiResponse(description="{my_last_read_id, unread_count}"),
            404: OpenApiResponse(description="گفتگو پیدا نشد"),
            **AUTH_ERRORS,
        },
    )
    def post(self, request, pk):
        conversation = get_conversation(request.user, pk)
        serializer = ReadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        services.mark_read(conversation, request.user, serializer.validated_data.get("last_read_id"))
        mine, _ = services.read_pointers(conversation, request.user)
        unread = services.unread_counts(request.user, [conversation.pk]).get(conversation.pk, 0)
        return Response({"my_last_read_id": mine, "unread_count": unread})


# --------------------------------------------------------------------------
# دانلود فایل
# --------------------------------------------------------------------------
audit_log = logging.getLogger("chat.audit")
SAFE_INLINE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
DOWNLOAD_LIMIT = 120  # در هر پنجره
DOWNLOAD_WINDOW = 60  # ثانیه


class AttachmentDownloadView(ChatBaseView):
    @extend_schema(
        tags=CHAT_TAG,
        summary="دانلود فایل پیوست (فقط اعضای گفتگو)",
        description=(
            "همیشه به‌صورت attachment دانلود می‌شود؛ فقط تصاویر با inline=1 قابل نمایش درون صفحه‌اند. "
            "چون هدر Authorization لازم است، فرانت باید با fetch فایل را بگیرد و از blob URL استفاده کند."
        ),
        parameters=[OpenApiParameter("inline", int, description="۱ = نمایش درون صفحه (فقط تصویر)")],
        responses={200: OpenApiResponse(description="فایل"), 404: OpenApiResponse(description="پیدا نشد"), **AUTH_ERRORS},
    )
    def get(self, request, pk):
        self._throttle(request)
        attachment = get_object_or_404(Attachment.objects.select_related("message"), pk=pk)
        get_conversation(request.user, attachment.message.conversation_id)
        if attachment.message.is_deleted:
            raise NotFound()

        # inline فقط برای تصاویرِ allowlist (هرگز svg/html)؛ بقیه همیشه attachment
        inline = (
            request.query_params.get("inline") == "1"
            and attachment.kind == Attachment.Kind.IMAGE
            and attachment.content_type in SAFE_INLINE_TYPES
        )
        try:
            handle = attachment.file.open("rb")
        except (FileNotFoundError, ValueError):
            raise NotFound()
        audit_log.info(
            "download attachment=%s conversation=%s actor=%s:%s",
            attachment.pk,
            attachment.message.conversation_id,
            "customer" if isinstance(request.user, Customer) else "user",
            request.user.pk,
        )
        response = FileResponse(
            handle,
            as_attachment=not inline,
            filename=attachment.original_name,
            content_type=attachment.content_type,
        )
        response["X-Content-Type-Options"] = "nosniff"
        response["Content-Security-Policy"] = "default-src 'none'; sandbox"
        response["X-Frame-Options"] = "DENY"
        response["Referrer-Policy"] = "no-referrer"
        response["Cache-Control"] = "private, no-store"
        return response

    @staticmethod
    def _throttle(request):
        """سقف دانلود برای هر کاربر: جلوگیری از خالی‌کردن فایل‌ها با توکن دزدیده‌شده یا اسکریپت."""
        kind = "customer" if isinstance(request.user, Customer) else "user"
        key = f"chat:dl:{kind}:{request.user.pk}"
        cache.add(key, 0, DOWNLOAD_WINDOW)
        try:
            count = cache.incr(key)
        except ValueError:
            count, _ = 1, cache.set(key, 1, DOWNLOAD_WINDOW)
        if count > DOWNLOAD_LIMIT:
            raise Throttled(wait=DOWNLOAD_WINDOW, detail="تعداد دانلود بیش از حد است؛ کمی بعد دوباره تلاش کن.")


# --------------------------------------------------------------------------
# WebSocket
# --------------------------------------------------------------------------
class WsTicketView(ChatBaseView):
    @extend_schema(
        tags=CHAT_TAG,
        summary="گرفتن تیکت یک‌بارمصرف برای اتصال WebSocket",
        description=(
            "پاسخ: ticket (۳۰ ثانیه اعتبار، فقط یک بار). سپس به "
            "`ws(s)://<host>/ws/chat/?ticket=<ticket>` وصل شوید. برای هر اتصال (و هر reconnect) تیکت تازه بگیرید."
        ),
        request=None,
        responses={200: OpenApiResponse(description="{ticket, expires_in}"), **AUTH_ERRORS},
    )
    def post(self, request):
        return Response({"ticket": issue_ticket(request.user), "expires_in": TICKET_TTL})


# --------------------------------------------------------------------------
# Web Push (کاربر آفلاین)
# --------------------------------------------------------------------------
class PushPublicKeyView(ChatBaseView):
    @extend_schema(
        tags=CHAT_TAG,
        summary="کلید عمومی VAPID (برای pushManager.subscribe)",
        description="`enabled=false` یعنی سرور هنوز کلید VAPID ندارد؛ فرانت اشتراک نگیرد.",
        responses={200: OpenApiResponse(description="{enabled, public_key}"), **AUTH_ERRORS},
    )
    def get(self, request):
        if not push.is_enabled():
            return Response({"enabled": False, "public_key": None})
        return Response({"enabled": True, "public_key": settings.CHAT_VAPID_PUBLIC_KEY})


class PushSubscribeView(ChatBaseView):
    @extend_schema(
        tags=CHAT_TAG,
        summary="ثبت اشتراک Web Push این دستگاه",
        description="بدنه همان `subscription.toJSON()` مرورگر است. تکراری بودن endpoint مشکلی ندارد (به‌روزرسانی می‌شود).",
        request=PushSubscribeSerializer,
        responses={204: OpenApiResponse(description="ثبت شد"), 400: OpenApiResponse(description="نامعتبر"), **AUTH_ERRORS},
    )
    def post(self, request):
        serializer = PushSubscribeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        endpoint = push.validate_endpoint(data["endpoint"])
        p256dh = push.validate_key("p256dh", data["keys"]["p256dh"], 200)
        auth = push.validate_key("auth", data["keys"]["auth"], 100)
        push.subscribe(request.user, endpoint, p256dh, auth, request.META.get("HTTP_USER_AGENT", ""))
        return Response(status=status.HTTP_204_NO_CONTENT)


class PushUnsubscribeView(ChatBaseView):
    @extend_schema(
        tags=CHAT_TAG,
        summary="لغو اشتراک Web Push (هنگام خروج از حساب حتماً صدا بزنید)",
        request=PushUnsubscribeSerializer,
        responses={204: OpenApiResponse(description="لغو شد"), **AUTH_ERRORS},
    )
    def post(self, request):
        serializer = PushUnsubscribeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        push.unsubscribe(request.user, serializer.validated_data["endpoint"])
        return Response(status=status.HTTP_204_NO_CONTENT)
