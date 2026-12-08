# chat/urls.py

from django.urls import path

from . import views

urlpatterns = [
    path("conversations/", views.ConversationListView.as_view(), name="chat-conversations"),
    path("conversations/<int:pk>/", views.ConversationDetailView.as_view(), name="chat-conversation"),
    path("conversations/<int:pk>/messages/", views.MessageListCreateView.as_view(), name="chat-messages"),
    path("conversations/<int:pk>/read/", views.ConversationReadView.as_view(), name="chat-read"),
    path("messages/<int:pk>/", views.MessageDetailView.as_view(), name="chat-message"),
    path("attachments/<int:pk>/", views.AttachmentDownloadView.as_view(), name="chat-attachment"),
    path("direct/", views.DirectCreateView.as_view(), name="chat-direct"),
    path("staff/", views.StaffListView.as_view(), name="chat-staff"),
    path("push/public-key/", views.PushPublicKeyView.as_view(), name="chat-push-key"),
    path("push/subscribe/", views.PushSubscribeView.as_view(), name="chat-push-subscribe"),
    path("push/unsubscribe/", views.PushUnsubscribeView.as_view(), name="chat-push-unsubscribe"),
    path("ws-ticket/", views.WsTicketView.as_view(), name="chat-ws-ticket"),
    path("unread-count/", views.UnreadCountView.as_view(), name="chat-unread"),
]
