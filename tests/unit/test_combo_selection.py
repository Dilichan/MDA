"""Строка выпадающего списка по значению выбирается одной функцией.

Две страницы держали свои JS-циклы по модели с тем же смыслом и уже
расходились в том, что делать при промахе. Логика в разметке не
тестируется — поэтому её должно быть одно место, а не два.
"""

from __future__ import annotations

from pathlib import Path

QML = Path(__file__).resolve().parents[2] / "src" / "mediadl" / "ui" / "qml"


def test_the_component_owns_the_lookup():
    combo = (QML / "components" / "AppComboBox.qml").read_text(encoding="utf-8")

    assert "function indexOf(value)" in combo
    assert "valueAt(i) === value" in combo


def test_pages_do_not_search_the_model_themselves():
    """Ключевое требование: ни одного своего цикла по модели на страницах."""
    converter = (QML / "pages" / "ConverterPage.qml").read_text(encoding="utf-8")
    home = (QML / "pages" / "HomePage.qml").read_text(encoding="utf-8")

    assert "function optionIndex" not in converter
    assert "indexOf(converterController.outputFormat)" in converter
    assert "model[i].value === wanted" not in home
    assert "currentIndex = indexOf(wanted)" in home


def test_every_app_combo_uses_index_of():
    """Ключевое требование: ни одного «indexOfValue» на AppComboBox — промах решает компонент.

    Семь мест писали Math.max(0, indexOfValue(x)), девять — голый
    indexOfValue: у второй группы поле оставалось пустым, если значения
    из настроек в списке больше нет.
    """
    for path in QML.rglob("*.qml"):
        if path.name == "AppComboBox.qml":
            continue
        source = path.read_text(encoding="utf-8")
        assert "Math.max(0, indexOfValue" not in source, path.name
    assert "indexOfValue(" not in (QML / "pages" / "SettingsPage.qml").read_text(encoding="utf-8")
