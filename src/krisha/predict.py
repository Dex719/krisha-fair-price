"""Предсказание справедливой цены: по URL объявления или по готовому dict.

Вердикты: GOOD_DEAL (дешевле модели на >10%), OVERPRICED (дороже на >10%),
FAIR — в пределах ±10%.
"""

import json
import logging
import re
import sqlite3
import time
from collections.abc import Callable
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from catboost import CatBoostRegressor, Pool

from krisha.config import (
    ALMATY_BBOX,
    DB_PATH,
    MODEL_HI_PATH,
    MODEL_LO_PATH,
    MODEL_META_PATH,
    MODEL_PATH,
    MODEL_QUANTILE_PATH,
    RENT_DB_PATH,
    RENT_MODEL_META_PATH,
    RENT_MODEL_PATH,
    RENT_MODEL_QUANTILE_PATH,
    RENT_SPATIAL_REF_PATH,
    feature_vision,
)
from krisha.db import get_conn
from krisha.features import listing_to_frame, listings_to_frame, model_center
from krisha.geo import build_location_details
from krisha.interval import MIN_INTERVAL_WIDTH_LOG, finalize_interval
from krisha.scraping.client import PoliteClient, SourceUnavailable, StickyCookies
from krisha.scraping.detail_parser import parse_detail

logger = logging.getLogger(__name__)

# Куки удачной сессии пользовательского пути (веб, бот, /track) — одни на
# процесс: попав в ведро A, воркер в нём и остаётся, а не тянет жребий SafeLine
# на каждый запрос (.kiro/specs/safeline-468, §7).
USER_COOKIES = StickyCookies()

class InvalidListingUrl(ValueError):
    """Ссылка не похожа на объявление krisha.kz — ошибка ПОЛЬЗОВАТЕЛЯ.

    Отдельный тип нужен, чтобы api/app.py отдавал 422 с текстом только на
    неё. Раньше ловился любой ValueError, и внутренние сбои (например
    JSONDecodeError на битом model_meta.json — подкласс ValueError) тоже
    превращались в 422 с сырым текстом исключения наружу.
    """


class ListingNotFound(RuntimeError):
    """krisha ответила 404: объявления нет — скорее всего, его сняли с продажи.

    Не наш сбой и не отказ источника: /api/predict отвечает 404 с понятным
    текстом, а не 502 «Не удалось обработать объявление» (фронт на него писал
    «Сервис сейчас не отвечает»). Подкласс RuntimeError — всё, что ловит его
    (например, /track в боте), продолжает работать (.kiro/specs/predict-edge-listings).
    """


class ListingOutsideAlmaty(ValueError):
    """Объявление не из Алматы: обе модели учились только на городе, и оценка
    квартиры в Астане или пригороде была бы цифрой с потолка.

    Ошибка ввода, а не наш сбой — /api/predict отвечает 422 с текстом
    (OUTSIDE_ALMATY), бот пишет его как есть. В отличие от InvalidListingUrl
    кэшируется негативным кэшем калитки: город у объявления не поменяется,
    а повторная ссылка не должна снова идти на krisha.
    """


OUTSIDE_ALMATY = "Оцениваем только квартиры в Алматы, а это объявление из другого города"


class DailyRentNotSupported(ValueError):
    """Посуточная аренда: модель аренды знает только помесячные цены, и сутки
    против месяца дали бы ложный вердикт. Ошибка ввода — 422 с текстом
    DAILY_RENT; как и чужой город, кэшируется негативным кэшем калитки."""


DAILY_RENT = "Посуточную аренду не оцениваем — только продажу и аренду на месяц и дольше"

KRISHA_URL_RE = re.compile(r"krisha\.kz/a/show/(\d+)")
KRISHA_SHOW_BASE = "https://krisha.kz/a/show/"
VERDICT_THRESHOLD = 0.10  # ±10% — справедливая цена

USER_TYPE_RU = {
    "owner": "Собственник",
    "agent": "Специалист",
    "specialist": "Специалист",
    "company": "Компания",
    "builder": "Застройщик",
    "complex": "Жилой комплекс",
}
RENT = "arenda"

# (подпись, ключ в raw_params) — extras со страницы объявления
EXTRA_PARAMS_RU = [
    ("Ремонт", "flat.renovation"),
    ("Санузел", "flat.toilet"),
    ("Балкон", "flat.balcony"),
    ("Парковка", "flat.parking"),
    ("Мебель", "live.furniture"),
    ("Безопасность", "flat.security"),
]
# Те же сведения на арендных страницах лежат под своими ключами
RENT_EXTRA_PARAMS_RU = [
    ("Ремонт", "flat.rent_renovation"),
    ("Мебель", "live.furniture"),
    ("Что есть в квартире", "flat.facilities"),
    ("Мебель в квартире", "flat.furniture"),
    ("Кому сдаётся", "who_match"),
    ("Санузел", "separated_toilet"),
    ("Ванная", "bathroom"),
    ("Окна", "window_side"),
    ("Безопасность", "flat.security"),
]


def build_details(listing: dict[str, Any], deal: str = "prodazha") -> list[dict[str, str]]:
    """Характеристики объявления для карточки на фронте: [{label, value}, ...]."""
    from krisha.stats import DISTRICT_RU  # здесь, чтобы не плодить циклы импортов

    try:
        raw = json.loads(listing.get("raw_params") or "{}")
    except json.JSONDecodeError:
        raw = {}

    floor, total = listing.get("floor"), listing.get("total_floors")
    area = listing.get("area")
    ceiling = listing.get("ceiling")
    district = listing.get("district")
    category = listing.get("category")

    rent = deal == RENT
    extra = RENT_EXTRA_PARAMS_RU if rent else EXTRA_PARAMS_RU
    items: list[tuple[str, Any]] = [
        ("Комнаты", listing.get("rooms")),
        ("Площадь", f"{area:g} м²" if area else None),
        ("Этаж", f"{floor} из {total}" if floor and total else floor),
        ("Год постройки", listing.get("year_built")),
        ("Тип дома", listing.get("building_type")),
        ("Потолки", f"{ceiling:g} м" if ceiling else None),
        ("Район", DISTRICT_RU.get(district, district) if district else None),
        ("Микрорайон", listing.get("microdistrict")),
        ("Жилой комплекс", listing.get("complex_name")),
        *((label, raw.get(key)) for label, key in extra),
        ("Арендодатель" if rent else "Продавец", USER_TYPE_RU.get(listing.get("user_type") or "")),
        # у аренды categoryAlias всегда «kvartiry» — новостройку от вторички не отличить
        ("Категория", None if rent else
         "Новостройка" if category == "novostroiki" else "Вторичка" if category else None),
    ]
    return [{"label": label, "value": str(value)} for label, value in items if value not in (None, "")]


