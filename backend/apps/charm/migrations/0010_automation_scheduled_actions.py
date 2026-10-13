"""Store registered server actions on existing durable automations."""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("charm", "0009_integrationentity_entitystate_automation_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="automation",
            name="actions",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="automationevent",
            name="command",
            field=models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                       related_name="automation_event", to="charm.devicecommand"),
        ),
        migrations.AddField(
            model_name="automationevent",
            name="pending",
            field=models.BooleanField(default=False),
        ),
    ]
