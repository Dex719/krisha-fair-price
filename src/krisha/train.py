"""Обучение CatBoost на log(price) + сравнение с baseline + SHAP-отчёт.

Запуск: `python scripts/train.py [--deal arenda]`. Конвейер один и тот же
для продажи и аренды; данные, границы цен, фичи и пути артефактов задаёт
спецификация модели (krisha.model_spec). Результат для продажи:
- models/model.cbm + models/model_meta.json (метрики, список фичей)
- reports/shap_summary.png
У аренды — то же самое в models/rent/ и reports/shap_summary_rent.png.
"""

import json
import logging
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from catboost import CatBoostRegressor, Pool
from sklearn.metrics import mean_absolute_error, mean_absolute_percentage_error, r2_score
from sklearn.model_selection import GroupShuffleSplit

from krisha.config import (
    ALMATY_BBOX,
    ALMATY_CENTER,
    DB_PATH,
    MODEL_GATE_SAMPLES_PATH,
    RANDOM_STATE,
    STALE_DELISTED_DAYS,
)
from krisha.features import (
    TARGET,
    build_features,
    clean,
    compute_ppsm_maps,
)
from krisha.interval import MIN_INTERVAL_WIDTH_LOG, finalize_interval
from krisha.model_spec import SALE, ModelSpec

logger = logging.getLogger(__name__)

# issue #104: доля датасета, отводимая под test при недостатке данных для
# фиксированного окна в TEST_WINDOW_DAYS (ранний этап проекта / БД маленькая).
TEST_WINDOW_DAYS = 14
# Окно, на котором проверяется спутанность времени с составом данных
# (validity.time_confounding). Шире тестового: перекос виден только в
# сравнении дней между собой, а на 14 днях сравнивать почти нечего. Ýже всей
# истории: вопрос «валидна ли ТЕКУЩАЯ оценка», а не «был ли когда-нибудь
# кривой сбор» — на второй ответ «да» останется навсегда.
CONFOUNDING_WINDOW_DAYS = 30
TEST_MIN_FRACTION = 0.10

# issue #153: у окна теста не было ПОТОЛКА, только пол. На реальной базе с
# провалом в сборе это дало test 61% / train 39%, причём весь train — разовый
# bulk-краул за одни сутки: модель училась на срезе за день и проверялась на
# месяце. После разгребания очереди деталей (~20k лотов с одинаковым
# first_seen) перекос стал бы ещё хуже, и гейт качества начал бы сравнивать
# модели на мусоре.
TEST_MAX_FRACTION = 0.20      # потолок доли теста
TEST_MIN_ROWS = 500           # абсолютный пол теста
MAX_TEST_LOOKBACK_DAYS = 45   # насколько далеко можно растянуть окно, добирая тест

# «Bulk-день» — разовый массовый залив (первичный обход, бэкфилл сайтингов),
# а не органический приток. Такие дни целиком уходят в train: они не
# репрезентативны как срез рынка и, что важнее, докачиваются постепенно —
# кохорта растёт задним числом неделями, раздувая любое окно по first_seen.
BULK_DAY_MULTIPLIER = 3.0     # во сколько раз выше медианы дневного притока
BULK_ABS_MIN_ROWS = 1500      # и не меньше стольких строк — страховка от просевшей медианы
BULK_MIN_DAYS_FOR_MEDIAN = 5  # меньше дней истории — медиана бессмысленна, bulk не ищем


def _filter_stale_and_out_of_area(
    df: pd.DataFrame, now: pd.Timestamp | None = None
) -> pd.DataFrame:
    """issue #104: снятые месяцы назад лоты и чужие города не должны учить модель.

    now — «текущий момент» для отсечки давно снятых (по умолчанию сейчас).
    Стенд (scripts/backtest.py) передаёт дату фолда: лот, снятый после неё,
    на ту дату был живым.

    - is_active=1 ИЛИ delisted_at не старше STALE_DELISTED_DAYS дней: лот, снятый
      давно, обучается на своей последней цене с first_seen из прошлого — цена
      успела устареть сильнее, чем «висел активным».
    - координаты вне bbox Алматы: чужой город в базе (битый парсинг/ручной ввод)
      портит ppsm_maps и hex-референсы. Лоты без координат не трогаем — их чинит
      resolve_zones/district дальше по пайплайну.
    """
    before = len(df)
    if {"is_active", "delisted_at"}.issubset(df.columns):
        delisted_at = pd.to_datetime(df["delisted_at"], errors="coerce", utc=True)
        now = pd.Timestamp.now(tz="utc") if now is None else pd.Timestamp(now)
        if now.tzinfo is None:
            now = now.tz_localize("utc")
        cutoff = now - pd.Timedelta(days=STALE_DELISTED_DAYS)
        recently_delisted = delisted_at >= cutoff
        is_active = pd.to_numeric(df["is_active"], errors="coerce").fillna(1) == 1
        df = df[is_active | recently_delisted]
    if {"lat", "lon"}.issubset(df.columns):
        lat = pd.to_numeric(df["lat"], errors="coerce")
        lon = pd.to_numeric(df["lon"], errors="coerce")
        in_bbox = lat.between(ALMATY_BBOX["lat_min"], ALMATY_BBOX["lat_max"]) & lon.between(
            ALMATY_BBOX["lon_min"], ALMATY_BBOX["lon_max"]
        )
        no_coords = lat.isna() | lon.isna()
        df = df[in_bbox | no_coords]
    dropped = before - len(df)
    if dropped:
        logger.info(
            "issue #104: отфильтровано %s устаревших/иногородних объявлений из train", dropped
        )
    return df.reset_index(drop=True)


def _card_rows_included() -> bool:
    """Брать ли в обучение строки, собранные с карты (raw_params._source="card").

    С 2026-12-11 (PR #249) новые лоты приходят с карты: у них нет ремонта,
    мебели, санузла, парковки, балкона (35–50% NaN против детальных строк), а
    провенанс в raw_params обучение раньше не видело. Пока нет сравнения
    «детальные + карточные» против «только детальные» по гейту, по умолчанию
    карточные строки исключены — и из обучения, и из выборки гейта.
    KRISHA_TRAIN_CARD_ROWS=1 включает их (для сравнительного прогона).
    """
    return os.environ.get("KRISHA_TRAIN_CARD_ROWS", "").strip().lower() in {"1", "true", "yes"}


def _drop_card_rows(df: pd.DataFrame) -> pd.DataFrame:
    if "raw_params" not in df.columns or _card_rows_included():
        return df

    def _is_card(raw: Any) -> bool:
        if not isinstance(raw, str) or '"_source"' not in raw:
            return False
        try:
            return json.loads(raw).get("_source") == "card"
        except (ValueError, AttributeError):
            return False

    mask = df["raw_params"].map(_is_card)
    dropped = int(mask.sum())
    if dropped:
        logger.info(
            "Исключено %s карточных строк (KRISHA_TRAIN_CARD_ROWS не задан) из train", dropped
        )
    return df[~mask].reset_index(drop=True)


def load_dataset(db_path=DB_PATH) -> pd.DataFrame:
    with sqlite3.connect(db_path) as conn:
        df = pd.read_sql("SELECT * FROM listings", conn)
    df = _drop_card_rows(df)
    # issue #117 (доп. по итогам аудитов): predict_from_url делает upsert с
    # любым id с krisha.kz — включая другие города, без валидации города/типа
    # сделки. Один пользователь, проверяющий квартиры в Астане, портит
    # ppsm_maps и хвосты распределений следующего ретрейна. source="user"
    # полностью исключаем из train-выборки.
    if "source" in df.columns:
        before = len(df)
        df = df[df["source"] != "user"].reset_index(drop=True)
        dropped = before - len(df)
        if dropped:
            logger.info("Исключено %s пользовательских предиктов (issue #117) из train", dropped)
    df = _filter_stale_and_out_of_area(df)
    logger.info("Загружено %s объявлений", len(df))
    return df


def _fingerprints(df: pd.DataFrame, tag: str = "") -> pd.Series:
    """Отпечаток каждой строки (krisha.db.listing_fingerprint), None → уникальный."""
    from krisha.db import listing_fingerprint

    def _fp(row: pd.Series) -> str | None:
        # NaN → None: listing_fingerprint ждёт «сырые» значения, а не pandas-NaN
        d = {k: (None if pd.isna(v) else v) for k, v in row.items()}
        return listing_fingerprint(d)

    fp = df.apply(_fp, axis=1)
    # tag разводит «заглушечные» отпечатки по пространствам имён. Плейсхолдер
    # нужен (dedup_relistings опирается на их уникальность внутри фрейма), но
    # индексы обоих фреймов начинаются с нуля после reset_index — и в
    # purge_leaked_train_rows строка train с solo:7 совпадала со строкой test
    # solo:7, хотя это разные квартиры без координат. Такие строки молча
    # выкидывались из обучения как «протёкшие».
    return fp.fillna(pd.Series((f"solo:{tag}:{i}" for i in df.index), index=df.index))


