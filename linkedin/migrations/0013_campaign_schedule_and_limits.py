"""Per-campaign message caps, batched send window, and new daily defaults."""
from django.db import migrations, models


OLD_DAILY_CONNECTS = 20
NEW_DAILY_CONNECTS = 25
OLD_WEEKLY_CONNECTS = 100
NEW_WEEKLY_CONNECTS = 175
OLD_FOLLOW_UPS = 25
NEW_FOLLOW_UPS = 120


def forwards(apps, schema_editor):
    LinkedInProfile = apps.get_model("linkedin", "LinkedInProfile")
    Campaign = apps.get_model("linkedin", "Campaign")

    LinkedInProfile.objects.filter(
        connect_daily_limit=OLD_DAILY_CONNECTS,
    ).update(connect_daily_limit=NEW_DAILY_CONNECTS)
    LinkedInProfile.objects.filter(
        connect_weekly_limit=OLD_WEEKLY_CONNECTS,
    ).update(connect_weekly_limit=NEW_WEEKLY_CONNECTS)
    LinkedInProfile.objects.filter(
        follow_up_daily_limit=OLD_FOLLOW_UPS,
    ).update(follow_up_daily_limit=NEW_FOLLOW_UPS)

    Campaign.objects.filter(name="Follower Nudge").update(
        daily_message_limit=30,
        send_window="message_hour",
    )


def backwards(apps, schema_editor):
    LinkedInProfile = apps.get_model("linkedin", "LinkedInProfile")
    Campaign = apps.get_model("linkedin", "Campaign")

    LinkedInProfile.objects.filter(
        connect_daily_limit=NEW_DAILY_CONNECTS,
    ).update(connect_daily_limit=OLD_DAILY_CONNECTS)
    LinkedInProfile.objects.filter(
        connect_weekly_limit=NEW_WEEKLY_CONNECTS,
    ).update(connect_weekly_limit=OLD_WEEKLY_CONNECTS)
    LinkedInProfile.objects.filter(
        follow_up_daily_limit=NEW_FOLLOW_UPS,
    ).update(follow_up_daily_limit=OLD_FOLLOW_UPS)
    Campaign.objects.filter(name="Follower Nudge").update(
        daily_message_limit=None,
        send_window="any",
    )


class Migration(migrations.Migration):

    dependencies = [
        ("linkedin", "0012_backfill_sequence_campaigns"),
    ]

    operations = [
        migrations.AddField(
            model_name="campaign",
            name="daily_message_limit",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="campaign",
            name="send_window",
            field=models.CharField(
                choices=[
                    ("any", "Any time"),
                    ("message_hour", "Last hour"),
                ],
                default="any",
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="linkedinprofile",
            name="connect_daily_limit",
            field=models.PositiveIntegerField(default=25),
        ),
        migrations.AlterField(
            model_name="linkedinprofile",
            name="connect_weekly_limit",
            field=models.PositiveIntegerField(default=175),
        ),
        migrations.AlterField(
            model_name="linkedinprofile",
            name="follow_up_daily_limit",
            field=models.PositiveIntegerField(default=120),
        ),
        migrations.RunPython(forwards, backwards),
    ]
