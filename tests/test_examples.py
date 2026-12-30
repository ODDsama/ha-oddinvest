"""Приклади називають лише ті сутності, які Home Assistant справді створює.

Скопійована автоматизація з чужим entity_id не дає помилки — вона мовчки не
спрацьовує ніколи. Так і було: у прикладах стояли українські назви латиницею.
"""

import json
import pathlib
import re

ROOT = pathlib.Path(__file__).parents[1]
PKG = ROOT / "custom_components" / "oddinvest"
PLATFORMS = ("sensor", "binary_sensor", "calendar", "button", "number", "date")


def created() -> set[str]:
    """entity_id, які HA створює для запису: «ODD Invest» + англійська назва.

    Рідною мовою HA складає entity_id лише для мов з латиницею
    (languages.NATIVE_ENTITY_IDS), решті, з українською включно, бере
    англійський переклад. Ключі — з коду платформ, а не з перекладу: назва
    без сутності сутності не створює.
    """
    names = json.loads((PKG / "translations" / "en.json").read_text(encoding="utf-8"))["entity"]
    ids = set()
    for platform in PLATFORMS:
        code = (PKG / f"{platform}.py").read_text(encoding="utf-8")
        for key in re.findall(r'translation_key ?= ?"(\w+)"', code):
            name = f"ODD Invest {names[platform][key]['name']}".lower()
            ids.add(f"{platform}.{re.sub('[^a-z0-9]+', '_', name)}")
    return ids


def named() -> dict[str, set[str]]:
    """entity_id інтеграції, названі у файлах, які людина копіює до себе."""
    files = [ROOT / "README.md", *ROOT.glob("examples/*.yaml"), *ROOT.glob("blueprints/**/*.yaml")]
    pattern = re.compile(r"\b[a-z_]+\.odd_invest_[a-z0-9_]+")
    return {
        f.relative_to(ROOT).as_posix(): set(pattern.findall(f.read_text(encoding="utf-8")))
        for f in files
    }


def test_examples_name_existing_entities():
    ids, files = created(), named()
    # Сам пошук щось знаходить: інакше порожній перелік пройшов би завжди.
    assert files["README.md"] and files["examples/dashboard.yaml"]
    assert {f: found - ids for f, found in files.items() if found - ids} == {}
