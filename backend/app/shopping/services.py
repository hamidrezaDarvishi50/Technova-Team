# services.py اپ shopping: منطق کسب‌وکار (محاسبه، ثبت سفارش، رزرو موجودی، تغییر وضعیت، تاریخچه)
#
# موجودی:
#   stock     = موجودی فیزیکی (ادمین تعیین می‌کند؛ فقط موقع completed کم می‌شود)
#   reserved  = مجموع تعداد کالاهای سفارش‌های فعال (pending / paid / shipped)
#   قابل خرید = stock - reserved   (Product.available_stock)
#
# چرخه‌ی رزرو: ثبت سفارش ← رزرو | لغو یا انقضا ← آزاد شدن | completed ← کم شدن از stock + آزاد شدن رزرو
# Order.stock_reserved نشان می‌دهد این سفارش الان رزرو دارد (آزاد/کم کردن دوباره‌ی همان سفارش ممکن نیست).

from accounts.models import Customer
from finance.models import DiscountCode  # اگر اسم اپ تخفیف فرق دارد عوض کن
from django.db import transaction
from django.db.models import F
from django.db.models.functions import Greatest
from django.shortcuts import get_object_or_404
from django.utils import timezone
from products.models import Product
from rest_framework.exceptions import ValidationError

from .models import Cart, Order, OrderItem, OrderStatusLog, ShopSettings

S = Order.Status

# وضعیت‌های مجاز بعدی برای هر وضعیت
ALLOWED_TRANSITIONS = {
    S.PENDING.value: {S.PAID.value, S.CANCELLED.value},
    S.PAID.value: {S.SHIPPED.value, S.CANCELLED.value},
    S.SHIPPED.value: {S.COMPLETED.value},
    S.COMPLETED.value: set(),
    S.CANCELLED.value: set(),
}

EXPIRED_NOTE = "لغو خودکار: مهلت پرداخت تمام شد."


# --------------------------------------------------------------------------
# تاریخچه‌ی وضعیت
# --------------------------------------------------------------------------
def _actor_info(actor):
    """(actor_type, actor_id, actor_name). actor=None یعنی سیستم (مثلاً تسک Celery)."""
    if actor is None:
        return OrderStatusLog.ActorType.SYSTEM, None, ""
    if isinstance(actor, Customer):
        kind = OrderStatusLog.ActorType.CUSTOMER
    else:
        kind = OrderStatusLog.ActorType.STAFF
    name = (
        getattr(actor, "full_name", "")
        or getattr(actor, "username", "")
        or getattr(actor, "phone", "")
        or ""
    )
    return kind, actor.pk, str(name)[:100]


def _log(order: Order, from_status: str, to_status: str, actor=None, note: str = "") -> None:
    kind, actor_id, actor_name = _actor_info(actor)
    OrderStatusLog.objects.create(
        order=order,
        from_status=from_status,
        to_status=to_status,
        actor_type=kind,
        actor_id=actor_id,
        actor_name=actor_name,
        note=note[:255],
    )


# --------------------------------------------------------------------------
# سبد خرید
# --------------------------------------------------------------------------
def get_cart(customer) -> Cart:
    Cart.objects.get_or_create(customer=customer)
    return Cart.objects.prefetch_related("items__product").get(customer=customer)


# --------------------------------------------------------------------------
# محاسبه‌ی مبلغ‌ها
# --------------------------------------------------------------------------
def find_discount_code(raw):
    code = (raw or "").strip()
    if not code:
        return None

    discount = DiscountCode.objects.filter(code__iexact=code).first()
    if discount is None:
        raise ValidationError({"discount_code": "کد تخفیف معتبر نیست."})
    if discount.expires_at <= timezone.now():
        raise ValidationError({"discount_code": "کد تخفیف منقضی شده است."})
    if discount.used_count >= discount.quantity:
        raise ValidationError({"discount_code": "ظرفیت استفاده از این کد تمام شده است."})
    return discount


