"""Вердикты алертов вне базы: маленький JSON вместо второй заливки (2026-12).

Зачем. Шаг Alerts ночного прохода пишет вердикты окна в таблицу predictions
(issue #128) — уже ПОСЛЕ заливки базы в релиз (заливка — критический путь,
см. .kiro/specs/rescrape-post-steps). Раньше ради этих нескольких сотен строк
база заливалась второй раз: 162 МБ + gzip + upload каждую ночь.

Теперь вердикты за последние ``WINDOW_DAYS`` дней уезжают маленьким ассетом
``predictions_delta.json`` в релиз ``db-latest``, а следующий проход вливает
их в базу сразу после скачивания — и они едут в релиз с его первой заливкой.
Прод видит их с той же задержкой, что и раньше: вторая заливка доезжала до
Space только на следующем рестарте, то есть после следующего прохода.

Окно в несколько дней, а не «строки этой ночи»: если следующий проход упадёт
до заливки, его импорт пропадёт вместе с базой раннера, но вердикты остаются
в ассете следующего экспорта. Импорт идемпотентный — строка с тем же
(listing_id, predicted_at) повторно не пишется.

CLI:
    python -m krisha.predictions_delta export --db data/krisha.db --out /tmp/predictions_delta.json
    python -m krisha.predictions_delta pull --db data/krisha.db

Заливка файла — scripts/release_upload.py. ``pull`` fail-soft: нет ассета
или сеть — проход идёт без вердиктов прошлой ночи, как если бы их не было.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import tempfile
from pathlib import Path

from krisha.db import get_conn, init_db

logger = logging.getLogger(__name__)

ASSET_NAME = "predictions_delta.json"
WINDOW_DAYS = 7
COLUMNS = (
    "listing_id",
    "predicted_at",
    "fair_price",
    "fair_low",
    "fair_high",
    "verdict",
    "model_version",
)


def export_rows(db_path: Path | str, days: int = WINDOW_DAYS) -> dict:
    init_db(db_path)
    with get_conn(db_path) as conn:
        rows = conn.execute(
            f"SELECT {', '.join(COLUMNS)} FROM predictions "
            "WHERE predicted_at >= strftime('%Y-%m-%d %H:%M:%f', 'now', ?) "
            "ORDER BY predicted_at",
            (f"-{int(days)} days",),
        ).fetchall()
    return {"columns": list(COLUMNS), "rows": [list(r) for r in rows]}


def import_rows(db_path: Path | str, payload: dict) -> int:
    """Влить вердикты в базу. Возвращает число новых строк."""
    columns = payload.get("columns")
    if list(columns or []) != list(COLUMNS):
        raise ValueError(f"неизвестный формат файла вердиктов: колонки {columns}")
    init_db(db_path)
    added = 0
    with get_conn(db_path) as conn:
        for row in payload.get("rows") or []:
            if len(row) != len(COLUMNS):
                continue
            values = dict(zip(COLUMNS, row, strict=True))
            if not values["predicted_at"]:
                continue
            cur = conn.execute(
                f"INSERT INTO predictions ({', '.join(COLUMNS)}) "
                f"SELECT {', '.join('?' for _ in COLUMNS)} "
                "WHERE NOT EXISTS (SELECT 1 FROM predictions "
                "WHERE listing_id IS ? AND predicted_at = ?)",
                (*row, values["listing_id"], values["predicted_at"]),
            )
            added += cur.rowcount
    if added:
        logger.info("Вердикты алертов из файла: добавлено %s строк", added)
    return added


def pull(db_path: Path | str) -> int:
    """Скачать predictions_delta.json из db-latest и влить в базу. Fail-soft."""
    from krisha import db_release

    try:
        url, headers, _, _ = db_release._asset_source(
            db_release.RELEASE_TAG, ASSET_NAME, "KRISHA_PREDICTIONS_DELTA_URL"
        )
    except FileNotFoundError:
        logger.info("Файла вердиктов %s в релизе нет — пропускаю", ASSET_NAME)
        return 0
    except Exception:  # noqa: BLE001 — вердикты вторичны, проход важнее
        logger.warning("Не удалось найти файл вердиктов алертов — пропускаю", exc_info=True)
        return 0
    try:
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / ASSET_NAME
            db_release._fetch(url, headers, dest)
            payload = json.loads(dest.read_text(encoding="utf-8"))
        return import_rows(db_path, payload)
    except Exception:  # noqa: BLE001
        logger.warning("Файл вердиктов алертов не применён — пропускаю", exc_info=True)
        return 0


def main(argv: list[str] | None = None) -> int:
    from krisha.config import DB_PATH

    parser = argparse.ArgumentParser(description="Вердикты алертов вне базы")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("export", "import", "pull"):
        p = sub.add_parser(name)
        p.add_argument("--db", default=str(DB_PATH))
        if name == "export":
            p.add_argument("--out", required=True)
            p.add_argument("--days", type=int, default=WINDOW_DAYS)
        if name == "import":
            p.add_argument("--file", required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db_path = Path(args.db)

    if args.cmd == "export":
        if not db_path.exists():
            print(f"базы {db_path} нет — экспортировать нечего", file=sys.stderr)
            return 1
        payload = export_rows(db_path, args.days)
        Path(args.out).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        logger.info("Вердикты алертов: %s строк за %s дн. → %s",
                    len(payload["rows"]), args.days, args.out)
        return 0
    if args.cmd == "import":
        payload = json.loads(Path(args.file).read_text(encoding="utf-8"))
        import_rows(db_path, payload)
        return 0
    pull(db_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
