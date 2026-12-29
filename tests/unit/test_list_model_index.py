"""Инварианты хеш-индекса часто обновляемых QML-моделей."""

from __future__ import annotations

from mediadl.ui.models.list_models import DictListModel


def _model() -> DictListModel:
    return DictListModel(["id", "title"], primary_key="id")


def test_primary_index_tracks_all_structural_operations(qapp) -> None:
    model = _model()
    model.reset([
        {"id": "a", "title": "A"},
        {"id": "c", "title": "C"},
    ])
    model.insert(1, {"id": "b", "title": "B"})

    assert [model.index_of("id", key) for key in ("a", "b", "c")] == [0, 1, 2]

    assert model.remove_at(0)
    assert model.index_of("id", "a") == -1
    assert [model.index_of("id", key) for key in ("b", "c")] == [0, 1]

    model.update_at(0, {"id": "renamed"})
    assert model.index_of("id", "b") == -1
    assert model.index_of("id", "renamed") == 0

    model.append({"id": "tail", "title": "Tail"})
    assert model.index_of("id", "tail") == 2

    model.clear()
    assert model.index_of("id", "tail") == -1


def test_non_primary_lookup_keeps_compatible_linear_search(qapp) -> None:
    model = _model()
    model.reset([
        {"id": "a", "title": "same"},
        {"id": "b", "title": "same"},
    ])

    assert model.index_of("title", "same") == 0
    assert model.index_of("id", ["unhashable"]) == -1