def compute_discount_amount(discount, items_price: int) -> int:
    if discount is None:
        return 0
    if discount.type == DiscountCode.DiscountType.PERCENTAGE:
        amount = items_price * discount.amount // 100
    else:
        amount = discount.amount
    return min(amount, items_price)  # تخفیف از مبلغ کالاها بیشتر نشود


def validate_cart(cart: Cart):
    items = list(cart.items.all())
    if not items:
        raise ValidationError({"cart": "سبد خرید خالی است."})

    problems = [
        f"«{item.product.name}» (موجودی: {item.product.available_stock})"
        for item in items
        if item.quantity > item.product.available_stock
    ]
    if problems:
        raise ValidationError({"cart": "موجودی کافی نیست: " + "، ".join(problems)})
    return items


def calculate_totals(cart: Cart, code_raw=None) -> dict:
    items = validate_cart(cart)
    items_price = sum(item.line_total for item in items)
    discount = find_discount_code(code_raw)
    discount_amount = compute_discount_amount(discount, items_price)
    shipping_price = ShopSettings.load().shipping_price

    return {
        "items": items,
        "discount": discount,
        "items_price": items_price,
        "discount_amount": discount_amount,
        "shipping_price": shipping_price,
        "total_price": items_price - discount_amount + shipping_price,
    }


# --------------------------------------------------------------------------
# رزرو / آزادسازی موجودی (فقط داخل transaction.atomic صدا زده شود)
# --------------------------------------------------------------------------
def _lock_products(product_ids) -> dict:
    # قفل به ترتیب id تا بین دو درخواست هم‌زمان deadlock پیش نیاید
    return {
        p.pk: p
        for p in Product.objects.select_for_update()
        .filter(pk__in=sorted(set(product_ids)))
        .order_by("pk")
    }


def _reserve_stock(items) -> None:
    """items: آیتم‌های سبد. روی داده‌ی قفل‌شده دوباره چک می‌کند (جلوی دو خریدار هم‌زمان آخرین کالا)."""
    locked = _lock_products([item.product_id for item in items])
    problems = [
        f"«{locked[item.product_id].name}» (موجودی: {locked[item.product_id].available_stock})"
        for item in items
        if item.quantity > locked[item.product_id].available_stock
    ]
    if problems:
        raise ValidationError({"cart": "موجودی کافی نیست: " + "، ".join(problems)})
    for item in items:
        Product.objects.filter(pk=item.product_id).update(reserved=F("reserved") + item.quantity)


def _release_stock(order: Order) -> None:
    if not order.stock_reserved:
        return
    items = list(order.items.all())
    _lock_products([item.product_id for item in items])
    for item in items:
        Product.objects.filter(pk=item.product_id).update(
            reserved=Greatest(F("reserved") - item.quantity, 0)
        )
    order.stock_reserved = False


# --------------------------------------------------------------------------
# ثبت سفارش
# --------------------------------------------------------------------------
@transaction.atomic
def create_order(customer, address, code_raw=None) -> Order:
    cart = get_cart(customer)
    totals = calculate_totals(cart, code_raw)
    discount = totals["discount"]

    _reserve_stock(totals["items"])  # اگر کافی نباشد ValidationError و کل تراکنش برمی‌گردد

    if discount is not None:
        # رزرو ظرفیت کد به‌صورت اتمیک (در درخواست‌های هم‌زمان بیشتر از ظرفیت مصرف نشود)
        reserved = DiscountCode.objects.filter(
            pk=discount.pk, used_count__lt=F("quantity")
        ).update(used_count=F("used_count") + 1)
        if not reserved:
            raise ValidationError({"discount_code": "ظرفیت استفاده از این کد تمام شده است."})

    order = Order.objects.create(
        customer=customer,
        address=address,
        shipping_address=address.address,
        shipping_postal_code=address.postal_code,
        discount_code=discount,
        discount_amount=totals["discount_amount"],
        shipping_price=totals["shipping_price"],
        items_price=totals["items_price"],
        total_price=totals["total_price"],
        stock_reserved=True,
    )
    OrderItem.objects.bulk_create(
        [
            OrderItem(
                order=order,
                product=item.product,
                product_name=item.product.name,
                quantity=item.quantity,
                unit_price=item.unit_price,
            )
            for item in totals["items"]
        ]
    )
    cart.items.all().delete()
    _log(order, "", S.PENDING.value, customer, "ثبت سفارش")
    return order


