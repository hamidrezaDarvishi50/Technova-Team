from accounts.authentication import UserJWTAuthentication
from accounts.pagination import PAGE_PARAMS, paginate, paginated
from accounts.permission import IsAdminRole
from django.db.models import ProtectedError
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import DiscountCode
from .serializers import DiscountCodeSerializer

TAG = ["Discount Code"]

PaginatedDiscountCodeList = paginated(DiscountCodeSerializer)

AUTH_RESPONSES = {
    401: OpenApiResponse(description="احراز هویت نشده"),
    403: OpenApiResponse(description="دسترسی ندارید (فقط ادمین)"),
}


class DiscountCodeBaseView(APIView):
    """
    مدیریت کدهای تخفیف: فقط کارمند با role=admin.
    توکن مشتری (Customer) یا کاربر بدون توکن همیشه رد می‌شود.
    """

    authentication_classes = [UserJWTAuthentication]
    permission_classes = [IsAdminRole]


class DiscountCodeListView(DiscountCodeBaseView):
    @extend_schema(
        tags=TAG,
        summary="لیست کدهای تخفیف (فقط ادمین، با صفحه‌بندی)",
        parameters=PAGE_PARAMS,
        responses={
            200: PaginatedDiscountCodeList,
            404: OpenApiResponse(description="شماره‌ی صفحه نامعتبر"),
            **AUTH_RESPONSES,
        },
    )
    def get(self, request):
        codes = DiscountCode.objects.order_by("-created_at", "-id")
        return paginate(self, request, codes, DiscountCodeSerializer)

    @extend_schema(
        tags=TAG,
        summary="ساخت کد تخفیف (فقط ادمین)",
        request=DiscountCodeSerializer,
        responses={
            201: DiscountCodeSerializer,
            400: OpenApiResponse(description="داده نامعتبر"),
            **AUTH_RESPONSES,
        },
    )
    def post(self, request):
        serializer = DiscountCodeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class DiscountCodeDetailView(DiscountCodeBaseView):
    @extend_schema(
        tags=TAG,
        summary="جزئیات کد تخفیف (فقط ادمین)",
        responses={
            200: DiscountCodeSerializer,
            404: OpenApiResponse(description="کد تخفیف پیدا نشد"),
            **AUTH_RESPONSES,
        },
    )
    def get(self, request, pk):
        code = get_object_or_404(DiscountCode, pk=pk)
        return Response(DiscountCodeSerializer(code).data)

    @extend_schema(
        tags=TAG,
        summary="ویرایش کد تخفیف (فقط ادمین)",
        request=DiscountCodeSerializer,
        responses={
            200: DiscountCodeSerializer,
            400: OpenApiResponse(description="داده نامعتبر"),
            404: OpenApiResponse(description="کد تخفیف پیدا نشد"),
            **AUTH_RESPONSES,
        },
    )
    def patch(self, request, pk):
        code = get_object_or_404(DiscountCode, pk=pk)
        serializer = DiscountCodeSerializer(code, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    @extend_schema(
        tags=TAG,
        summary="حذف کد تخفیف (فقط ادمین)",
        responses={
            204: OpenApiResponse(description="حذف شد"),
            404: OpenApiResponse(description="کد تخفیف پیدا نشد"),
            409: OpenApiResponse(description="این کد در سفارش‌ها استفاده شده و حذف نمی‌شود"),
            **AUTH_RESPONSES,
        },
    )
    def delete(self, request, pk):
        code = get_object_or_404(DiscountCode, pk=pk)
        try:
            code.delete()
        except ProtectedError:
            return Response(
                {"detail": "این کد در سفارش‌ها استفاده شده و قابل حذف نیست."},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)