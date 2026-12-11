"""Вердикты алертов вне базы (2026-12): экспорт окна и идемпотентный импорт."""

import json

from krisha import predictions_delta
from krisha.db import get_conn, init_db, log_prediction


def _count(db) -> int:
    with get_conn(db) as conn:
        return conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]


def test_export_then_import_into_other_db_is_idempotent(tmp_path, monkeypatch):
    from krisha import prediction_log

    monkeypatch.setattr(prediction_log, "record", lambda *a, **k: None)
    src, dst = tmp_path / "src.db", tmp_path / "dst.db"
    init_db(src)
    init_db(dst)
    for lid in (1, 2, 3):
        log_prediction(lid, 1e7, 9e6, 1.1e7, "fair", "m1", db_path=src)
    with get_conn(src) as conn:  # вне окна — не экспортируется
        conn.execute(
            "INSERT INTO predictions (listing_id, predicted_at, verdict) "
            "VALUES (4, '2020-01-01 00:00:00.000', 'old')"
        )

    payload = json.loads(json.dumps(predictions_delta.export_rows(src)))
    assert [r[0] for r in payload["rows"]] == [1, 2, 3]

    assert predictions_delta.import_rows(dst, payload) == 3
    assert predictions_delta.import_rows(dst, payload) == 0  # повтор — без дублей
    assert _count(dst) == 3
    # Обратно в исходную базу — тоже ни одного дубля.
    assert predictions_delta.import_rows(src, payload) == 0


def test_import_rejects_unknown_format(tmp_path):
    import pytest

    db = tmp_path / "x.db"
    with pytest.raises(ValueError):
        predictions_delta.import_rows(db, {"columns": ["id"], "rows": [[1]]})
