"""Add ``Campaign.kind`` / ``Campaign.sequence_file`` and the ``send_intro`` task."""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("linkedin", "0010_linkedinprofile_connect_window_anchor"),
    ]

    operations = [
        migrations.AddField(
            model_name="campaign",
            name="kind",
            field=models.CharField(
                choices=[
                    ("discovery", "Discovery"),
                    ("sequence", "Sequence"),
                ],
                default="discovery",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="campaign",
            name="sequence_file",
            field=models.CharField(blank=True, default="", max_length=200),
        ),
        migrations.AlterField(
            model_name="task",
            name="task_type",
            field=models.CharField(
                choices=[
                    ("connect", "Connect"),
                    ("check_pending", "Check Pending"),
                    ("follow_up", "Follow Up"),
                    ("send_intro", "Send Intro"),
                    ("catchup_scan", "Catchup Scan"),
                    ("send_catchup", "Send Catchup"),
                ],
                max_length=20,
            ),
        ),
    ]