# (подпись, ключ в справочнике ЖК) — блок «О доме»
COMPLEX_PARAMS_RU = [
    ("Застройщик", "developer"),
    ("Класс жилья", "housing_class"),
    ("Год сдачи", "completion_year"),
    ("Статус", "construction_status"),
    ("Материал", "material"),
    ("Этажность", "max_floors"),
    ("Квартир в ЖК", "apartments_count"),
]


def build_complex_details(listing: dict[str, Any]) -> list[dict[str, str]]:
    """Блок «О доме» из справочника ЖК (этап 2). Нет ЖК в базе → пустой список."""
    from krisha.complexes import load_complex_lookup, lookup_complex_attrs

    try:
        raw = json.loads(listing.get("raw_params") or "{}")
    except json.JSONDecodeError:
        raw = {}
    name = raw.get("map.complex") or listing.get("complex_name")
    attrs = lookup_complex_attrs(name, load_complex_lookup())
    if not attrs:
        return []
    return [
        {"label": label, "value": str(attrs[key])}
        for label, key in COMPLEX_PARAMS_RU
        if attrs.get(key) not in (None, "")
    ]


@lru_cache(maxsize=2)  # продажа + аренда
def load_model(deal: str = "prodazha") -> tuple[CatBoostRegressor, dict]:
    path, meta_path = (RENT_MODEL_PATH, RENT_MODEL_META_PATH) if deal == RENT else (MODEL_PATH, MODEL_META_PATH)
    if not path.exists():
        raise FileNotFoundError(
            f"Модель не найдена: {path}. Сначала обучи: python scripts/train.py --deal {deal}"
        )
    model = CatBoostRegressor()
    model.load_model(str(path))
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    return model, meta


class _LegacyQuantilePair:
    """Миграционный фолбэк (issue #132): до следующего retrain на проде ещё
    может лежать старая пара model_lo/model_hi (раздельные Quantile-модели),
    а не новая MODEL_QUANTILE_PATH. Обёртка имитирует интерфейс
    MultiQuantile-модели (`.predict(pool)` → `(n, 2)`), чтобы остальной код
    (predict_from_listing/_apply_cqr) не знал о разнице форматов."""

    def __init__(self, model_lo: CatBoostRegressor, model_hi: CatBoostRegressor) -> None:
        self._lo = model_lo
        self._hi = model_hi

    def predict(self, pool: Pool) -> np.ndarray:
        lo = np.asarray(self._lo.predict(pool))
        hi = np.asarray(self._hi.predict(pool))
        return np.column_stack([lo, hi])


@lru_cache(maxsize=2)  # продажа + аренда
def load_interval_models(deal: str = "prodazha") -> CatBoostRegressor | _LegacyQuantilePair | None:
    """MultiQuantile-модель (issue #132: одна модель q10+q90 вместо
    model_lo/model_hi) для доверительного интервала цены. `model.predict(pool)`
    возвращает `(n, 2)`: столбец 0 = q10 (lo), столбец 1 = q90 (hi).

    Пока model_quantile.cbm не появился (ждём ближайший еженедельный
    retrain — issue #132 меняет только пайплайн обучения, старые
    опубликованные веса остаются на диске до тех пор), используем старую
    пару model_lo/model_hi через `_LegacyQuantilePair`, чтобы прод не терял
    доверительный интервал и не падал на плоский вердикт ±10%. None — только
    если вообще нет ни новой, ни старой модели (совсем свежий деплой без
    интервала). У аренды легаси-пары нет — только MultiQuantile."""
    if deal == RENT:
        if not RENT_MODEL_QUANTILE_PATH.exists():
            return None
        quantile_model = CatBoostRegressor()
        quantile_model.load_model(str(RENT_MODEL_QUANTILE_PATH))
        return quantile_model
    if MODEL_QUANTILE_PATH.exists():
        quantile_model = CatBoostRegressor()
        quantile_model.load_model(str(MODEL_QUANTILE_PATH))
        return quantile_model
    if MODEL_LO_PATH.exists() and MODEL_HI_PATH.exists():
        model_lo = CatBoostRegressor()
        model_lo.load_model(str(MODEL_LO_PATH))
        model_hi = CatBoostRegressor()
        model_hi.load_model(str(MODEL_HI_PATH))
        return _LegacyQuantilePair(model_lo, model_hi)
    return None


def _verdict(actual: float, fair: float) -> str:
    """Легаси-вердикт по плоскому порогу ±10% (когда нет интервала)."""
    diff = (actual - fair) / fair
    if diff <= -VERDICT_THRESHOLD:
        return "GOOD_DEAL"
    if diff >= VERDICT_THRESHOLD:
        return "OVERPRICED"
    return "FAIR"


def _verdict_interval(actual: float, low: float, high: float) -> str:
    """Вердикт по доверительному интервалу: «выгодно/дорого» — только когда
    цена объявления выходит ЗА интервал. Внутри — FAIR («в пределах рынка»).
    Это убирает «вердикт-в-шуме»: ярлык даём лишь при сигнале сильнее погрешности."""
    if actual < low:
        return "GOOD_DEAL"
    if actual > high:
        return "OVERPRICED"
    return "FAIR"


