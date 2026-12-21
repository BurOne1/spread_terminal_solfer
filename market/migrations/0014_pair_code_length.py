from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("market", "0013_fx_pair_titles")]
    operations = [
        migrations.AlterField(
            model_name="pair", name="code", field=models.CharField(max_length=16, unique=True),
        ),
    ]
