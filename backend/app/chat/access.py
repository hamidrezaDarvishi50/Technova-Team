# chat/access.py
# بررسی دسترسی به گفتگو. این‌جا هیچ استثنایی برای ادمین نیست: گفتگوی direct فقط برای دو عضوش.

from accounts.models import Customer
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import NotFound

from .models import Conversation


def has_access(actor, conversation) -> bool:
    if isinstance(actor, Customer):
        return conversation.type == Conversation.Type.SUPPORT and conversation.customer_id == actor.id
    if conversation.type == Conversation.Type.SUPPORT:
        return True  # دسترسی chat.view قبلاً در permission class چک شده است
    return conversation.members.filter(user=actor).exists()


def get_conversation(actor, pk, queryset=None) -> Conversation:
    """گفتگو را می‌آورد؛ اگر وجود نداشته باشد یا دسترسی نباشد 404 (وجودش فاش نمی‌شود)."""
    conversation = get_object_or_404(queryset or Conversation.objects.all(), pk=pk)
    if not has_access(actor, conversation):
        raise NotFound()
    return conversation


def is_sender(actor, message) -> bool:
    if isinstance(actor, Customer):
        return message.sender_customer_id == actor.id
    return message.sender_user_id == actor.id
