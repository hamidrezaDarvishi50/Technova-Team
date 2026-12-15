# چت هم برای کارمند (User) و هم برای مشتری (Customer) است؛ نوع توکن از claim «actor» خوانده می‌شود.

from accounts.authentication import UserJWTAuthentication
from accounts.models import Customer
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken

ACTOR_USER = "user"
ACTOR_CUSTOMER = "customer"


class ChatJWTAuthentication(JWTAuthentication):
    def get_user(self, validated_token):
        actor = validated_token.get("actor")
        if actor == ACTOR_USER:
            return UserJWTAuthentication().get_user(validated_token)
        if actor != ACTOR_CUSTOMER:
            raise InvalidToken("نوع توکن نامعتبر است.")

        # توکن مشتری در accounts.authentication.tokens_for_customer با claim «customer_id» ساخته می‌شود
        customer_id = validated_token.get("customer_id")
        if customer_id is None:
            raise InvalidToken("توکن شناسه‌ی مشتری ندارد.")
        customer = Customer.objects.filter(pk=customer_id).first()
        if customer is None:
            raise AuthenticationFailed("کاربر یافت نشد.", code="user_not_found")
        if not customer.is_active:
            raise AuthenticationFailed("حساب کاربری غیرفعال است.", code="user_inactive")
        return customer