# Группы коллинеарных признаков: для человека это один смысл, а модель видит
# его в нескольких колонках (год постройки и возраст дома — одно число с
# разным знаком). Без слияния карточка показывала две одинаковые «Возраст дома»
# с одной подсказкой, а топ-5 терял место под настоящий пятый фактор. Вклады
# SHAP аддитивны, поэтому вклад группы — сумма вкладов её признаков; топ-N
# выбирается уже по группам. Ключ группы — признак, который фронт (NAMES в
# static/index.html) и бот (bot.FEATURE_RU) уже умеют подписывать.
FACTOR_GROUPS: dict[str, tuple[str, ...]] = {
    "building_age": ("year_built", "building_age"),
    "floor": ("floor", "floor_ratio", "is_first_floor", "is_last_floor"),
    # target-encoding района/микрорайона — та же «локация по названию»
    "district": ("district", "district_ppsm", "microdistrict", "microdistrict_ppsm"),
    "lat": ("lat", "lon"),  # обе — «Расположение на карте»
    "security_count": ("security_count", "has_security_guard", "has_intercom", "has_video_surveillance"),
    # is_new_building выводится из category (+ возраст дома и тип продавца)
    "is_new_building": ("is_new_building", "category"),
    # аренда
    "toilet": ("toilet", "bathroom", "toilet_count"),
    "balcony": ("balcony", "balcony_n", "loggia_n"),
    "furniture": ("furniture", "n_furniture_items"),
}
_FEATURE_GROUP = {member: key for key, members in FACTOR_GROUPS.items() for member in members}


def shap_contributions(model: CatBoostRegressor, pool: Pool) -> tuple[np.ndarray, float]:
    """SHAP-вклады первой строки пула и базовое значение модели (log-пространство).

    CatBoost кладёт базу (expected value — средний ответ модели на обучении)
    последним столбцом; база + сумма вкладов = сырой ответ модели, то есть
    log1p(справедливой цены). Почему Approximate — см. `top_factors`.
    """
    row = model.get_feature_importance(pool, type="ShapValues", shap_calc_type="Approximate")[0]
    return np.asarray(row[:-1], dtype=float), float(row[-1])


def merge_factor_groups(shap_vals: Any, features: list[str]) -> dict[str, float]:
    """{фактор: суммарный вклад} — коллинеарные признаки свёрнуты в FACTOR_GROUPS."""
    merged: dict[str, float] = {}
    for name, value in zip(features, shap_vals, strict=True):
        key = _FEATURE_GROUP.get(name, name)
        merged[key] = merged.get(key, 0.0) + float(value)
    return merged


def _top_merged(merged: dict[str, float], n: int = 5) -> list[dict]:
    order = sorted(merged, key=lambda k: abs(merged[k]), reverse=True)
    return [{"feature": k, "impact": merged[k]} for k in order[:n] if abs(merged[k]) > 1e-9]


def top_factors(model: CatBoostRegressor, pool: Pool, features: list[str], n: int = 5) -> list[dict]:
    """Топ-факторы цены для конкретного объявления через SHAP-значения CatBoost.

    Коллинеарные признаки сливаются в один фактор ДО выбора топ-N
    (FACTOR_GROUPS): пользователь видит N разных факторов, а не два «Возраста дома».

    issue #118 — что НЕ сработало и почему: пробовал завести кэшированный
    `shap.TreeExplainer` (лежит на процесс, как `load_model()`), в расчёте, что
    он один раз строит какую-то background-статистику и переиспользует её.
    По факту `shap`-обёртка для CatBoost-моделей сама лишь делегирует в тот
    же `model.get_feature_importance(pool, type="ShapValues")` (см.
    `shap/explainers/_tree.py:633` — "thanks to the CatBoost team..."), так что
    per-request стоимость не меняется вообще (замерено: 45.5ms что напрямую,
    что через кэшированный explainer, на синтетической модели 500 деревьев ×
    depth 8) — а новый прямой рантайм-зависимый `shap` (+ numba/llvmlite/
    scikit-learn, ~40+ МБ) на 2 vCPU free tier того не стоит. Реальный рычаг —
    `shap_calc_type="Approximate"` (метод Saabas, single-ordering): то же само
    API, эмпирически ~2.7x быстрее (45ms → ~18ms на той же синтетике). Разница
    не бесплатна: это не точный Shapley (см. предупреждение в доке shap про
    approximate — переоценивает вклад нижних сплитов), и в спот-проверке на
    5 строках порядок топ-5 факторов иногда менялся местами (1 позиция из 5).
    Если для карточки "почему цена такая" это неприемлемо — сообщи, откачу
    на `shap_calc_type="Regular"` (тогда #118 остаётся без реального фикса,
    честно об этом в PR).
    """
    shap_vals, _ = shap_contributions(model, pool)
    return _top_merged(merge_factor_groups(shap_vals, features), n)


def _round_price(value: float, deal: str = "prodazha") -> float:
    """Продажу округляем до 10 тыс ₸, аренду (₸/мес) — до тысячи: 10 тыс. от
    300 тыс. — это 3%, заметная доля ошибки самой модели."""
    return round(value, -3 if deal == RENT else -4)


def _money_per_log_unit(fair_price: float, base_price: float | None) -> float:
    """Сколько тенге стоит единица SHAP-вклада (log-пространство).

    Модель отвечает y = b + Σsᵢ, цена = expm1(y), «типичная квартира» —
    expm1(b). Разность цен (1+F) − (1+B) = e^y − e^b раскладывается по
    факторам точно, если каждый вклад умножить на логарифмическое среднее
    L = (e^y − e^b) / (y − b): Σ sᵢ·L = F − B (LMDI-разложение). L лежит между
    1+B и 1+F, при y → b стремится к e^b — деления на ноль нет.

    Раньше вклад считался как F·(1 − e^{−s}) — «насколько дешевле без этого
    фактора». Такие вклады не складываются: на реальных лотах их сумма
    расходилась с F − B на 10–30%, и «база + вклады» не давали оценку.
    base_price=None (база неизвестна) — множитель итоговой цены 1+F.
    """
    hi = float(np.log1p(fair_price))
    if base_price is None:
        return float(np.exp(hi))
    lo = float(np.log1p(base_price))
    if abs(hi - lo) < 1e-9:
        return float(np.exp(lo))
    return float((np.exp(hi) - np.exp(lo)) / (hi - lo))


