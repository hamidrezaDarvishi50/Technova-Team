from drf_spectacular.utils import OpenApiParameter
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response


class StandardPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 50

    def get_paginated_response(self, data):
        return Response(
            {
                "count": self.page.paginator.count,
                "total_pages": self.page.paginator.num_pages,
                "page": self.page.number,
                "page_size": self.page.paginator.per_page,
                "next": self.get_next_link(),
                "previous": self.get_previous_link(),
                "results": data,
            }
        )


PAGE_PARAMS = [
    OpenApiParameter("page", int, description="شماره‌ی صفحه (از ۱)"),
    OpenApiParameter("page_size", int, description="تعداد در صفحه (پیش‌فرض ۱۰، حداکثر ۵۰)"),
]


def paginate(view, request, queryset, serializer_class):
    """queryset باید ترتیب «قطعی» داشته باشد (مثلاً -created_at و -id)، وگرنه ردیف‌ها بین صفحه‌ها جابه‌جا می‌شوند."""
    paginator = StandardPagination()
    page = paginator.paginate_queryset(queryset, request, view=view)
    data = serializer_class(page, many=True, context={"request": request}).data
    return paginator.get_paginated_response(data)


def paginated(serializer_class):
    """فقط برای مستندات swagger: شمای پاسخِ صفحه‌بندی‌شده. در سطح ماژول (یک بار) صدا بزن."""
    return type(
        f"Paginated{serializer_class.__name__}",
        (serializers.Serializer,),
        {
            "count": serializers.IntegerField(),
            "total_pages": serializers.IntegerField(),
            "page": serializers.IntegerField(),
            "page_size": serializers.IntegerField(),
            "next": serializers.CharField(allow_null=True),
            "previous": serializers.CharField(allow_null=True),
            "results": serializer_class(many=True),
        },
    )