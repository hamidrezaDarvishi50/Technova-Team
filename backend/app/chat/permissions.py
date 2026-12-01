# chat/permissions.py

from accounts.models import Customer, User
from rest_framework.permissions import BasePermission

CHAT_SECTION = "chat"


class IsChatActor(BasePermission):
    """مشتری فعال، یا کارمند فعال دارای chat.view."""

    def has_permission(self, request, view):
        user = request.user
        if isinstance(user, Customer):
            return user.is_active
        if isinstance(user, User):
            return user.is_active and user.has_permission(CHAT_SECTION, "view")
        return False


class IsChatStaff(BasePermission):
    """فقط کارمند دارای chat.view (مثلاً لیست کارمندان و شروع چت مستقیم)."""

    def has_permission(self, request, view):
        user = request.user
        return (
            isinstance(user, User)
            and user.is_active
            and user.has_permission(CHAT_SECTION, "view")
        )


def can_send(user) -> bool:
    """مشتری همیشه (در گفتگوی خودش)؛ کارمند فقط با chat.create."""
    if isinstance(user, Customer):
        return user.is_active
    return isinstance(user, User) and user.has_permission(CHAT_SECTION, "create")
