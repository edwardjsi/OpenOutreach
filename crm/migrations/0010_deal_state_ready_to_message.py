"""Add the ``Ready to Message`` state used by sequence campaigns."""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("crm", "0009_outcome"),
    ]

    operations = [
        migrations.AlterField(
            model_name="deal",
            name="state",
            field=models.CharField(
                choices=[
                    ("Qualified", "Qualified"),
                    ("Ready to Connect", "Ready to Connect"),
                    ("Ready to Message", "Ready to Message"),
                    ("Pending", "Pending"),
                    ("Connected", "Connected"),
                    ("Completed", "Completed"),
                    ("Failed", "Failed"),
                ],
                default="Qualified",
                max_length=20,
            ),
        ),
    ]