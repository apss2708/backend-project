from celery import Celery

from app.core.config import settings

celery_app = Celery(
    "tasks",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    result_expires=86400,
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    # acks_late: ack only after the task finishes, so a crashed worker's task
    # is redelivered instead of lost. worker_lost tasks are also requeued.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    task_acks_on_failure_or_timeout=False,
    # Generous ceilings for large jobs with many sequential LLM batches;
    # tune per deployment.
    task_soft_time_limit=1800,
    task_time_limit=2100,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
    # Queues: pipeline work on "transactions", permanently failed jobs are
    # dead-lettered to "dlq" (consume with a dedicated `-Q dlq` worker).
    task_default_queue="transactions",
    task_routes={
        "app.tasks.worker.dead_letter": {"queue": "dlq"},
        "app.tasks.worker.*": {"queue": "transactions"},
    },
    beat_schedule={
        "purge-expired-data-daily": {
            "task": "app.tasks.worker.purge_expired_data_task",
            "schedule": 86400.0,
        },
    },
)
