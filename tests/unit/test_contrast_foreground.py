"""Подпись на залитой кнопке читается при любом акценте.

Акцент выбирает пользователь, а темы две. Пока цвет подписи был прибит
к белому (`accentForeground`), на светлом акценте кнопка превращалась в
белое пятно: фон светлый, текст белый, глиф белый. У меток `Badge` это
уже лечили расчётом контраста — здесь то же самое для всего остального,
что заливается акцентом.

Проверяется разметка, а не картинка: расчёт живёт в `Theme.qml`, а места,
где его забыли позвать, ищутся по тексту — их легко потерять при правках.
"""

from __future__ import annotations

import re

import pytest

from mediadl.utils.paths import qml_root

# Где подпись или глиф лежит поверх залитого акцентом фона.
FILLED_BY_ACCENT = (
    "components/AppButton.qml",
    "components/AppCheckBox.qml",
    "components/AppSwitch.qml",
    "components/SegmentedControl.qml",
    # Знак приложения: плашка залита акцентом, значок лежит поверх. Был в
    # `Main.qml`, пока не переехал в общий компонент — окну ожидания нужен
    # тот же знак.
    "components/BrandMark.qml",
)


def source(name: str) -> str:
    return (qml_root() / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", FILLED_BY_ACCENT)
def test_no_fixed_white_on_filled_surfaces(name: str):
    """Ключевое требование: цвет подписи считается, а не назначается белым."""
    assert "Theme.accentForeground" not in source(name), (
        f"{name} снова красит подпись фиксированным белым. На светлом "
        "акценте её не видно — берите Theme.contrastForeground(фон)."
    )


@pytest.mark.parametrize("name", FILLED_BY_ACCENT)
def test_contrast_is_asked_for_the_actual_background(name: str):
    """Контраст без аргумента-фона бессмыслен: считать не от чего."""
    calls = re.findall(r"Theme\.contrastForeground\(([^)]*)\)", source(name))

    assert calls, f"{name} не считает контраст ни разу"
    assert all(argument.strip() for argument in calls), (
        f"{name} зовёт contrastForeground без фона"
    )


class TestTheCalculationItself:
    """Сам расчёт живёт в Theme.qml и обязан остаться на месте."""

    def test_theme_provides_the_function(self):
        text = (qml_root() / "themes" / "Theme.qml").read_text(encoding="utf-8")

        assert "function contrastForeground(" in text
        assert "relativeLuminance" in text, "контраст считается по яркости WCAG"

    def test_navigation_uses_accent_text_on_its_soft_background(self):
        """У активного пункта меню фон полупрозрачный — там белый не годится.

        Контраст по полупрозрачному цвету считать нечестно: под ним ещё
        поверхность. Поэтому там просто акцентный текст, как у кнопки
        варианта «subtle».
        """
        text = source("components/NavItem.qml")

        assert "control.active ? Theme.accent :" in text
