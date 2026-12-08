# chat/tasks.py
from celery import shared_task

from . import push


@shared_task(name="chat.send_push_notification", ignore_result=True)
def send_push_notification(message_id):
    push.notify_message(message_id)