DEDUP_PRICE_TOLERANCE = 0.02  # issue #129: fingerprint-совпадение — дубль только при близкой цене


def _cluster_by_price(prices: pd.Series, tolerance: float = DEDUP_PRICE_TOLERANCE) -> dict:
    """Кластеризует цены одной fingerprint-группы по близости (цепочкой).

    Сортирует цены по возрастанию и режет на новый кластер там, где сосед
    отличается больше чем на `tolerance` (по умолчанию ~2%). Возвращает
    {index_label: cluster_id}. Это цепочная (chain-linkage) кластеризация:
    внутри кластера соседние цены близки, но крайние могут разойтись
    больше tolerance — приемлемо для простой эвристики «перезалив почти
    не меняет цену».
    """
    order = prices.sort_values().index
    clusters: dict = {}
    cluster_id = -1
    prev = None
    for i in order:
        p = prices[i]
        if prev is None or prev == 0 or abs(p - prev) > tolerance * abs(prev):
            cluster_id += 1
        clusters[i] = cluster_id
        prev = p
    return clusters


def dedup_relistings(df: pd.DataFrame) -> pd.DataFrame:
    """Убирает перезалитые объявления: одна квартира под разными id.

    Отпечаток — район + комнаты + площадь + этаж/этажность + координаты
    (как krisha.db.listing_fingerprint). Оставляем самую свежую запись.

    issue #129: в новостройках пин часто ставится на ЖК, а не на конкретный
    дом/квартиру — десятки реально разных квартир одной планировки на одном
    этаже соседних блоков получают тот же fingerprint и раньше выкидывались
    целиком как «дубли» (в train доходила лишь половина базы). Теперь
    совпадение fingerprint считаем дублем, только если у строк группы ещё и
    цена совпадает в пределах ~`DEDUP_PRICE_TOLERANCE`: реальный перезалив
    почти не меняет цену, а разные квартиры одной планировки в новостройке —
    почти всегда меняют. Строки без цены внутри группы, где у остальных
    цена есть, перестраховываемся консервативно — считаем дублем (как
    раньше), т.к. проверить их нечем.

    Диагностика (распределение размеров fingerprint-групп и доля таких
    строк в новостройках) кладётся в `df.attrs["dedup_stats"]` для отчёта
    обучения.
    """
    fp = _fingerprints(df)
    order_col = next(
        (c for c in ("last_seen", "scraped_at", "id") if c in df), None
    )
    before = len(df)
    has_price = "price" in df.columns

    # --- диагностика: распределение размеров fingerprint-групп (issue #129) ---
    group_sizes = fp.value_counts()
    dup_groups = group_sizes[
        (group_sizes > 1) & (~group_sizes.index.astype(str).str.startswith("solo:"))
    ]
    size_hist: dict[str, int] = {}
    for size in dup_groups.to_numpy():
        bucket = "2" if size == 2 else "3-5" if size <= 5 else "6-10" if size <= 10 else "11+"
        size_hist[bucket] = size_hist.get(bucket, 0) + 1
    rows_in_dup_groups = fp.isin(dup_groups.index)
    new_building_share = None
    if "complex_name" in df.columns and rows_in_dup_groups.any():
        new_building_share = round(
            float(df.loc[rows_in_dup_groups, "complex_name"].notna().mean()), 3
        )

    if order_col is not None:
        df = df.sort_values(order_col, na_position="first")
    fp = fp.reindex(df.index)
    # позиция строки в уже отсортированном df — больше = свежее
    pos = pd.Series(range(len(df)), index=df.index)

    if has_price:
        keep = pd.Series(True, index=df.index)
        for _, members in fp.groupby(fp).groups.items():
            if len(members) < 2:
                continue
            prices = df.loc[members, "price"]
            priced = prices[prices.notna()]
            keep.loc[members] = False
            if len(priced) >= 2:
                clusters = _cluster_by_price(priced)
                for cid in set(clusters.values()):
                    cluster_members = [i for i, c in clusters.items() if c == cid]
                    keep.loc[max(cluster_members, key=lambda i: pos[i])] = True
                # без цены внутри группы, где у остальных цена есть —
                # консервативно считаем дублем (уже False выше)
            else:
                # цены почти нет — нечем разбивать по цене, старое поведение
                keep.loc[max(members, key=lambda i: pos[i])] = True
        df = df.loc[keep]
    else:
        df = df.loc[~fp.duplicated(keep="last")]

    dropped = before - len(df)
    logger.info(
        "Дедуп перезалитых (issue #129, price tolerance %.0f%%): %d → %d строк",
        DEDUP_PRICE_TOLERANCE * 100, before, len(df),
    )
    out = df.reset_index(drop=True)
    out.attrs["dedup_stats"] = {
        "rows_before": before,
        "rows_after": len(out),
        "dropped": dropped,
        "dropped_pct": round(100 * dropped / before, 2) if before else 0.0,
        "fingerprint_dup_groups": int(len(dup_groups)),
        "fingerprint_group_size_histogram": size_hist,
        "new_building_share_of_dup_groups": new_building_share,
    }
    return out


def building_groups(df: pd.DataFrame) -> pd.Series:
    """Группа «здание» для сплита: координаты с точностью ~10 м, иначе id."""
    def key(row) -> str:
        lat, lon = row.get("lat"), row.get("lon")
        if pd.notna(lat) and pd.notna(lon):
            return f"{float(lat):.4f}|{float(lon):.4f}"
        return f"id:{row.get('id', row.name)}"

    return df.apply(key, axis=1)


