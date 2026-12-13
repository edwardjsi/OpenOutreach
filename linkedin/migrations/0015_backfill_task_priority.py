# Backfill task priorities so rows created before the priority column take the
# same daily order as new rows.
from django.db import migrations

PRIORITIES = {
    "catchup_scan": 50,
    "send_catchup": 40,
    "connect": 30,
    "check_pending": 20,
    "send_intro": 10,
    "follow_up": 10,
}


def backfill(apps, schema_editor):
    Task = apps.get_model("linkedin", "Task")
    for task_type, priority in PRIORITIES.items():
        Task.objects.filter(task_type=task_type).update(priority=priority)


def reset(apps, schema_editor):
    Task = apps.get_model("linkedin", "Task")
    Task.objects.update(priority=10)


class Migration(migrations.Migration):

    dependencies = [
        ("linkedin", "0014_task_priority"),
    ]

    operations = [
        migrations.RunPython(backfill, reset),
    ]