# --------------------------------------------------------------------------
# لغو و تغییر وضعیت
# --------------------------------------------------------------------------
def _cancel(order: Order, actor=None, note: str = "") -> Order:
    previous = order.status
    if order.discount_code_id:
        # ظرفیت کد تخفیف برگردد
        DiscountCode.objects.filter(
            pk=order.discount_code_id, used_count__gt=0
        ).update(used_count=F("used_count") - 1)
    _release_stock(order)  # رزرو آزاد می‌شود و stock_reserved=False

    order.status = S.CANCELLED.value
    order.cancelled_at = timezone.now()
    order.save(update_fields=["status", "cancelled_at", "stock_reserved", "updated_at"])
    _log(order, previous, S.CANCELLED.value, actor, note)
    return order


def _deduct_stock(order: Order) -> None:
    """کم کردن موجودی و افزودن به فروش، فقط موقع completed (و آزاد شدن رزروِ همین سفارش)."""
    items = list(order.items.all())
    locked = _lock_products([item.product_id for item in items])
    for item in items:
        product = locked[item.product_id]
        if product.stock < item.quantity:
            raise ValidationError(
                {
                    "status": (
                        f"موجودی «{product.name}» کافی نیست "
                        f"(موجودی: {product.stock}، سفارش: {item.quantity})."
                    )
                }
            )

    for item in items:
        updates = {
            "stock": F("stock") - item.quantity,
            "sold_count": F("sold_count") + item.quantity,
        }
        if order.stock_reserved:
            updates["reserved"] = Greatest(F("reserved") - item.quantity, 0)
        Product.objects.filter(pk=item.product_id).update(**updates)
    order.stock_reserved = False


@transaction.atomic
def customer_cancel(order_id: int, customer) -> Order:
    order = get_object_or_404(
        Order.objects.select_for_update().filter(customer=customer), pk=order_id
    )
    if order.status != S.PENDING.value:
        raise ValidationError({"status": "فقط سفارش‌های در انتظار پرداخت قابل لغو هستند."})
    return _cancel(order, customer, "لغو توسط مشتری")


@transaction.atomic
def expire_order(order_id: int) -> bool:
    """سفارش pending را لغو می‌کند؛ اگر در این فاصله وضعیتش عوض شده باشد کاری نمی‌کند."""
    order = Order.objects.select_for_update().filter(
        pk=order_id, status=S.PENDING.value
    ).first()
    if order is None:
        return False
    _cancel(order, None, EXPIRED_NOTE)  # رزرو و ظرفیت کد تخفیف هم برمی‌گردد
    return True


@transaction.atomic
def change_status(order_id: int, new_status: str, actor=None) -> Order:
    """actor: کارمندی که تغییر را انجام می‌دهد (برای تاریخچه)؛ None یعنی سیستم."""
    order = get_object_or_404(Order.objects.select_for_update(), pk=order_id)

    if new_status == order.status:
        return order
    if new_status not in ALLOWED_TRANSITIONS[order.status]:
        raise ValidationError(
            {"status": f"تغییر وضعیت از «{order.status}» به «{new_status}» مجاز نیست."}
        )

    if new_status == S.CANCELLED.value:
        return _cancel(order, actor)
    previous = order.status
    if new_status == S.PAID.value:
        order.paid_at = timezone.now()
    elif new_status == S.COMPLETED.value:
        _deduct_stock(order)

    order.status = new_status
    order.save(update_fields=["status", "paid_at", "stock_reserved", "updated_at"])
    _log(order, previous, new_status, actor)
    return order
