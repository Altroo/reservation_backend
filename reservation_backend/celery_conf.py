from __future__ import absolute_import, unicode_literals

from os import environ

from celery import Celery
from celery.schedules import crontab
from django.conf import settings

environ.setdefault("DJANGO_SETTINGS_MODULE", "reservation_backend.settings")

app = Celery("reservation_backend", broker=settings.CELERY_BROKER_URL)
app.config_from_object("django.conf:settings", namespace="CELERY")
app.conf.update(timezone=settings.TIME_ZONE)
app.conf.setdefault("worker_cancel_long_running_tasks_on_connection_loss", True)
app.conf.task_serializer = "json"
app.conf.result_serializer = "json"
app.conf.accept_content = ["json"]
app.autodiscover_tasks(
    packages=[
        "account.tasks",
        "ai_assistant.tasks",
        "reservation.tasks",
        "notification.tasks",
    ]
)

app.conf.beat_schedule = {
    "prepare-pending-pdf-translations": {
        "task": "ai_assistant.translate_pending_pdf_texts", "schedule": 60.0,
    },
    "check-reservation-reminders-every-minute": {
        "task": "notification.tasks.check_reservation_reminders",
        "schedule": crontab(),  # every minute
    },
}