def _with_money_impact(
    factors: list[dict], fair_price: float, deal: str = "prodazha", base_price: float | None = None
) -> list[dict]:
    """Переводит SHAP-вклад из log-пространства в понятные % и тенге.

    Модель предсказывает log1p(price), поэтому вклад s фактора — это
    множитель exp(s) к цене: impact_pct = (exp(s) - 1) * 100. В деньгах —
    доля разницы «оценка − типичная квартира» (base_price), см.
    `_money_per_log_unit`: вклады всех факторов в сумме дают ровно эту разницу.
    """
    scale = _money_per_log_unit(fair_price, base_price)
    for f in factors:
        s = f["impact"]
        f["impact_pct"] = round(float(np.expm1(s)) * 100, 1)
        f["impact_tenge"] = _round_price(float(s * scale), deal)
    return factors


def explain_price(
    shap_vals: Any, base_log: float, features: list[str], fair_price: float,
    deal: str = "prodazha", n: int = 5,
) -> tuple[list[dict], float, float]:
    """(top_factors, factors_base, factors_other) для карточки.

    factors_base — «типичная квартира»: базовое значение модели в деньгах
    (₸, у аренды ₸/мес). factors_other — вклад всех факторов, не вошедших в
    топ. Все три величины округлены как цена, и остаток считается ПОСЛЕ
    округления: base + Σ impact_tenge + other == округлённая fair_price
    ровно, без «пропавших» 10 тысяч.
    """
    base_price = float(np.expm1(base_log))
    factors = _with_money_impact(
        _top_merged(merge_factor_groups(shap_vals, features), n), fair_price, deal, base_price
    )
    base_rounded = _round_price(base_price, deal)
    other = _round_price(fair_price, deal) - base_rounded - sum(f["impact_tenge"] for f in factors)
    return factors, base_rounded, _round_price(other, deal)


def _with_hints(
    listing: dict[str, Any], factors: list[dict], deal: str = "prodazha",
    facts: dict[str, Any] | None = None,
) -> list[dict]:
    """Подсказки со статистикой рынка к каждому фактору (fail-soft).

    Только для продажи: подсказки считаются по продажной базе и написаны для
    покупателя («от 2.8 м потолки — премиальный признак»), аренде они врут.
    facts — строка фич модели (класс жилья, застройщик, новостройка): по ним
    подсказка подстраивается под объявление, а не противоречит ему.
    """
    if deal == RENT:
        return factors
    try:
        from krisha.factor_hints import build_factor_hints

        return build_factor_hints(listing, factors, facts)
    except Exception:  # noqa: BLE001
        logger.exception("factor hints failed")
        return factors


def _apply_cqr(lo_raw: float, hi_raw: float, interval_meta: dict[str, Any]) -> tuple[float, float]:
    """Расширяет сырой квантильный интервал [lo_raw, hi_raw] (log-цена) по CQR
    и возвращает (log_lo, log_hi).

    Два формата меты, оба должны поддерживаться (issue #105 доработка,
    обратная совместимость с уже опубликованной прод-моделью):
    - новый, нормированный: `cqr_scale` — множитель ширины интервала,
      `[lo, hi] -> [lo - scale*width, hi + scale*width]`. Тот же расчёт, что
      train.py использует при подсчёте `coverage_test`, так что метрика
      гейта совпадает с тем, что реально видит пользователь.
    - старый, у уже опубликованной модели (до ближайшего retrain её meta
      этот PR не переписывает): `cqr_offset_log` — фиксированный лог-сдвиг,
      `[lo, hi] -> [lo - offset, hi + offset]`. Если считать отсутствие
      `cqr_scale` как `scale=0`, интервал резко сузится и вердикты станут
      агрессивнее сразу после деплоя, до ближайшего retrain — поэтому явно
      откатываемся на старую формулу, а не молчаливый scale=0.
    """
    if "cqr_scale" in interval_meta:
        scale = float(interval_meta["cqr_scale"])
        width = max(hi_raw - lo_raw, MIN_INTERVAL_WIDTH_LOG)
        log_lo = lo_raw - scale * width
        log_hi = hi_raw + scale * width
    else:
        offset = float(interval_meta.get("cqr_offset_log", 0.0))
        log_lo = lo_raw - offset
        log_hi = hi_raw + offset
    return max(min(log_lo, 30.0), -30.0), max(min(log_hi, 30.0), -30.0)


def _price_pool(
    pool: Pool,
    actual_prices: list[Any],
    meta: dict[str, Any],
    model: CatBoostRegressor,
    deal: str = "prodazha",
) -> list[dict[str, Any]]:
    """Цена, интервал и вердикт для N строк пула — одна формула на всех.

    Карточка (`_predict_from_listing`) зовёт её для одной строки, алерты
    (`predict_listings_batch`) — для пачки. Вынесено, чтобы формула интервала и
    вердикта не разъехалась между ними (.kiro/specs/rescrape-post-steps, FR-4).
    Значения неокруглённые: округляет вызывающий, как показывает.
    """
    fair_prices = np.expm1(np.asarray(model.predict(pool), dtype=float))
    # Доверительный интервал: MultiQuantile-модель (issue #132) + CQR-сдвиг из меты.
    quantile_model = load_interval_models(deal)
    quantile_pred = quantile_model.predict(pool) if quantile_model is not None else None
    interval_meta = meta.get("metrics", {}).get("interval", {})
    rows = []
    for i, actual in enumerate(actual_prices):
        fair_price = float(fair_prices[i])
        fair_low = fair_high = None
        if quantile_pred is not None:
            lo_raw, hi_raw = float(quantile_pred[i][0]), float(quantile_pred[i][1])
            log_lo, log_hi = _apply_cqr(lo_raw, hi_raw, interval_meta)
            fair_low, fair_high = finalize_interval(
                fair_price, float(np.expm1(log_lo)), float(np.expm1(log_hi))
            )
        if actual and quantile_pred is not None:
            verdict = _verdict_interval(actual, fair_low, fair_high)
        elif actual:
            verdict = _verdict(actual, fair_price)
        else:
            verdict = None
        rows.append(
            {"fair_price": fair_price, "fair_low": fair_low, "fair_high": fair_high, "verdict": verdict}
        )
    return rows