def time_based_split(
    df: pd.DataFrame,
    window_days: int = TEST_WINDOW_DAYS,
    min_fraction: float = TEST_MIN_FRACTION,
) -> tuple[np.ndarray, np.ndarray]:
    """issue #104: test = самые свежие объявления по first_seen, а не случайный сплит.

    Случайный (пусть и по зданиям) сплит смешивает train и test по времени —
    объявления с обеих сторон видели один и тот же ценовой уровень, метрики
    оптимистичны, в проде модель на самом деле экстраполирует в будущее.

    issue #153: у окна был только пол, без потолка. На реальной базе это дало
    test 61% / train 39%, причём весь train — разовый краул за одни сутки.
    Правила теперь такие, по убыванию приоритета:

    1. Дни массового залива (bulk) целиком уходят в train. Такой день не срез
       рынка, а разовая заливка, и он ещё и растёт задним числом: детали
       докачиваются неделями, так что кохорта раздувает любое окно по
       first_seen при каждом следующем ретрейне. Признак — количество строк
       выше BULK_DAY_MULTIPLIER медиан дневного притока И не меньше
       BULK_ABS_MIN_ROWS (абсолютный порог страхует от просевшей медианы:
       после сбоя сбора медиана падает, и обычные дни ложно станут bulk).
    2. Тест набирается ЦЕЛЫМИ днями от свежих к старым, пока влезает в
       потолок TEST_MAX_FRACTION. Якорь — свежайший не-bulk день, а не
       max(first_seen): самым свежим как раз и бывает гора бэкфилла.
    3. Не добрали TEST_MIN_FRACTION / TEST_MIN_ROWS — окно растягивается
       назад, но не дальше MAX_TEST_LOOKBACK_DAYS.
    4. Последний день может не влезть целиком — берём из него
       детерминированную подвыборку до потолка.
    5. Совсем не набралось (или вся база — сплошные заливы) — возвращаем
       пустой test, и вызывающий уходит в групповой фолбэк по зданиям.

    Строки без first_seen молча остаются в train. Нет колонки вовсе (старая
    БД/тесты) — весь датасет в train, вызывающий код на это рассчитывает.
    """
    if "first_seen" not in df.columns:
        return df.index.to_numpy(), np.array([], dtype=int)

    ts = pd.to_datetime(df["first_seen"], errors="coerce", utc=True)
    n = int(ts.notna().sum())
    if n == 0:
        return df.index.to_numpy(), np.array([], dtype=int)

    # Режем по КАЛЕНДАРНЫМ суткам, а не по таймстампу: иначе граница окна
    # гуляет по часам между запусками и состав теста слегка меняется сам собой.
    day = ts.dt.floor("D")
    counts = day.value_counts()

    bulk: set = set()
    if len(counts) >= BULK_MIN_DAYS_FOR_MEDIAN:
        threshold = max(BULK_DAY_MULTIPLIER * float(counts.median()), BULK_ABS_MIN_ROWS)
        bulk = set(counts.index[counts >= threshold])

    eligible = [d for d in counts.sort_index(ascending=False).index if d not in bulk]
    if not eligible:
        # Вся база — сплошные заливы. Временной сплит бессмыслен, пусть
        # вызывающий уйдёт в групповой фолбэк по зданиям.
        return df.index.to_numpy(), np.array([], dtype=int)

    cap = max(1, int(TEST_MAX_FRACTION * n))
    need = min(max(TEST_MIN_ROWS, int(np.ceil(min_fraction * n))), cap)

    # Якорь — свежайший НЕ-bulk день. Брать max(first_seen) нельзя: самым
    # свежим днём как раз и бывает гора бэкфилла.
    anchor = eligible[0]
    window_start = anchor - pd.Timedelta(days=window_days - 1)
    lookback_start = anchor - pd.Timedelta(days=MAX_TEST_LOOKBACK_DAYS)

    test_days: list = []
    size = 0
    partial: tuple | None = None
    for d in eligible:
        if d < lookback_start:
            break
        if d < window_start and size >= need:
            break
        c = int(counts[d])
        if size + c <= cap:
            test_days.append(d)
            size += c
        elif size < need:
            partial = (d, cap - size)
            break
        else:
            break

    test_mask = day.isin(test_days)
    if partial is not None:
        # День не влезает целиком — берём из него детерминированную подвыборку.
        # Сортировка по id перед rng обязательна: без неё состав теста (а
        # значит и метрики) не воспроизводится между запусками.
        d, k = partial
        rows = np.flatnonzero((day == d).to_numpy())
        if "id" in df.columns:
            rows = rows[np.argsort(df["id"].to_numpy()[rows], kind="stable")]
        picked = np.random.default_rng(RANDOM_STATE).choice(len(rows), size=k, replace=False)
        test_mask.iloc[rows[picked]] = True

    if int(test_mask.sum()) < min(TEST_MIN_ROWS, max(1, n // 5)):
        return df.index.to_numpy(), np.array([], dtype=int)

    logger.info(
        "issue #153 сплит: строк %s, потолок теста %s, цель %s → тест %s (%.0f%%); "
        "bulk-дней %s, дней в тесте %s, якорь %s",
        n, cap, need, int(test_mask.sum()), test_mask.sum() / n * 100,
        len(bulk), len(test_days) + (1 if partial else 0), anchor.date(),
    )

    train_idx = df.index[~test_mask].to_numpy()
    test_idx = df.index[test_mask].to_numpy()
    return train_idx, test_idx


def _first_seen_bounds(df: pd.DataFrame) -> dict | None:
    """Фактические границы окна по first_seen: {from, to, days} или None."""
    if "first_seen" not in df.columns or df.empty:
        return None
    ts = pd.to_datetime(df["first_seen"], errors="coerce", utc=True).dropna()
    if ts.empty:
        return None
    lo, hi = ts.min(), ts.max()
    return {
        "from": lo.date().isoformat(),
        "to": hi.date().isoformat(),
        "days": int((hi.normalize() - lo.normalize()).days) + 1,
    }


def purge_leaked_train_rows(
    raw_train: pd.DataFrame, raw_test: pd.DataFrame
) -> tuple[pd.DataFrame, int]:
    """issue #104 (доп.): чистит train от строк, «протекающих» из test.

    Временной сплит режет по дате, но объявление могло быть перевыставлено
    (тот же fingerprint) — тогда почти идентичная квартира лежит и в train,
    и в «будущем» test, и метрики снова оптимистичны. Убираем из train любую
    строку с fingerprint, встречающимся в test (test как «будущее» не трогаем).

    Осознанно НЕ чистим по building-группе (issue #104 доработка после
    ревью): другие квартиры того же дома в train — легитимная информация,
    которая у модели в проде есть всегда (предикт нового лота в знакомом
    доме — основной кейс, не утечка). Purge по зданиям делал test
    искусственно сложнее прода и выкидывал из train лишние строки.
    """
    if len(raw_test) == 0:
        return raw_train, 0
    test_fp = set(_fingerprints(raw_test, "test"))
    train_fp = _fingerprints(raw_train, "train")
    leak_mask = train_fp.isin(test_fp)
    purged = raw_train.loc[~leak_mask].reset_index(drop=True)
    n_purged = int(leak_mask.sum())
    if n_purged:
        logger.info("issue #104: purge %d строк train, протекающих в test (fingerprint)", n_purged)
    return purged, n_purged


def baseline_predict(train: pd.DataFrame, test: pd.DataFrame) -> np.ndarray:
    """Baseline: медианная цена за м² по (район, число комнат) × площадь."""
    ppsm = train.assign(ppsm=train["price"] / train["area"])
    by_group = ppsm.groupby(["district", "rooms"])["ppsm"].median()
    by_district = ppsm.groupby("district")["ppsm"].median()
    global_median = ppsm["ppsm"].median()

    preds = []
    for _, row in test.iterrows():
        val = by_group.get((row["district"], row["rooms"]))
        if val is None or pd.isna(val):
            val = by_district.get(row["district"], global_median)
        preds.append(val * row["area"])
    return np.array(preds)


def evaluate(y_true: np.ndarray, y_pred: np.ndarray) -> dict:
    # issue #158: медиана рядом со средним обязательна. APE на ценах
    # тяжелохвостый — несколько лотов с битой ценой или экзотикой утаскивают
    # MAPE, и «средняя ошибка» перестаёт описывать типичный случай. На проде
    # разрыв большой: MAPE 9.4% против MdAPE около 5%.
    ape = np.abs(np.asarray(y_pred, float) - np.asarray(y_true, float)) / np.maximum(
        np.asarray(y_true, float), 1.0
    )
    return {
        "mae": float(mean_absolute_error(y_true, y_pred)),
        "mape": float(mean_absolute_percentage_error(y_true, y_pred)),
        "mdape": float(np.median(ape)),
        "r2": float(r2_score(y_true, y_pred)),
    }


def _save_gate_samples(
    y_true: np.ndarray, y_new: np.ndarray, y_old: np.ndarray,
    path: Path | str = MODEL_GATE_SAMPLES_PATH,
    clusters: np.ndarray | pd.Series | None = None,
) -> None:
    """issue #106: пары APE (новая/старая модель) по каждой test-строке.

    Нужны model_gate.py для парного бутстрепа разницы MAPE — точнее плоского
    допуска ±0.5 п.п., который на ~1400 строках теста и пропускает деградации,
    и блокирует реальные улучшения (шум ~1.5-2σ на одном сплите).

    clusters — здание каждой строки (building_groups): гейт ресемплит целые
    здания, а не строки. Квартиры одного дома и перевыставления коррелируют,
    построчный бутстреп считает их независимыми и сужает интервал.
    """
    ape_new = (np.abs(y_new - y_true) / np.maximum(y_true, 1.0)).tolist()
    ape_old = (np.abs(y_old - y_true) / np.maximum(y_true, 1.0)).tolist()
    payload: dict = {"ape_new": ape_new, "ape_old": ape_old}
    if clusters is not None:
        payload["clusters"] = [str(c) for c in clusters]
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")


# --- Доверительный интервал цены: MultiQuantile-модель + CQR --------------
QUANTILE_ALPHA_LO = 0.10  # нижний квантиль log(price)
QUANTILE_ALPHA_HI = 0.90  # верхний квантиль log(price)
INTERVAL_TARGET_COVERAGE = 0.80  # целевая доля цен, попавших в интервал
# Потолок деревьев точечной модели — реально режется early stopping. При 2000
# ES упирался в потолок почти на каждом фолде стенда (1950–2000 из 2000), то
# есть модель недоучивалась; при 4000 он сам выбирает ~3400, и MAPE стенда
# −0.16 п.п. (8 фолдов, 7 из 8 лучше; серия экспериментов 10.2026).
POINT_ITERATIONS = 4000
# Ретрейн, который в test почти не видит строк, незнакомых прошлой модели
# (повторный запуск в тот же день), сравнить её с новой честно не может —
# гейт блокирует публикацию (fail-closed), а не сравнивает на шуме.
GATE_MIN_UNSEEN_ROWS = 200
QUANTILE_ITERATIONS = 800  # верхний потолок итераций — реально режется early stopping (issue #132)
QUANTILE_EARLY_STOPPING_ROUNDS = 100  # как у точечной RMSE-модели ниже
CQR_SCALE_MAX = 10.0  # защита от переполнения expm1 при аномальном scale (см. MIN_INTERVAL_WIDTH_LOG)
# Калибруем на 1 п.п. выше цели. Гарантия CQR — для calib и test из одного
# распределения, а у нас calib — прошлые две недели train, test — следующие
# 2–3 недели: дрейф цен и состава съедает покрытие. Факт по ретрейнам
# 01.10–18.10 (coverage_test): продажа 79.6 / 78.1%, аренда 78.9 / 78.1 /
# 80.5 / 78.4% — в среднем 78.9% при цели 80%, недобор ~1.1 п.п., а порог
# гейта (цель − 2 п.п. = 78%) пробивался почти впритык (аренда 78.06%).
# +1 п.п. к уровню калибровки расширяет интервал примерно на 2–3% и
# возвращает ожидаемое покрытие к ~80%.
CQR_COVERAGE_MARGIN = 0.01


def _cqr_scale(scores: np.ndarray, clusters: np.ndarray | None = None) -> float:
    """Масштаб CQR: квантиль conformity-скоров уровня ⌈(n+1)·c⌉/n.

    c = цель + CQR_COVERAGE_MARGIN. n в поправке на конечную выборку — число
    ЗДАНИЙ в calib, а не строк: квартиры одного дома коррелируют, и эффективный
    размер calib меньше числа строк. Сам квантиль — по строкам (покрытие
    гейт меряет по строкам теста).
    """
    scores = np.asarray(scores, dtype=float)
    if len(scores) == 0:
        return 0.0
    n_eff = len(np.unique(clusters)) if clusters is not None and len(clusters) else len(scores)
    n_eff = max(int(n_eff), 1)
    coverage = INTERVAL_TARGET_COVERAGE + CQR_COVERAGE_MARGIN
    level = min(1.0, np.ceil((n_eff + 1) * coverage) / n_eff)
    return min(max(float(np.quantile(scores, level, method="higher")), 0.0), CQR_SCALE_MAX)


def _fit_multiquantile(
    pool: Pool, iterations: int, eval_pool: Pool | None = None
) -> CatBoostRegressor:
    """Одна модель на оба квантиля разом (issue #132) вместо двух отдельных
    Quantile-моделей (model_lo/model_hi): `MultiQuantile:alpha=lo,hi` растит
    общие деревья на обе целевые квантили — они не могут пересечься (в
    отличие от двух независимо обученных моделей), и обучение почти вдвое
    быстрее двух отдельных `fit()`.

    `model.predict(pool)` возвращает массив `(n, 2)`: столбец 0 — квантиль
    QUANTILE_ALPHA_LO, столбец 1 — QUANTILE_ALPHA_HI (порядок совпадает с
    alpha-списком в loss_function).

    `eval_pool`, если задан, включает early stopping (issue #132: раньше
    квантильная модель училась вслепую фиксированные QUANTILE_ITERATIONS
    итераций без eval-set).
    """
    model = CatBoostRegressor(
        iterations=iterations,
        learning_rate=0.05,
        depth=8,
        loss_function=f"MultiQuantile:alpha={QUANTILE_ALPHA_LO},{QUANTILE_ALPHA_HI}",
        random_seed=RANDOM_STATE,
        early_stopping_rounds=QUANTILE_EARLY_STOPPING_ROUNDS if eval_pool is not None else None,
        verbose=False,
    )
    model.fit(pool, eval_set=eval_pool)
    return model


def fit_quantile_interval(
    raw_train: pd.DataFrame,
    spec: ModelSpec = SALE,
    iterations: int = QUANTILE_ITERATIONS,
) -> tuple[CatBoostRegressor, float, dict]:
    """MultiQuantile-модель q10+q90 (issue #132) + конформная калибровка (CQR).

    Возвращает (модель, cqr_scale, мета обучения). Границы для конкретных
    строк — interval_bounds(); train_quantile_interval() — то же плюс покрытие
    на holdout. Отдельно, чтобы стенд (scripts/backtest.py) строил интервал
    ровно тем же кодом, что прод.

    Метод (Conformalized Quantile Regression, Romano et al. 2019; вариант с
    нормировкой ширины — adaptive/normalized CQR):
    1. одна MultiQuantile-модель обучается на fit-части train (issue #132:
       раньше — две независимые Quantile-модели model_lo/model_hi; общее
       дерево гарантирует lo<=hi и обучается быстрее);
    2. на отложенной calib-части считаем conformity score, нормированный на
       ширину предсказанного интервала: E_i = max(lo_i - y_i, y_i - hi_i) / (hi_i - lo_i) —
       точки с изначально широким интервалом не наказываются сильнее узких.
       Сегментацию (Mondrian по району/типу) сознательно не делаем: на
       текущем объёме calib (~тысяча строк) — лотерея, добавлять только по
       результатам walk-forward стенда (issue #130);
    3. масштаб Q (квантиль E уровня ⌈(n+1)·c⌉/n) расширяет [lo, hi] на Q·(hi-lo)
       с каждой стороны так, чтобы покрытие было ≥ целевого с конечно-
       выборочной гарантией — независимо от точности квантильной модели.

    issue #105: fit/calib раньше делились случайно (GroupShuffleSplit), и
    ppsm_maps/spatial_ref для ОБОИХ строились на полном raw_train, т.е. цены
    calib-строк были вшиты в их же district_ppsm/hex_ppsm/knn — conformity-
    скоры были занижены, реальное покрытие ниже заявленного (coverage_test
    0.789 при цели 0.80). Фикс:
    - calib = последние 2 недели train по времени (не случайный кусок) —
      согласовано с общим временным сплитом (issue #104);
    - ppsm_maps/spatial_ref для fit и calib строятся ТОЛЬКО по fit-части —
      calib в этот референс не входит вообще, так что self-leak в KNN для
      calib-строк снимается автоматически (не нужно даже передавать
      knn_self_indices для cal_df — их там просто нет).

    issue #132: квантильная модель раньше училась вслепую фиксированные
    QUANTILE_ITERATIONS итераций без eval-set. Добавлен ещё один временной
    под-сплит — внутри fit-части выделяется её же самый свежий кусок как
    val (та же time_based_split-логика, что и общий train/test и fit/calib,
    согласованно продолжает её «назад по времени»): probe-модель находит
    best_iterations через early stopping, финальная MultiQuantile-модель
    переобучается на ВСЕЙ fit-части с этим числом итераций — тот же паттерн,
    что и у точечной RMSE-модели в train() (probe → best_iterations → финал
    на полном train).

    """
    fit_idx, cal_idx = time_based_split(raw_train, window_days=TEST_WINDOW_DAYS)
    # len(fit_idx) == 0 — не гипотетика, а причина падения еженедельного
    # retrain: time_based_split гарантирует минимальный размер только для
    # ПРАВОЙ (свежей) части, на левую нижней границы нет. Если весь
    # raw_train укладывается в окно window_days по first_seen (в проде
    # train — это разовый bulk-краул за одни сутки), калибровка забирает
    # все строки, fit остаётся пустым и CatBoost падает с
    # «Labels variable is empty». Фолбэк по зданиям всегда даёт непустые
    # обе части, поэтому проверяем обе.
    if len(cal_idx) == 0 or len(fit_idx) == 0:
        groups = building_groups(raw_train)
        splitter = GroupShuffleSplit(n_splits=1, test_size=0.2, random_state=RANDOM_STATE)
        fit_idx, cal_idx = next(splitter.split(raw_train, groups=groups))
    fit_raw = raw_train.iloc[fit_idx].reset_index(drop=True)
    cal_raw = raw_train.iloc[cal_idx].reset_index(drop=True)
    # calib должен быть устроен как test: из train убраны перевыставления
    # test-квартир (purge_leaked_train_rows), значит из fit — перевыставления
    # calib-квартир. Иначе на таких строках модель «узнаёт» квартиру,
    # conformity-скор занижен, и интервал на тесте недопокрывает.
    fit_purged, n_cal_purged = purge_leaked_train_rows(fit_raw, cal_raw)
    if len(fit_purged):
        fit_raw = fit_purged
    else:  # вырожденный случай (крошечная выборка из одних дублей) — не опустошаем fit
        n_cal_purged = 0

    from krisha.spatial import build_spatial_ref, self_indices_for

    ppsm_maps_fit = compute_ppsm_maps(fit_raw)
    spatial_ref_fit = build_spatial_ref(fit_raw)
    fit_df = build_features(
        fit_raw, ppsm_maps=ppsm_maps_fit, spatial_ref=spatial_ref_fit,
        knn_self_indices=self_indices_for(fit_raw),
    )
    cal_df = build_features(cal_raw, ppsm_maps=ppsm_maps_fit, spatial_ref=spatial_ref_fit)
    features, cat_features = spec.all_features, list(spec.cat_features)
    fit_pool = Pool(fit_df[features], fit_df[TARGET], cat_features=cat_features)
    cal_pool = Pool(cal_df[features], cat_features=cat_features)

    # issue #132: early stopping для квантильной модели — временной
    # под-сплит внутри fit-части (самый свежий кусок fit = val), а не
    # групповой по зданиям: должен быть согласован с уже отрезанным по
    # времени calib-окном, а не мешать train/val по времени случайно.
    es_fit_idx, es_val_idx = time_based_split(fit_raw, window_days=TEST_WINDOW_DAYS)
    if len(es_val_idx) == 0 or len(es_fit_idx) == 0:  # см. комментарий к fit/calib выше
        groups_es = building_groups(fit_raw)
        splitter_es = GroupShuffleSplit(n_splits=1, test_size=0.15, random_state=RANDOM_STATE)
        es_fit_idx, es_val_idx = next(splitter_es.split(fit_raw, groups=groups_es))
    es_fit_raw = fit_raw.iloc[es_fit_idx].reset_index(drop=True)
    es_val_raw = fit_raw.iloc[es_val_idx].reset_index(drop=True)
    ppsm_maps_es = compute_ppsm_maps(es_fit_raw)
    spatial_ref_es = build_spatial_ref(es_fit_raw)
    es_fit_df = build_features(
        es_fit_raw, ppsm_maps=ppsm_maps_es, spatial_ref=spatial_ref_es,
        knn_self_indices=self_indices_for(es_fit_raw),
    )
    es_val_df = build_features(es_val_raw, ppsm_maps=ppsm_maps_es, spatial_ref=spatial_ref_es)
    es_fit_pool = Pool(es_fit_df[features], es_fit_df[TARGET], cat_features=cat_features)
    es_val_pool = Pool(es_val_df[features], es_val_df[TARGET], cat_features=cat_features)

    probe = _fit_multiquantile(es_fit_pool, iterations, eval_pool=es_val_pool)
    best_iterations = max(int(probe.tree_count_), 1)
    logger.info("Квантильная модель: early stopping по val — %s деревьев", best_iterations)

    model = _fit_multiquantile(fit_pool, best_iterations)

    # Conformity score на calib, нормированный на ширину предсказанного интервала
    y_cal = cal_df[TARGET].to_numpy()
    preds_cal = model.predict(cal_pool)
    lo_cal, hi_cal = preds_cal[:, 0], preds_cal[:, 1]
    width_cal = np.maximum(hi_cal - lo_cal, MIN_INTERVAL_WIDTH_LOG)
    scores = np.maximum(lo_cal - y_cal, y_cal - hi_cal) / width_cal
    scale = _cqr_scale(scores, building_groups(cal_raw).to_numpy())
    fit_meta = {
        "n_fit": len(fit_df),
        "n_calib": len(cal_df),
        "n_calib_purged": n_cal_purged,
        "quantile_best_iterations": best_iterations,  # issue #132: early stopping
    }
    return model, scale, fit_meta


def interval_bounds(
    model: CatBoostRegressor,
    scale: float,
    test_df: pd.DataFrame,
    point_pred: np.ndarray,
    spec: ModelSpec = SALE,
) -> tuple[np.ndarray, np.ndarray]:
    """Границы интервала в ₸ для строк test_df — как их видит пользователь."""
    features, cat_features = spec.all_features, list(spec.cat_features)
    test_pool = Pool(test_df[features], cat_features=cat_features)
    return _bounds_from_pool(model, scale, test_pool, point_pred)


def _bounds_from_pool(
    model: CatBoostRegressor, scale: float, pool: Pool, point_pred: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Границы интервала в ₸ по готовому Pool (общий код новой и старой модели)."""
    preds_test = model.predict(pool)
    lo_test, hi_test = preds_test[:, 0], preds_test[:, 1]
    width_test = np.maximum(hi_test - lo_test, MIN_INTERVAL_WIDTH_LOG)
    # клип лог-границ до expm1: даже с CQR_SCALE_MAX очень широкий
    # предсказанный интервал не должен переполнять float (overflow → NaN
    # ниже по цепочке при вычислении width_pct).
    log_lo = np.clip(lo_test - scale * width_test, -30.0, 30.0)
    log_hi = np.clip(hi_test + scale * width_test, -30.0, 30.0)
    return finalize_interval(point_pred, np.expm1(log_lo), np.expm1(log_hi))


def train_quantile_interval(
    raw_train: pd.DataFrame,
    test_df: pd.DataFrame,
    point_pred: np.ndarray,
    iterations: int = QUANTILE_ITERATIONS,
    spec: ModelSpec = SALE,
) -> tuple[CatBoostRegressor, dict]:
    """fit_quantile_interval + границы на holdout test_df + покрытие и ширина.

    Покрытие/ширину меряем через общий finalize_interval() (issue #105 доп.:
    раньше predict.py свопал/растягивал границы интервала, а train.py при
    подсчёте coverage_test — нет, метрики не совпадали с тем, что реально
    видит пользователь).
    """
    model, scale, fit_meta = fit_quantile_interval(raw_train, spec, iterations)
    price_lo, price_hi = interval_bounds(model, scale, test_df, point_pred, spec)
    interval_meta = {
        "alpha_lo": QUANTILE_ALPHA_LO,
        "alpha_hi": QUANTILE_ALPHA_HI,
        "target_coverage": INTERVAL_TARGET_COVERAGE,
        "calibration_coverage": INTERVAL_TARGET_COVERAGE + CQR_COVERAGE_MARGIN,
        "cqr_scale": scale,  # множитель ширины интервала (нормированный CQR)
        **_interval_quality(test_df["price"].to_numpy(), price_lo, price_hi),
        **fit_meta,
    }
    logger.info("Интервал (CQR): %s", json.dumps(interval_meta))
    return model, interval_meta


def _interval_quality(y_true: np.ndarray, price_lo: np.ndarray, price_hi: np.ndarray) -> dict:
    """Покрытие и медианная относительная ширина интервала на выборке."""
    covered = (y_true >= price_lo) & (y_true <= price_hi)
    mid = np.maximum((price_lo + price_hi) / 2.0, 1.0)
    width_pct = (price_hi - price_lo) / mid
    return {
        "coverage_test": float(np.mean(covered)),
        "median_width_pct": float(np.median(width_pct)),
    }


def _old_interval_on_test(
    old_quantile_path, old_meta_path, test_df: pd.DataFrame, y_old: np.ndarray
) -> dict | None:
    """Интервал СТАРОЙ модели на том же test, что и новый (для гейта ширины).

    Раньше гейт сравнивал ширину нового интервала на новом тесте с шириной
    старого, взятой из старой меты, — то есть посчитанной на тесте прошлой
    недели. Состав теста меняется (доля новостроек, районы), и ширина вместе с
    ним; сравнение путало дрейф выборки с деградацией. Здесь старая квантильная
    модель + её cqr_scale + её точечный прогноз (центр) прогоняются по тому же
    test_df. None — старой квантильной модели или её scale нет (гейт тогда
    падает обратно на мету с предупреждением).
    """
    if not old_quantile_path or not Path(old_quantile_path).exists():
        return None
    if not old_meta_path or not Path(old_meta_path).exists():
        return None
    old_meta = json.loads(Path(old_meta_path).read_text(encoding="utf-8"))
    scale = ((old_meta.get("metrics") or {}).get("interval") or {}).get("cqr_scale")
    if scale is None:
        return None
    qmodel = CatBoostRegressor()
    qmodel.load_model(str(old_quantile_path))
    pool = _old_model_pool(qmodel, test_df, old_meta_path)
    price_lo, price_hi = _bounds_from_pool(qmodel, float(scale), pool, y_old)
    return _interval_quality(test_df["price"].to_numpy(), price_lo, price_hi)


def _default_old_quantile_path(old_model_path) -> Path | None:
    """Квантильная модель рядом со старой точечной: old_model.cbm → old_model_quantile.cbm.

    Ретрейн копирует старые артефакты в /tmp перед обучением; чтобы гейт
    ширины считал старый интервал на новом тесте, рядом с /tmp/old_model.cbm
    должна лежать /tmp/old_model_quantile.cbm (у аренды —
    /tmp/old_rent_model_quantile.cbm). Нет файла — fallback на мету.
    """
    if not old_model_path:
        return None
    p = Path(old_model_path)
    return p.with_name(f"{p.stem}_quantile{p.suffix}")


def prepare_frame(df: pd.DataFrame, spec: ModelSpec = SALE) -> pd.DataFrame:
    """Сырые лоты → строки для обучения: очистка по границам сделки, без
    подселения (аренда), районы по OSM-полигонам.

    Общий шаг train() и стенда scripts/backtest.py. Зоны чиним до любых
    ppsm-карт и дедупа: и district_ppsm, и отпечаток перевыставления считаются
    по району — стенд без этого шага строил карты по сырым районам krisha
    (microdistrict пуст у 60% строк против 23% после resolve_zones).
    """
    df = clean(df, spec.price_bounds, spec.ppsm_bounds)
    if spec.is_rent:
        from krisha.rent import drop_room_shares

        df = drop_room_shares(df)
    if df.empty:
        return df
    from krisha.zones import resolve_zones

    return resolve_zones(df)


@dataclass
class PointFit:
    """Точечная модель и всё, что для её признаков построено по train."""

    model: CatBoostRegressor
    best_iterations: int
    ppsm_maps: dict
    spatial_ref: dict
    train_df: pd.DataFrame


def fit_point_model(
    raw_train: pd.DataFrame,
    spec: ModelSpec = SALE,
    iterations: int = POINT_ITERATIONS,
    *,
    learning_rate: float = 0.05,
    depth: int = 8,
    target_fn: Callable[[pd.DataFrame], Any] | None = None,
    weight_fn: Callable[[pd.DataFrame], Any] | None = None,
    verbose: int | bool = 200,
    cb_params: dict | None = None,
    seed: int = RANDOM_STATE,
) -> PointFit:
    """Точечная RMSE-модель так, как её учит прод: probe с early stopping →
    число деревьев → финальная модель на всём raw_train.

    Общий код train() и стенда (scripts/backtest.py) — чтобы эксперименты
    стенда мерили тот же пайплайн, что работает в проде. target_fn/weight_fn
    (фичефрейм → таргет / веса строк) — хуки экспериментов стенда (issue #131:
    другой таргет, веса по свежести); по умолчанию log1p(price) без весов.
    cb_params — любые параметры CatBoost поверх прод-набора (l2_leaf_reg,
    loss_function, border_count…), seed — сид модели и разбиения early stopping.
    """
    from krisha.spatial import build_spatial_ref, self_indices_for

    target_fn = target_fn or (lambda frame: frame[TARGET])
    features, cat_features = spec.all_features, list(spec.cat_features)

    def pool(frame: pd.DataFrame, weighted: bool = True) -> Pool:
        weight = weight_fn(frame) if (weight_fn and weighted) else None
        return Pool(frame[features], target_fn(frame), cat_features=cat_features, weight=weight)

    ppsm_maps = compute_ppsm_maps(raw_train)
    spatial_ref = build_spatial_ref(raw_train)
    # На train сосед-«сам» исключается из KNN — иначе утечка таргета
    train_df = build_features(
        raw_train, ppsm_maps=ppsm_maps, spatial_ref=spatial_ref,
        knn_self_indices=self_indices_for(raw_train),
    )

    # Early stopping — по val-сплиту из train, а не по test:
    # иначе число деревьев подгоняется под тестовую выборку и метрики чуть
    # оптимистичнее реальности. Схема: probe-модель находит оптимальное число
    # итераций на val, финальная переобучается на всём train.
    #
    # issue #104 (доп.): ppsm_maps/spatial_ref для fit/val СВОИ, построенные
    # только на fit-части — раньше probe.fit использовал train_df, чьи
    # district_ppsm/hex_ppsm/knn считались по ВСЕМУ raw_train, включая val —
    # val-строки видели собственную цену в своих же референсных статистиках,
    # best_iterations выбирался по оценке, которая уже частично «списала».
    #
    # Аудит 24.10: val — самый свежий срез train ПО ВРЕМЕНИ (та же
    # time_based_split, что режет test), а из fit убраны перевыставления
    # val-квартир — val устроен как test. Случайный по зданиям val мерил
    # интерполяцию в «знакомом» времени, а прод экстраполирует вперёд.
    # Проверка на локальной базе продажи (30.8k train / 3.8k test): случайный
    # val останавливал на 3040 деревьях, временной — на 3999 из 4000; MAPE
    # теста при 3040 деревьях 7.26%, при 4000 — 7.17% (кривая теста монотонно
    # падает до потолка). То есть временной val согласован с тестом, а
    # «ES не срабатывает» у продажи (3993/4000) — не поломка: модели правда
    # нужны все деревья. Нет first_seen / вырожденный сплит — прежний
    # случайный по зданиям.
    fit_idx, val_idx = time_based_split(raw_train, window_days=TEST_WINDOW_DAYS)
    if len(fit_idx) == 0 or len(val_idx) == 0:
        es_splitter = GroupShuffleSplit(n_splits=1, test_size=0.15, random_state=seed)
        fit_idx, val_idx = next(es_splitter.split(raw_train, groups=building_groups(raw_train)))
        fit_raw_es = raw_train.iloc[fit_idx].reset_index(drop=True)
        val_raw_es = raw_train.iloc[val_idx].reset_index(drop=True)
    else:
        fit_raw_es = raw_train.iloc[fit_idx].reset_index(drop=True)
        val_raw_es = raw_train.iloc[val_idx].reset_index(drop=True)
        fit_purged, _ = purge_leaked_train_rows(fit_raw_es, val_raw_es)
        if len(fit_purged):
            fit_raw_es = fit_purged
    ppsm_maps_es = compute_ppsm_maps(fit_raw_es)
    spatial_ref_es = build_spatial_ref(fit_raw_es)
    fit_df_es = build_features(
        fit_raw_es, ppsm_maps=ppsm_maps_es, spatial_ref=spatial_ref_es,
        knn_self_indices=self_indices_for(fit_raw_es),
    )
    val_df_es = build_features(val_raw_es, ppsm_maps=ppsm_maps_es, spatial_ref=spatial_ref_es)
    params = dict(
        learning_rate=learning_rate, depth=depth, loss_function="RMSE",
        random_seed=seed, verbose=verbose,
    )
    params.update(cb_params or {})
    probe = CatBoostRegressor(iterations=iterations, early_stopping_rounds=100, **params)
    probe.fit(pool(fit_df_es), eval_set=pool(val_df_es, weighted=False))
    best_iterations = max(int(probe.tree_count_), 1)
    logger.info("Early stopping по val: %s деревьев из %s", best_iterations, iterations)

    model = CatBoostRegressor(iterations=best_iterations, **params)
    model.fit(pool(train_df))
    return PointFit(model, best_iterations, ppsm_maps, spatial_ref, train_df)


def train(
    df: pd.DataFrame | None = None,
    iterations: int = POINT_ITERATIONS,
    save: bool = True,
    old_model_path: str | Path | None = None,
    spec: ModelSpec = SALE,
    old_meta_path: str | Path | None = None,
    refit_on_all: bool = True,
    old_quantile_path: str | Path | None = None,
) -> dict:
    """Полный пайплайн обучения. Возвращает метрики (model vs baseline).

    Метрики считаются на модели, обученной без test-окна (свежие ~2 недели), а
    в прод уходит модель, переобученная на ВСЕХ данных (refit_on_all): test
    нужен, чтобы честно измерить качество, но выбрасывать самые свежие цены из
    модели, которая потом оценивает сегодняшние объявления, — дорого. На стенде
    (scripts/backtest.py --gap-days 0 против 14) это −0.29 п.п. MAPE, лучше на
    всех 8 фолдах. Метрики описывают модель, которая чуть хуже отгружаемой.

    old_model_path — путь к прошлой model.cbm: если задан, старая модель
    оценивается на том же свежем test-сплите → metrics["old_model"], и
    метрический гейт сравнивает яблоки с яблоками (см. scripts/model_gate.py).
    old_meta_path — её мета: из неё берётся точка центра (см. _old_model_pool).
    old_quantile_path — её квантильная модель (по умолчанию <old_model>_quantile.cbm
    рядом с old_model_path): ширина старого интервала на этом же test → гейт.

    spec — какую модель учим (krisha.model_spec: SALE или RENT).
    """
    if df is None:
        df = load_dataset(spec.db_path)
    df = prepare_frame(df, spec)
    logger.info("После очистки (%s): %s строк", spec.label, len(df))
    # История до дедупа: по ней гейт узнаёт перевыставления, которые старая
    # модель видела под другим id (_unseen_by_old_model).
    history_before_dedup = df
    features, cat_features = spec.all_features, list(spec.cat_features)
    # Честная схема валидации (issue #104):
    # 1) дедуп перезалитых объявлений (одна квартира под разными id);
    # 2) временной holdout — test — самые свежие объявления по first_seen, train —
    #    всё раньше (случайный сплит смешивал train/test по времени, метрики
    #    были оптимистичны, в проде модель на самом деле экстраполирует вперёд);
    # 3) purge — из train убираем строки, протекающие в test через fingerprint
    #    (перевыставление) или ту же «группу-здание» (issue #104 доп.).
    df = dedup_relistings(df)
    dedup_stats = df.attrs.get("dedup_stats", {})
    if dedup_stats:
        logger.info(
            "issue #129: выброшено дедупом %d строк (%.2f%%) — fingerprint-групп: %d, "
            "доля новостроек в них: %s",
            dedup_stats.get("dropped", 0),
            dedup_stats.get("dropped_pct", 0.0),
            dedup_stats.get("fingerprint_dup_groups", 0),
            dedup_stats.get("new_building_share_of_dup_groups"),
        )
    train_idx, test_idx = time_based_split(df)
    if len(test_idx) == 0 or len(train_idx) == 0:
        # Нет first_seen вообще (старая БД / ручной DataFrame без него) —
        # временной сплит невозможен, фолбэк на прежний случайный по зданиям.
        # len(train_idx) == 0 — тот же перекос, что ломал квантильный сплит:
        # если вся база уложилась в свежее окно, слева не остаётся ничего.
        logger.warning("first_seen недоступен — фолбэк на group_shuffle-сплит по зданиям")
        groups = building_groups(df)
        splitter = GroupShuffleSplit(n_splits=1, test_size=0.2, random_state=RANDOM_STATE)
        train_idx, test_idx = next(splitter.split(df, groups=groups))
    raw_train_all = df.iloc[train_idx].reset_index(drop=True)
    raw_test = df.iloc[test_idx].reset_index(drop=True)
    raw_train, n_purged = purge_leaked_train_rows(raw_train_all, raw_test)

    # ₸/м²-статистику и пространственный референс — только по train, чтобы не
    # было утечки в метрики; число деревьев — early stopping (fit_point_model)
    point = fit_point_model(raw_train, spec, iterations)
    model, best_iterations = point.model, point.best_iterations
    ppsm_maps, spatial_ref, train_df = point.ppsm_maps, point.spatial_ref, point.train_df
    test_df = build_features(raw_test, ppsm_maps=ppsm_maps, spatial_ref=spatial_ref)
    feature_defaults = _typical_values(train_df, spec)
    test_pool = Pool(test_df[features], test_df[TARGET], cat_features=cat_features)

    y_true = test_df["price"].to_numpy()
    y_model = np.expm1(model.predict(test_pool))
    y_base = baseline_predict(train_df, test_df)

    quantile_model, interval_meta = train_quantile_interval(
        raw_train, test_df, point_pred=y_model, spec=spec
    )

    # issue #158: метрика без описания выборки, на которой получена, почти
    # ничего не значит, а одно число без интервала не даёт отличить улучшение
    # от шума. И то, и другое пишем рядом с метрикой, чтобы они не могли
    # разъехаться и чтобы число не путешествовало без оговорки.
    from krisha.validity import cluster_bootstrap_ci, representativeness, time_confounding

    test_repr = representativeness(test_df, df)
    # Спутанность считаем на окне, которое реально участвует в оценке: тест —
    # последние TEST_WINDOW_DAYS дней, а сравнивается он с ближайшей к нему
    # частью обучения. Проверка «по всей истории» отвечает на другой вопрос
    # («был ли когда-нибудь перекошенный сбор») и на проде отвечает «да»
    # навсегда: июльские когорты из выборки уже никуда не денутся, а гейт,
    # который невозможно погасить, — это гейт, который снимут не разобравшись.
    # Обе цифры уезжают в мету: вердикт по окну, история — рядом, диагностикой.
    confounding = time_confounding(df, window_days=CONFOUNDING_WINDOW_DAYS)
    confounding_history = time_confounding(df)
    # Временная оценка валидна, только если тест похож на генеральную выборку
    # И время не спутано с составом данных. Второе без первого не спасает:
    # можно случайно набрать представительный тест из данных, где каждый день
    # это отдельный район, и всё равно померять перенос между районами.
    temporal_valid = bool(test_repr["representative"] and not confounding["confounded"])
    if not temporal_valid:
        logger.warning(
            "issue #158: временная оценка НЕ валидна — worst TVD теста %.3f (порог %s), "
            "спутанность времени с районом на окне %s дней: %s (взвешенный TVD дня %s). "
            "Число нельзя читать как «среднюю ошибку модели по городу» и нельзя "
            "гейтить им релизы",
            test_repr["worst_tvd"], test_repr["threshold"], CONFOUNDING_WINDOW_DAYS,
            confounding["confounded"], confounding.get("weighted_day_tvd"),
        )

    metrics = {
        "model": evaluate(y_true, y_model),
        "baseline": evaluate(y_true, y_base),
        # Кластерный бутстреп по зданиям, а не построчный: квартиры в одном
        # доме коррелируют, построчный ресемплинг считает их независимыми и
        # даёт интервал уже реального (на синтетике с эффектом здания —
        # почти втрое). Решение «модель стала лучше» на таком интервале
        # принималось бы на шуме.
        "model_mape_ci": cluster_bootstrap_ci(
            y_true, y_model, clusters=building_groups(test_df)
        ),
        # Насколько состав теста похож на состав всей выборки. На проде сейчас
        # TVD 0.46 (тест на 79% Алмалинский) — сбор был ограничен лимитом
        # 1000/день и шёл по районам по алфавиту, поэтому «свежие дни»
        # оказались почти одним районом.
        "test_representativeness": test_repr,
        # Спутана ли временная ось с составом данных на окне оценки. Пока
        # confounded=true, rolling-origin померяет перенос между районами, а
        # не обобщение во времени. Проверка гаснет сама, когда сбор становится
        # равномерным (issue #152), — дату для этого знать не нужно.
        "time_confounding": confounding,
        # То же по ВСЕЙ истории. Отдельным полем, потому что отвечает на другой
        # вопрос: пригодны ли для дневного rolling-origin backtest'а старые
        # участки выборки. Июльские когорты (сбор по алфавиту с лимитом
        # 1000/день) держат этот показатель красным независимо от того, как
        # собираются данные сегодня.
        "time_confounding_history": confounding_history,
        # Базис оценки и вердикт о её временной валидности — на верхнем уровне,
        # чтобы потребитель меты увидел оговорку РАНЬШЕ числа. Тренды и
        # сравнения не имеют права склеивать числа разных базисов в одну
        # кривую: 9.4% на однорайонном тесте и 9.4% на представительном — это
        # разные величины, совпадение значений ничего не означает.
        "basis": "time_holdout",
        "temporal_validity": temporal_valid,
        "interval": interval_meta,
        "n_train": len(train_df),
        "n_test": len(test_df),
        "n_purged": n_purged,
        "dedup": dedup_stats,
        "best_iterations": best_iterations,
        "split": f"time_based (test = first_seen >= last {TEST_WINDOW_DAYS}d) + purge + dedup relistings",
        # issue #190 §2.2: фактические границы теста, а не формула. Окно
        # «14 дней» после чистки bulk-дней и потолка TEST_MAX_FRACTION
        # растягивается до 22–25 дней (ретрейн 30.08: 06.08–30.08) — читатель
        # меты должен видеть реальный период, за который посчитан MAPE.
        "test_window": _first_seen_bounds(raw_test),
        "trained_at": datetime.now(timezone.utc).isoformat(),
    }

    # Прошлая модель на этом же test-сплите — честная база для гейта:
    # сравнение по метрикам из старого meta страдает от дрейфа данных
    # (test-выборки разных недель не совпадают).
    #
    # issue #106: если сравнение не удалось (feature-set поменялся и т.п.),
    # явно помечаем ошибку в meta вместо тихого пропуска — гейт (model_gate.py)
    # блокирует публикацию в этом случае, а не молча падает в слабый fallback.
    if old_model_path and Path(old_model_path).exists():
        try:
            old_model = CatBoostRegressor()
            old_model.load_model(str(old_model_path))
            y_old = np.expm1(old_model.predict(_old_model_pool(old_model, test_df, old_meta_path)))
            # Прошлая модель, переобученная на всех данных, уже видела начало
            # этого test-окна — на нём она выглядела бы лучше, чем есть, и гейт
            # отклонял бы честные ретрейны. Сравниваем обе модели только на
            # строках, появившихся после её данных (и не перевыставлениях
            # квартир, которые она видела под другим id).
            unseen = _unseen_by_old_model(raw_test, old_meta_path, history_before_dedup)
            clusters = building_groups(test_df).to_numpy()
            if unseen is not None:
                if int(unseen.sum()) < GATE_MIN_UNSEEN_ROWS:
                    raise ValueError(
                        f"в test {int(unseen.sum())} строк новее данных прошлой модели "
                        f"(нужно ≥ {GATE_MIN_UNSEEN_ROWS}) — сравнивать не на чем"
                    )
                y_true_g, y_model_g, y_old_g = y_true[unseen], y_model[unseen], y_old[unseen]
                clusters = clusters[unseen]
                metrics["model_vs_old"] = evaluate(y_true_g, y_model_g)
                metrics["old_model_rows"] = int(unseen.sum())
            else:
                y_true_g, y_model_g, y_old_g = y_true, y_model, y_old
            metrics["old_model"] = evaluate(y_true_g, y_old_g)
            logger.info("Старая модель на новом test: %s", json.dumps(metrics["old_model"]))
            if save:
                _save_gate_samples(
                    y_true_g, y_model_g, y_old_g, path=spec.gate_samples_path, clusters=clusters,
                )
        except Exception as exc:  # набор фичей мог измениться — гейт уходит в fail-closed
            metrics["old_model_error"] = str(exc)
            logger.warning("Не удалось оценить старую модель (%s): %s", old_model_path, exc)
        else:
            # Ширина/покрытие старого интервала на ЭТОМ ЖЕ test — для гейта
            # ширины. Не критично: нет старой квантильной модели или она не
            # оценилась — гейт возьмёт ширину из старой меты с предупреждением.
            try:
                old_interval = _old_interval_on_test(
                    old_quantile_path or _default_old_quantile_path(old_model_path),
                    old_meta_path, test_df, y_old,
                )
                if old_interval:
                    metrics["old_model_interval"] = old_interval
                    logger.info("Интервал старой модели на новом test: %s", json.dumps(old_interval))
            except Exception as exc:
                logger.warning("Не удалось оценить интервал старой модели: %s", exc)
    if save and refit_on_all:
        # В прод — модель на всех данных; ₸/м²-карты, пространственный
        # референс и типичные значения — от неё же, чтобы признаки на
        # инференсе считались так же, как при её обучении.
        final = fit_point_model(df, spec, iterations)
        model, ppsm_maps, spatial_ref = final.model, final.ppsm_maps, final.spatial_ref
        feature_defaults = _typical_values(final.train_df, spec)
        # Квантильную модель — тоже на всех данных. Раньше она оставалась от
        # калибровки (fit-часть train без calib и test) и отставала от точечной
        # на 25–35 дней свежих цен, а её признаки в проде считались по картам
        # и референсу финальной модели — не тем, на которых она училась.
        # Число деревьев — найденное early stopping'ом, масштаб CQR — из
        # калибровки выше (cqr_scale в мете): калибровке нужна отложенная
        # выборка, поэтому scale переносится на переобученную модель как есть —
        # тот же приём, что у точечной (метрики на модели без test, в прод —
        # модель на всех данных).
        q_iterations = int(interval_meta.get("quantile_best_iterations") or QUANTILE_ITERATIONS)
        quantile_model = _fit_multiquantile(
            Pool(final.train_df[features], final.train_df[TARGET], cat_features=cat_features),
            q_iterations,
        )
        interval_meta["final_fit"] = {"data": "train+test", "iterations": q_iterations}
        metrics["final_fit"] = {
            "data": "train+test",
            "n_rows": len(final.train_df),
            "best_iterations": final.best_iterations,
            # граница данных отгруженной модели — следующий ретрейн сравнивает
            # её с новой только на более свежих строках (_unseen_by_old_model)
            "max_first_seen": _max_first_seen(df),
        }
    logger.info("Метрики: %s", json.dumps(metrics, indent=2))

    if save:
        spec.models_dir.mkdir(parents=True, exist_ok=True)
        model.save_model(str(spec.model_path))
        quantile_model.save_model(str(spec.quantile_path))
        from krisha.spatial import save_spatial_ref

        save_spatial_ref(spatial_ref, spec.spatial_ref_path)
        spec.meta_path.write_text(json.dumps(
            {
                "deal": spec.deal,
                "features": features,
                "cat_features": cat_features,
                "metrics": metrics,
                "ppsm_maps": ppsm_maps,
                # точка «центра города» для dist_center_km — инференс берёт её
                # отсюда (features.model_center), а не из текущего config
                "city_center": list(ALMATY_CENTER),
                # типичные значения арендных признаков (медиана/мода train) —
                # подставляются, когда аренду оценивают для продажного лота,
                # у которого этих полей нет (krisha.rental_yield)
                **({"feature_defaults": feature_defaults} if feature_defaults else {}),
            },
            ensure_ascii=False, indent=2,
        ), encoding="utf-8")
        _save_shap_report(model, test_df, spec)
        # История метрик — тренд MAE/MAPE по переобучениям (мониторинг)
        try:
            from krisha.monitoring import append_metrics_history

            append_metrics_history(metrics, spec.metrics_history_path)
        except Exception as exc:
            logger.warning("Не удалось записать историю метрик: %s", exc)
        # Снапшот статистики рынка — деплой без БД отдаёт /api/stats из него
        # (статистика сайта — продажная, у аренды своей страницы нет).
        if not spec.is_rent:
            try:
                from krisha.stats import snapshot_stats
                snapshot_stats()
            except Exception as exc:
                logger.warning("Не удалось сохранить снапшот статистики: %s", exc)
        logger.info("Модель сохранена: %s", spec.model_path)
    return metrics


def _max_first_seen(df: pd.DataFrame) -> str | None:
    if "first_seen" not in df.columns:
        return None
    ts = pd.to_datetime(df["first_seen"], errors="coerce", utc=True).max()
    return None if pd.isna(ts) else ts.isoformat()


def _unseen_by_old_model(
    raw_test: pd.DataFrame, old_meta_path, history: pd.DataFrame | None = None
) -> np.ndarray | None:
    """Маска test-строк, которых прошлая модель не видела при обучении.

    None — сравнивать можно на всём test: у прошлой модели нет final_fit в мете
    (училась без test-окна, как до 10.2026) или у строк нет first_seen.

    history — все строки до дедупа (prepare_frame, но ДО dedup_relistings).
    «Свежая» по first_seen строка бывает перевыставлением квартиры, которую
    старая модель уже видела под другим id (на базе 24.10 — 11%+ свежих строк
    продажи): на ней старая выглядит лучше, чем есть, и сравнение смещено
    против новой. Такие строки — отпечаток встречается в истории с first_seen
    не позже отсечки старой модели — тоже исключаются. Нужна именно история до
    дедупа: дедуп оставляет у перевыставления только свежую запись, и старое
    появление квартиры из df уже пропало.
    """
    if not old_meta_path or not Path(old_meta_path).exists():
        return None
    meta = json.loads(Path(old_meta_path).read_text(encoding="utf-8"))
    cutoff = ((meta.get("metrics") or {}).get("final_fit") or {}).get("max_first_seen")
    if not cutoff or "first_seen" not in raw_test.columns:
        return None
    cutoff_ts = pd.Timestamp(cutoff)
    ts = pd.to_datetime(raw_test["first_seen"], errors="coerce", utc=True)
    unseen = (ts > cutoff_ts).to_numpy()
    if history is not None and "first_seen" in history.columns and len(history):
        hist_ts = pd.to_datetime(history["first_seen"], errors="coerce", utc=True)
        seen_fp = set(_fingerprints(history.loc[(hist_ts <= cutoff_ts).to_numpy()], "hist"))
        relisted = _fingerprints(raw_test, "gate").isin(seen_fp).to_numpy()
        n_relisted = int((unseen & relisted).sum())
        if n_relisted:
            logger.info(
                "Гейт: %d свежих строк test — перевыставления квартир, которые старая "
                "модель видела в обучении; исключаю из сравнения", n_relisted,
            )
        unseen = unseen & ~relisted
    return unseen


def _old_model_pool(old_model: CatBoostRegressor, test_df: pd.DataFrame, old_meta_path) -> Pool:
    """Тот же test, но в признаках, на которых училась прошлая модель.

    Колонки — по feature_names_ самой модели: раньше брался список НОВОЙ
    модели, и удалённый или переименованный признак ронял оценку старой
    («Feature X is present in model but not in pool») — гейт после этого
    отклонял бы каждый ретрейн. dist_center_km — от её точки центра (city_center
    из её меты; у мет до 10.2026 его нет — LEGACY_ALMATY_CENTER), иначе после
    смены центра старая модель видела бы чужие расстояния и гейт сравнивал
    бы нечестно.

    Признак, который старая модель знает, а новый build_features уже не
    считает (удалили вычисление колонки), раньше ронял оценку KeyError'ом →
    old_model_error → гейт блокировал КАЖДЫЙ следующий ретрейн, то есть
    удалить фичу было невозможно в принципе. Теперь такая колонка заполняется
    «пропуском» (NaN для числовых, MISSING_CAT для категориальных) с
    предупреждением: старая модель оценивается чуть хуже, чем есть, — это
    честная цена удаления признака, а не вечный блок.
    """
    from krisha.features import MISSING_CAT, dist_to_center, model_center

    df = test_df
    if old_meta_path and Path(old_meta_path).exists():
        old_center = model_center(json.loads(Path(old_meta_path).read_text(encoding="utf-8")))
        if old_center != tuple(ALMATY_CENTER):
            df = test_df.copy()
            df["dist_center_km"] = dist_to_center(df, old_center)
    names = list(old_model.feature_names_)
    cat_idx = set(old_model.get_cat_feature_indices())
    cat_names = {n for i, n in enumerate(names) if i in cat_idx}
    missing = [n for n in names if n not in df.columns]
    if missing:
        logger.warning(
            "Старая модель знает признаки, которых нет в новом наборе: %s — "
            "заполняю пропуском (NaN / %r)", missing, MISSING_CAT,
        )
        df = df.copy()
        for n in missing:
            df[n] = MISSING_CAT if n in cat_names else np.nan
    return Pool(df[names], cat_features=[n for n in names if n in cat_names])


def _typical_values(train_df: pd.DataFrame, spec: ModelSpec) -> dict:
    """Медианы числовых и моды категориальных арендных признаков train-части."""
    if not spec.is_rent:
        return {}
    from krisha.features import MISSING_CAT, RENT_CAT_EXTRA, RENT_NUM_EXTRA

    out: dict = {}
    for col in RENT_NUM_EXTRA:
        values = pd.to_numeric(train_df.get(col), errors="coerce").dropna()
        if len(values):
            out[col] = float(values.median())
    for col in RENT_CAT_EXTRA:
        values = train_df.get(col, pd.Series(dtype=str))
        values = values[values != MISSING_CAT]
        if len(values):
            out[col] = str(values.mode().iloc[0])
    return out


def _save_shap_report(model: CatBoostRegressor, test_df: pd.DataFrame, spec: ModelSpec = SALE) -> None:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import shap

        explainer = shap.TreeExplainer(model)
        sample = test_df[spec.all_features].sample(min(500, len(test_df)), random_state=RANDOM_STATE)
        shap_values = explainer.shap_values(
            Pool(sample, cat_features=list(spec.cat_features))
        )
        spec.shap_path.parent.mkdir(parents=True, exist_ok=True)
        shap.summary_plot(shap_values, sample, show=False)
        plt.tight_layout()
        plt.savefig(spec.shap_path, dpi=150)
        plt.close()
        logger.info("SHAP-отчёт: %s", spec.shap_path)
    except Exception as exc:  # SHAP не должен ронять обучение
        logger.warning("Не удалось построить SHAP-отчёт: %s", exc)
