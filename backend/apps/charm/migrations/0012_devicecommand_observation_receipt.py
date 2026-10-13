from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("charm", "0011_automationevent_notification_scheduled_at_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="devicecommand",
            name="started_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="devicecommand",
            name="observed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="devicecommand",
            name="observed_value",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
    ]
