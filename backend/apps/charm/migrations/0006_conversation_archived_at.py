from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("charm", "0005_voicesession")]

    operations = [
        migrations.AddField(
            model_name="conversation",
            name="archived_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