def _location_details_with_pin_note(listing: dict[str, Any]) -> list[dict[str, str]]:
    """Блок «Локация» + бейдж «координаты примерные», если точка — метка ЖК."""
    from krisha.zones import approximate_pin_note

    lat, lon = listing.get("lat"), listing.get("lon")
    items = build_location_details(lat, lon)
    note = approximate_pin_note(lat, lon)
    if note is not None:
        items.append(note)
    return items


def predict_from_listing(
    listing: dict[str, Any],
    live_vision: bool = True,
    conn: sqlite3.Connection | None = None,
    deal: str | None = None,
    record: bool = True,
) -> dict[str, Any]:
    """issue #110: `conn` — необязательное уже открытое SQLite-соединение,
    переданное вызывающим кодом (`predict_from_url`/`api/app.py`). Если None,
    открываем и закрываем его сами — этот путь остаётся рабочим и для прямых
    вызовов (тесты, `alerts.find_good_deals`), просто без экономии на числе
    соединений. Раньше на один запрос уходило ~8 отдельных `get_conn()`
    (llm_flags кэш, price_history, days_on_market, liquidity, vision-кэш,
    analogs, log_prediction) — теперь один на всю функцию.

    `deal` — продажа или аренда; None — определить по объявлению
    (krisha.rent.detect_deal). От него зависят модель, база рынка и подписи.

    `record=False` — не писать предикт в лог predictions: оценка по нашей же
    базе (predict_from_db) не меняет базу ни строкой."""
    if deal is None:
        from krisha.rent import detect_deal

        deal = detect_deal(listing)
    if conn is None:
        with get_conn(RENT_DB_PATH if deal == RENT else DB_PATH) as new_conn:
            return _predict_from_listing(listing, live_vision, new_conn, deal, record)
    return _predict_from_listing(listing, live_vision, conn, deal, record)


def _predict_from_listing(
    listing: dict[str, Any],
    live_vision: bool,
    conn: sqlite3.Connection,
    deal: str = "prodazha",
    record: bool = True,
) -> dict[str, Any]:
    rent = deal == RENT
    model, meta = load_model(deal)
    features = meta["features"]

    from krisha.spatial import load_spatial_ref

    df = listing_to_frame(
        listing,
        ppsm_maps=meta.get("ppsm_maps"),
        spatial_ref=load_spatial_ref(RENT_SPATIAL_REF_PATH) if rent else load_spatial_ref(),
        center=model_center(meta),
    )
    # Район/микрорайон, восстановленные по OSM-зонам, показываем и в карточке
    from krisha.features import MISSING_CAT

    for col in ("district", "microdistrict"):
        val = df[col].iloc[0]
        if not listing.get(col) and isinstance(val, str) and val != MISSING_CAT:
            listing = {**listing, col: val}
    pool = Pool(df[features], cat_features=meta["cat_features"])
    actual = listing.get("price")
    priced = _price_pool(pool, [actual], meta, model, deal)[0]
    fair_price, verdict = priced["fair_price"], priced["verdict"]
    fair_low, fair_high = priced["fair_low"], priced["fair_high"]
    # Подселение / комната: цена за койку, а оценка — за квартиру целиком.
    # Сравнивать их нельзя — вердикт снимаем, карточка предупреждает.
    room_share = False
    if rent:
        from krisha.rent import is_room_share

        room_share = is_room_share(listing.get("description"))
        if room_share:
            verdict = None
    shap_vals, base_log = shap_contributions(model, pool)
    factors, factors_base, factors_other = explain_price(
        shap_vals, base_log, features, fair_price, deal
    )
    result = {
        "deal": deal,
        "price_period": "month" if rent else None,
        "room_share": room_share,
        "listing_id": listing.get("id"),
        "url": listing.get("url"),
        "title": listing.get("title"),
        "address": listing.get("address_title"),
        "actual_price": actual,
        "fair_price": _round_price(fair_price, deal),
        "fair_price_low": _round_price(fair_low, deal) if fair_low is not None else None,
        "fair_price_high": _round_price(fair_high, deal) if fair_high is not None else None,
        "verdict": verdict,
        # Подселение: цена за койку против оценки квартиры — процент бессмыслен,
        # а от него считаются и «похожие по цене», и «подозрительно дёшево».
        "diff_pct": (
            round((actual - fair_price) / fair_price * 100, 1) if actual and not room_share else None
        ),
        "top_factors": _with_hints(listing, factors, deal, facts=df.iloc[0].to_dict()),
        # Точка отсчёта вкладов: «типичная квартира» модели (её базовое
        # значение) и сумма факторов вне топа. factors_base + Σ impact_tenge +
        # factors_other == fair_price — «все факторы снижают, а оценка выше
        # цены» перестаёт быть загадкой: снижают от типичной квартиры.
        "factors_base": factors_base,
        "factors_other": factors_other,
        "details": build_details(listing, deal),
        "complex_details": build_complex_details(listing),
        "location_details": _location_details_with_pin_note(listing),
        "photos": (listing.get("photos") or [])[:12],
        "description": (listing.get("description") or None),
    }
    # Этап 4: сигналы рынка — история цены и ликвидность (копятся рескрейпом)
    from krisha.market import days_on_market, liquidity_estimate, price_history_points

    result["price_history"] = price_history_points(listing.get("id"), conn=conn)
    result["days_on_market"] = days_on_market(listing.get("id"), conn=conn)
    # diff_pct подмешивает «срок продажи» по ценовой полосе: похожие по цене
    result["liquidity"] = liquidity_estimate(
        listing.get("district"), listing.get("rooms"), result.get("diff_pct"), conn=conn
    )

    # Продажа: если сдавать — какая аренда и доходность (модель аренды на
    # этом же лоте). Fail-soft: без модели аренды блок просто не показывается.
    result["rental_yield"] = None
    if not rent:
        from krisha.rental_yield import estimate as estimate_rental_yield

        try:
            result["rental_yield"] = estimate_rental_yield(listing, actual or fair_price)
        except Exception:  # noqa: BLE001 — доходность не должна ломать оценку
            logger.exception("rental yield failed")

    # issue #157: предупреждение о подозрительно низкой цене — от НИЖНЕЙ
    # ГРАНИЦЫ интервала, а не от точечной оценки. Граница откалибрована CQR
    # под фактическое покрытие, то есть «ниже неё» — проверяемое утверждение,
    # а не выдуманный порог в процентах. days_on_market посчитан выше.
    from krisha.scam import assess_scam_risk

    result["scam_risk"] = None if room_share else assess_scam_risk(
        result.get("fair_price_low"),
        result.get("actual_price"),
        result.get("days_on_market"),
    )

    # Оценка ремонта по фото — за фича-флагом (issue #157): вклад в точность
    # не измерен, а каждый показ это живой запрос к Gemini Vision прямо на
    # пользовательском пути. Вернуть, когда абляция покажет измеримый вклад.
    if feature_vision():
        from krisha.vision import assess_renovation

        try:
            result["renovation"] = assess_renovation(listing, live=live_vision, conn=conn)
        except Exception:  # noqa: BLE001 — фото-анализ не должен ломать оценку
            logger.exception("vision failed")
            result["renovation"] = None
    else:
        result["renovation"] = None

    # Аналоги: похожие активные объявления из базы (kNN по фичам, fail-soft)
    from krisha.analogs import find_analogs

    try:
        result["analogs"] = find_analogs(listing, conn=conn)
    except Exception:  # noqa: BLE001 — аналоги не должны ломать оценку
        logger.exception("analogs failed")
        result["analogs"] = []

    # issue #157: LLM-бейджи описания убраны с пользовательского пути целиком.
    # Абляция на честном сплите показала, что как фичи они УХУДШАЮТ модель
    # (R² 0.79 → 0.76), в неё они не идут, и оставались только украшением
    # карточки — ценой похода в Gemini на каждый предикт, кэша в SQLite
    # (который всё равно стирался при каждом рестарте Space) и отдельного
    # эндпоинта с догрузкой на фронте. Модуль krisha.llm_flags и пакетный
    # scripts/analyze_flags.py оставлены для офлайн-абляции: условие возврата
    # — измеримый вклад на rolling-origin backtest (#158).

    # issue #128: логируем каждый предикт (пользовательский через
    # predict_from_url, канальный через alerts.find_good_deals — оба
    # заходят сюда) — без этого нельзя проверить, работают ли вердикты:
    # через месяц сравниваем price drift/days-on-market по verdict.
    if not record:
        return result
    from krisha.db import log_prediction

    try:
        log_prediction(
            listing.get("id"),
            result.get("fair_price"),
            result.get("fair_price_low"),
            result.get("fair_price_high"),
            result.get("verdict"),
            # версия с префиксом сделки: долговечный лог общий у двух моделей
            f"{RENT}:{meta.get('metrics', {}).get('trained_at')}" if rent
            else meta.get("metrics", {}).get("trained_at"),
            conn=conn,
        )
    except Exception:  # noqa: BLE001 — лог предикта не должен ломать оценку
        logger.exception("log_prediction failed")
    return result


