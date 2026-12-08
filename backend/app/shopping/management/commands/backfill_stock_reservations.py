# python manage.py backfill_stock_reservations
# یک‌بار بعد از migrate اجرا کن: سفارش‌های فعلیِ pending/paid/shipped که قبل از این قابلیت ساخته شده‌اند
# رزرو می‌گیرند و برای سفارش‌هایی که تاریخچه ندارند یک ردیف اولیه ثبت می‌شود.
# امن برای اجرای دوباره است (idempotent).

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import F

from products.models import Product
from shopping.models import Order, OrderStatusLog

ACTIVE = [Order.Status.PENDING, Order.Status.PAID, Order.Status.SHIPPED]


class Command(BaseCommand):
    help = "Reserve stock for existing active orders and seed status history."

    @transaction.atomic
    def handle(self, *args, **options):
        reserved_orders = oversold = seeded = 0

        orders = (
            Order.objects.select_for_update()
            .filter(status__in=ACTIVE, stock_reserved=False)
            .prefetch_related("items")
            .order_by("pk")
        )
        for order in orders:
            items = list(order.items.all())
            Product.objects.select_for_update().filter(
                pk__in=sorted({i.product_id for i in items})
            ).order_by("pk").count()
            for item in items:
                Product.objects.filter(pk=item.product_id).update(reserved=F("reserved") + item.quantity)
            order.stock_reserved = True
            order.save(update_fields=["stock_reserved"])
            reserved_orders += 1

        for product in Product.objects.filter(reserved__gt=F("stock")):
            oversold += 1
            self.stderr.write(
                f"هشدار: محصول #{product.pk} «{product.name}» بیشتر از موجودی رزرو دارد "
                f"(موجودی {product.stock}، رزرو {product.reserved}). موجودی را اصلاح کن."
            )

        for order in Order.objects.filter(status_logs__isnull=True):
            log = OrderStatusLog.objects.create(
                order=order,
                from_status="",
                to_status=order.status,
                actor_type=OrderStatusLog.ActorType.SYSTEM,
                note="ثبت اولیه (قبل از فعال‌شدن تاریخچه)",
            )
            OrderStatusLog.objects.filter(pk=log.pk).update(created_at=order.created_at)
            seeded += 1

        self.stdout.write(
            f"سفارش‌های رزروشده: {reserved_orders} | محصولات دارای رزرو بیشتر از موجودی: {oversold} | "
            f"تاریخچه‌ی اولیه: {seeded}"
        )
