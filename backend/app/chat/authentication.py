# chat/authentication.py
# چت هم برای کارمند (User) و هم برای مشتری (Customer) است؛ نوع توکن از claim «actor» خوانده می‌شود.

from accounts.authentication import UserJWTAuthentication
from accounts.models import Customer
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken
from rest_framework_simplejwt.settings import api_settings

ACTOR_USER = "user"
ACTOR_CUSTOMER = "customer"


class ChatJWTAuthentication(JWTAuthentication):
    def get_user(self, validated_token):
        actor = validated_token.get("actor")
        if actor == ACTOR_USER:
            return UserJWTAuthentication().get_user(validated_token)
        if actor != ACTOR_CUSTOMER:
            raise InvalidToken("نوع توکن نامعتبر است.")

        try:
            customer_id = validated_token[api_settings.USER_ID_CLAIM]
        except KeyError:
            raise InvalidToken("توکن شناسه‌ی کاربر ندارد.")
        customer = Customer.objects.filter(**{api_settings.USER_ID_FIELD: customer_id}).first()
        if customer is None:
            raise AuthenticationFailed("کاربر یافت نشد.", code="user_not_found")
        if not customer.is_active:
            raise AuthenticationFailed("حساب کاربری غیرفعال است.", code="user_inactive")
        return customer