def predict_listings_batch(listings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Пакетная оценка для алертов: только цена, интервал, вердикт и diff_pct.

    Карточке (`predict_from_listing`) нужны SHAP, подсказки, рынок и аналоги —
    это ~0.5–0.75 с на лот. Алертам из всего этого нужен вердикт: на окне в
    6 тыс. лотов поштучная карточка шла час с лишним и 2026-09-20 не дала
    ночному проходу залить базу (.kiro/specs/rescrape-post-steps). Здесь фичи
    собираются одним DataFrame, CatBoost вызывается по разу на пачку, а формула
    та же `_price_pool` — значения совпадают с карточкой, включая округление.
    Порядок результатов = порядок `listings`. В `predictions` не пишет: это
    делает вызывающий одной транзакцией (`db.log_predictions`).
    """
    if not listings:
        return []
    model, meta = load_model()
    from krisha.spatial import load_spatial_ref

    df = listings_to_frame(
        listings, ppsm_maps=meta.get("ppsm_maps"), spatial_ref=load_spatial_ref(),
        center=model_center(meta),
    )
    pool = Pool(df[meta["features"]], cat_features=meta["cat_features"])
    priced = _price_pool(pool, [listing.get("price") for listing in listings], meta, model)
    model_version = meta.get("metrics", {}).get("trained_at")
    results = []
    for listing, row in zip(listings, priced, strict=True):
        actual, fair_price = listing.get("price"), row["fair_price"]
        results.append({
            "listing_id": listing.get("id"),
            "fair_price": round(fair_price, -4),
            "fair_price_low": round(row["fair_low"], -4) if row["fair_low"] is not None else None,
            "fair_price_high": round(row["fair_high"], -4) if row["fair_high"] is not None else None,
            "verdict": row["verdict"],
            "diff_pct": round((actual - fair_price) / fair_price * 100, 1) if actual else None,
            "model_version": model_version,
        })
    return results


def user_client(
    timeout: "float | httpx.Timeout | None" = None,
    on_attempt: "Callable[[str], None] | None" = None,
) -> PoliteClient:
    """PoliteClient пользовательского пути: веб, бот (/track) и прогрев сессии.

    Одна точка настроек вместо копий: 3 попытки с короткими паузами (человек
    ждёт ответа), отказ источника — исключением (503, а не 502), сессия — из
    липкого хранилища процесса (.kiro/specs/safeline-468, §7).
    """
    return PoliteClient(
        delay_range=(0.5, 1.0),
        # 3, а не 2: каждая попытка после SafeLine идёт со СВЕЖЕЙ сессией —
        # единственное, что его лечит. С двумя попытками мерили ~40% отказов.
        max_retries=3,
        throttle_wait_s=2.0,
        # 0.5, а не дефолтная секунда: между попытками и так стоит delay_range,
        # суммарно 1.0–1.5 с — та пауза, на которой замер дал 8/8. Больше нельзя:
        # 3 × (1 с паузы + 5 с таймаута) + 2 × 1 с упиралось бы в PREDICT_WAIT_S=20,
        # и худший случай уезжал бы в «сервис перегружен» вместо «источник не пускает».
        challenge_wait_s=0.5,
        raise_on_challenge=True,
        timeout=timeout,
        # Сессия начинается с кук последнего удачного запроса процесса (ведро A);
        # исходы попыток — в /api/metrics через on_attempt.
        cookie_store=USER_COOKIES,
        on_attempt=on_attempt,
    )


def is_almaty(listing: dict[str, Any]) -> bool:
    """Объявление из Алматы? Решает город со страницы krisha (address.city:
    «Almaty», у Астаны «Astana», у пригородов — свой город). Нет города —
    координаты в ALMATY_BBOX. Нет ни того, ни другого — не отказываем:
    проверить нечем, а потерять живое объявление Алматы хуже."""
    city = str(listing.get("city") or "").strip().lower()
    if city:
        return city in ("almaty", "алматы")
    try:
        lat, lon = float(listing["lat"]), float(listing["lon"])
    except (KeyError, TypeError, ValueError):
        return True
    return (
        ALMATY_BBOX["lat_min"] <= lat <= ALMATY_BBOX["lat_max"]
        and ALMATY_BBOX["lon_min"] <= lon <= ALMATY_BBOX["lon_max"]
    )


def _delisted_at(conn: sqlite3.Connection, listing_id: Any) -> str | None:
    """Когда краулер пометил объявление снятым (is_active = 0), иначе None."""
    try:
        row = conn.execute(
            "SELECT is_active, delisted_at FROM listings WHERE id = ?", (int(listing_id),)
        ).fetchone()
    except (sqlite3.Error, TypeError, ValueError):
        return None
    if row is None or row[0] != 0:
        return None
    return row[1] or ""


# Запасной путь, когда krisha не отдаёт страницу объявления: с 2026-11-02
# SafeLine закрыл /a/show/ для всех наших IP, а выдача открыта
# (docs/ai-graph/incidents/2026-11-02-prod-smoke-red.md). Оцениваем по своей
# базе, но только строку с полями, которые заполняет ТОЛЬКО детальная страница
# (parse_detail): выдача пишет лишь id/url/price (db.SIGHTING_UPSERT_SQL), и по
# такой строке модель оценивала бы пустое место. Год постройки страница продажи
# отдаёт всегда (в базе 24.10 — у всех 18 684 докачанных лотов), а у аренды
# krisha его почти не показывает (2% строк): требовать его там — оставить
# аренду без запасного пути.
DB_FALLBACK_FIELDS = ("rooms", "area", "lat", "lon")
DB_FALLBACK_FIELDS_SALE = (*DB_FALLBACK_FIELDS, "year_built")


def db_fallback_fields(deal: str) -> tuple[str, ...]:
    """Поля, без которых строку базы нельзя оценить вместо страницы объявления."""
    return DB_FALLBACK_FIELDS if deal == RENT else DB_FALLBACK_FIELDS_SALE


def db_fallback_sql(deal: str) -> str:
    """То же SQL-условием — для выбора демо-лотов (api/app.py:_demo_pool)."""
    return " AND ".join(f"{col} IS NOT NULL" for col in db_fallback_fields(deal))


# Предохранитель живой загрузки: после отказа источника (SafeLine, блок,
# таймауты) новые id отказывают сразу, без сетевой попытки. Свой у каждого
# uvicorn-воркера — это нормально: худший случай — одна лишняя попытка на воркер.
SOURCE_DOWN_TTL_S = 600.0
_source_down_until = 0.0


def _mark_source_down() -> None:
    global _source_down_until
    _source_down_until = time.monotonic() + SOURCE_DOWN_TTL_S


def _db_row(db_path: Path, listing_id: int) -> dict[str, Any] | None:
    # Нет файла — не создаём на его месте пустую базу (sqlite3.connect создаёт).
    if not Path(db_path).exists():
        return None
    try:
        with get_conn(db_path) as conn:
            row = conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()
    except (sqlite3.Error, OverflowError):
        logger.warning("predict: строку %s в %s не прочитать", listing_id, db_path, exc_info=True)
        return None
    return dict(row) if row is not None else None


def _data_as_of(row: dict[str, Any]) -> str | None:
    """На какую дату верны данные строки, YYYY-MM-DD.

    last_seen — когда рескрейп в последний раз видел лот в выдаче: тем же
    проходом он обновляет и цену с карточки выдачи, а характеристики квартиры
    не стареют. scraped_at (последняя докачка страницы) — только если
    last_seen пуст (миграция заполняет его из scraped_at).
    """
    for col in ("last_seen", "scraped_at"):
        raw = row.get(col)
        if not raw:
            continue
        try:
            return date.fromisoformat(str(raw)[:10]).isoformat()
        except ValueError:
            continue
    return None


def predict_from_db(listing_id: int) -> dict[str, Any] | None:
    """Оценка по строке нашей базы — когда krisha не отдала страницу объявления.

    None — строки нет или в ней нет полей детальной страницы
    (db_fallback_fields): вызывающий отвечает отказом источника, как раньше.
    Ни сети, ни живого vision, и базу не меняет ничем: ни upsert, ни лога
    предикта. Результат помечен source="db" и data_as_of (см. _data_as_of).
    """
    from krisha.db import find_duplicate_id, listing_fingerprint
    from krisha.rent import detect_deal, is_daily_rent

    row, deal = _db_row(DB_PATH, listing_id), "prodazha"
    # До слежки за арендой /track писал аренду в базу продажи — такие строки
    # там есть (bot._track_listing_meta). Аренду оцениваем по базе аренды.
    if row is None or detect_deal(row) == RENT:
        row, deal = _db_row(RENT_DB_PATH, listing_id), RENT
    if row is None or any(row.get(col) is None for col in db_fallback_fields(deal)):
        return None
    # Фото в базе не хранятся; deal — как у parse_detail, чтобы дальше не гадать.
    listing = {**row, "deal": deal, "photos": []}
    # Те же отказы, что у живого пути: в базу такие лоты не попадают, но
    # оценка не должна зависеть от того, откуда пришли данные.
    if not is_almaty(listing):
        raise ListingOutsideAlmaty(OUTSIDE_ALMATY)
    if deal == RENT and is_daily_rent(listing):
        raise DailyRentNotSupported(DAILY_RENT)
    with get_conn(RENT_DB_PATH if deal == RENT else DB_PATH) as conn:
        result = predict_from_listing(
            listing, live_vision=False, conn=conn, deal=deal, record=False
        )
        result["delisted_at"] = _delisted_at(conn, listing_id)
        result["duplicate_of"] = None
        try:
            result["duplicate_of"] = find_duplicate_id(
                listing_fingerprint(listing), listing_id, conn=conn
            )
        except Exception:  # noqa: BLE001 — дубль не должен ломать оценку
            logger.warning("predict: поиск дубля по базе не удался", exc_info=True)
    result["source"] = "db"
    result["data_as_of"] = _data_as_of(row)
    return result


def predict_from_url(
    url: str,
    live_vision: bool = True,
    timeout: "float | httpx.Timeout | None" = None,
    on_attempt: "Callable[[str], None] | None" = None,
) -> dict[str, Any]:
    match = KRISHA_URL_RE.search(url)
    if not match:
        raise InvalidListingUrl("Ожидается ссылка вида https://krisha.kz/a/show/<id>")
    # Защита от SSRF: не ходим по сырому пользовательскому URL (можно подсунуть
    # http://169.254.169.254/krisha.kz/a/show/1 — подстрока пройдёт проверку).
    # Берём только id и собираем канонический адрес сами, как в боте.
    url = KRISHA_SHOW_BASE + match.group(1)
    listing_id = int(match.group(1))
    # С 2026-11-02 /a/show/ закрыт SafeLine'ом: живая попытка стоила ~7.5 с и
    # заканчивалась отказом, а строка в базе отвечает за 0.2–1 с. Поэтому
    # сначала база, живая загрузка — только для id, которых в базе нет.
    # Цена в базе свежая на last_seen (сбор с карты обновляет её каждую ночь),
    # ответ помечен source="db" + data_as_of.
    result = predict_from_db(listing_id)
    if result is not None:
        return result
    # Источник только что отказал — не ждём его снова ~7 с на каждый новый id.
    if time.monotonic() < _source_down_until:
        raise SourceUnavailable(
            "Источник недавно отказал — живую загрузку пропускаем "
            f"(повтор через {SOURCE_DOWN_TTL_S:.0f} с после отказа)"
        )
    # Короткий бюджет: это пользовательский запрос, а не краулер. Мало
    # ограничить ретраи (403/429 отдаются быстро) — нужен и короткий сетевой
    # таймаут: на ПОВИСШЕМ коннекте два ретрая по REQUEST_TIMEOUT=30 с давали
    # больше минуты на один запрос. timeout прокидывает вызывающий
    # (predict_gate.user_timeout: 5 с всего, 3 с на connect). Остальные
    # настройки пользовательского клиента — в user_client.
    try:
        with user_client(timeout=timeout, on_attempt=on_attempt) as client:
            html = client.get(url)
    except SourceUnavailable:
        # Строки в базе нет (проверили выше) — отказ, как раньше; следующие
        # новые id в ближайшие SOURCE_DOWN_TTL_S секунд отказывают сразу.
        _mark_source_down()
        raise
    if html is None:
        # С raise_on_challenge любой отказ источника поднимает SourceUnavailable,
        # так что None здесь значит ровно одно — 404: объявления нет.
        raise ListingNotFound("Объявление не найдено — возможно, его уже сняли с публикации")
    listing = parse_detail(html, url)
    if listing is None:
        raise RuntimeError("Не удалось распарсить объявление")
    # До оценки и до записи в базу: чужой город не должен ни получить вердикт,
    # ни осесть в базе Алматы.
    if not is_almaty(listing):
        raise ListingOutsideAlmaty(OUTSIDE_ALMATY)
    # issue #110: одно SQLite-соединение на весь HTTP-запрос — предикт
    # (llm_flags/market/vision/analogs/log_prediction) и последующие
    # find_duplicate_id/upsert_listing переиспользуют его вместо каждый
    # своего get_conn().
    from krisha.db import find_duplicate_id, listing_fingerprint, price_bounds_for, upsert_listing
    from krisha.rent import detect_deal, is_daily_rent

    # Аренда и продажа — разные базы: рынок, аналоги, история и дубли ищем в
    # базе своей сделки, туда же кладём проверенную ссылку (со своими
    # границами цены — продажные отбраковали бы любую аренду).
    deal = detect_deal(listing)
    if deal == RENT and is_daily_rent(listing):
        raise DailyRentNotSupported(DAILY_RENT)
    with get_conn(RENT_DB_PATH if deal == RENT else DB_PATH) as conn:
        # Снято ли объявление по нашей базе — до записи: страница у krisha ещё
        # открывается (архив), но из выдачи оно пропало. Оценку отдаём, а карточка
        # честно говорит, что объявление уже снято.
        delisted_at = _delisted_at(conn, listing.get("id"))
        result = predict_from_listing(listing, live_vision=live_vision, conn=conn, deal=deal)
        result["delisted_at"] = delisted_at
        # Каждая проверенная ссылка пополняет базу (fail-soft: read-only FS и т.п.)
        result["duplicate_of"] = None
        try:
            result["duplicate_of"] = find_duplicate_id(
                listing_fingerprint(listing), int(listing["id"]), conn=conn
            )
            upsert_listing({**listing, "source": "user"}, conn=conn, price_bounds=price_bounds_for(deal))
        except Exception:  # noqa: BLE001 — сохранение не должно ломать оценку
            logger.warning("predict: не удалось сохранить объявление в базу", exc_info=True)
    result["source"] = "live"
    result["data_as_of"] = None
    return result
