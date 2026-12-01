from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("zerver", "0849_activity_webhook_delivery"),
    ]

    operations = [
        migrations.AlterField(
            model_name="tasknotification",
            name="kind",
            field=models.CharField(
                choices=[("mention", "mention"), ("assigned", "assigned"), ("review", "review")],
                max_length=20,
            ),
        ),
        migrations.RemoveConstraint(
            model_name="tasknotification",
            name="task_notification_kind_valid",
        ),
        migrations.AddConstraint(
            model_name="tasknotification",
            constraint=models.CheckConstraint(
                condition=models.Q(("kind__in", ["mention", "assigned", "review"])),
                name="task_notification_kind_valid",
            ),
        ),
    ]
