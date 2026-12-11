"""Карточные строки (сбор с карты, PR #249) по умолчанию не идут в обучение.

У них нет ремонта, мебели, санузла и т.п.; пока нет сравнения по гейту,
обучение и выборка гейта — только по детальным строкам.
KRISHA_TRAIN_CARD_ROWS=1 возвращает их для сравнительного прогона.
"""

import json

import pandas as pd

from krisha.train import _drop_card_rows


def _frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "id": [1, 2, 3, 4],
            "raw_params": [
                json.dumps({"Состояние": "евроремонт"}),
                json.dumps({"_source": "card"}),
                None,
                "{битый json",
            ],
        }
    )


def test_card_rows_dropped_by_default(monkeypatch):
    monkeypatch.delenv("KRISHA_TRAIN_CARD_ROWS", raising=False)
    assert _drop_card_rows(_frame())["id"].tolist() == [1, 3, 4]


def test_card_rows_kept_with_env(monkeypatch):
    monkeypatch.setenv("KRISHA_TRAIN_CARD_ROWS", "1")
    assert _drop_card_rows(_frame())["id"].tolist() == [1, 2, 3, 4]
