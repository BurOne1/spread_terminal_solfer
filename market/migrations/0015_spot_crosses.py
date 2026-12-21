"""Пары на общих ногах уже настроенных CRSISPOT и SIEUSPOT."""
from django.db import migrations


def register_pairs(apps, schema_editor):
    pairs = apps.get_model("market", "Pair").objects.using(schema_editor.connection.alias)
    fronts = {pair.code: pair for pair in pairs.filter(code__in=("CRSISPOT", "SIEUSPOT"))}
    if len(fronts) < 2:
        # На новой установке все шесть пар создаёт add_extra_spreads.
        return
    specs = (
        ("CREUSPOT", "CR × USDCNY × EURUSD − Eu", "", "Eu", "USDCNY", "SIEUSPOT"),
        ("CRSISPOT2", "CR × USDCNY − Si (секонд)", "CRSISPOT", "Si", "USDCNY", "CRSISPOT"),
        ("SIEUSPOT2", "Si × EURUSD − Eu (секонд)", "SIEUSPOT", "Eu", "EURUSD", "SIEUSPOT"),
        ("CREUSPOT2", "CR × USDCNY × EURUSD − Eu (секонд)", "CREUSPOT", "Eu", "USDCNY", "SIEUSPOT"),
    )
    for code, title, base, root, ticker, template in specs:
        source = fronts[template]
        pairs.get_or_create(code=code, defaults={
            "title": title, "base": base, "future_root": root, "spot_code": ticker,
            "foreign_source": "SPOTFX", "venue": "finam", "lot": 1,
            "viewer": source.viewer,
            **{field: {"signed": True, "values": []}
               for field in ("long_levels", "short_levels", "long_tp", "short_tp")},
        })


class Migration(migrations.Migration):
    dependencies = [("market", "0014_pair_code_length")]
    operations = [migrations.RunPython(register_pairs)]
