"""Центральная конфигурация проекта. Всё, что можно подкрутить — здесь."""

import os as _os
from pathlib import Path

# --- Пути ---------------------------------------------------------------
ROOT_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT_DIR / "data"
MODELS_DIR = ROOT_DIR / "models"
REPORTS_DIR = ROOT_DIR / "reports"
DB_PATH = DATA_DIR / "krisha.db"
# Аренда: отдельная база с той же схемой — не трогает продажный пайплайн,
# все функции db.py принимают db_path (модель аренды и «купить vs снимать» — этап 2)
RENT_DB_PATH = DATA_DIR / "krisha_rent.db"
MODEL_PATH = MODELS_DIR / "model.cbm"
# issue #132: одна MultiQuantile-модель (q10+q90 разом) вместо двух
# отдельных Quantile-моделей — квантили гарантированно не пересекаются,
# обучение быстрее. train.py больше НЕ пишет MODEL_LO_PATH/MODEL_HI_PATH.
MODEL_QUANTILE_PATH = MODELS_DIR / "model_quantile.cbm"
# Легаси-пути (до issue #132) — держим только как источник для миграционного
# фолбэка в predict.load_interval_models(): model_quantile.cbm появится лишь
# после ближайшего retrain, а до этого прод должен продолжать отдавать
# интервал по уже опубликованным старым моделям, а не падать на плоский
# ±10%. Удалить вместе с фолбэком, когда retrain подтвердит новую модель.
MODEL_LO_PATH = MODELS_DIR / "model_lo.cbm"
MODEL_HI_PATH = MODELS_DIR / "model_hi.cbm"
MODEL_META_PATH = MODELS_DIR / "model_meta.json"
# issue #106: APE-пары (новая/старая модель на одном test-сплите) для
# парного бутстрепа в scripts/model_gate.py — пишется только когда есть
# честное сравнение (train() запущен с --compare-old и старая модель
# оценилась без ошибок).
MODEL_GATE_SAMPLES_PATH = MODELS_DIR / "model_gate_samples.json"
COMPLEXES_SNAPSHOT_PATH = MODELS_DIR / "complexes.json"
OSM_POIS_SNAPSHOT_PATH = MODELS_DIR / "osm_pois.json"
OSM_ZONES_SNAPSHOT_PATH = MODELS_DIR / "osm_zones.json"
SPATIAL_REF_PATH = MODELS_DIR / "spatial_ref.json"

# История метрик ретрейнов (тренд MAE/MAPE, krisha.monitoring)
METRICS_HISTORY_PATH = MODELS_DIR / "metrics_history.jsonl"

# Модель аренды (₸/мес) — те же артефакты в своём каталоге, чтобы ретрейн
# одной модели не мог перезаписать файлы другой (см. krisha.model_spec).
RENT_MODELS_DIR = MODELS_DIR / "rent"
RENT_MODEL_PATH = RENT_MODELS_DIR / "model.cbm"
RENT_MODEL_QUANTILE_PATH = RENT_MODELS_DIR / "model_quantile.cbm"
RENT_MODEL_META_PATH = RENT_MODELS_DIR / "model_meta.json"
RENT_MODEL_GATE_SAMPLES_PATH = RENT_MODELS_DIR / "model_gate_samples.json"
RENT_SPATIAL_REF_PATH = RENT_MODELS_DIR / "spatial_ref.json"
RENT_METRICS_HISTORY_PATH = RENT_MODELS_DIR / "metrics_history.jsonl"

# --- Парсинг ------------------------------------------------------------
BASE_URL = "https://krisha.kz"
SEARCH_URL = f"{BASE_URL}/prodazha/kvartiry/almaty/"

# --- Шардирование выдачи (этап 4: полное покрытие рескрейпом) -------------
# Общая выдача по Алматы показывает ~44к объявлений, но пагинация обрезается
# на 1000 страницах (~20к), а обход по 400 страниц покрывал лишь «популярные»
# ~7-8к. Дробим выдачу на шарды «район × комнаты» — каждый шард целиком
# влезает в свою пагинацию, суммарно покрываем почти весь город, и delisted
# становится честным.
ALMATY_DISTRICT_SLUGS = {
    "Алатауский": "almaty-alatauskij",
    "Алмалинский": "almaty-almalinskij",
    "Ауэзовский": "almaty-aujezovskij",
    "Бостандыкский": "almaty-bostandykskij",
    "Жетысуский": "almaty-zhetysuskij",
    "Медеуский": "almaty-medeuskij",
    "Наурызбайский": "almaty-nauryzbajskiy",  # именно -iy: слаг с -ij не существует
    "Турксибский": "almaty-turksibskij",
}
# Значения фильтра das[live.rooms][]: 1/2/3 отдельно, «4+» = 4 и 5 (5 = «5 и более»)
ROOM_SHARDS = {
    "1к": ("1",),
    "2к": ("2",),
    "3к": ("3",),
    "4к+": ("4", "5"),
}

# Транслит krisha.kz (колонка listings.district) → русское название района.
# Каноничная копия живёт здесь (config — листовой модуль), stats.py и другие
# реэкспортируют отсюда, чтобы не плодить расходящиеся копии маппинга.
DISTRICT_RU = {
    "Almalinskiy_r-n": "Алмалинский",
    "Alatauskiy_r-n": "Алатауский",
    "Auezovskiy_r-n": "Ауэзовский",
    "Bostandykskiy_r-n": "Бостандыкский",
    "Zhetysuskiy_r-n": "Жетысуский",
    "Medeuskiy_r-n": "Медеуский",
    "Nauryzbayskiy_r-n": "Наурызбайский",
    "Turksibskiy_r-n": "Турксибский",
}
# Обратный маппинг для карты: шард называется по-русски («Алатауский 1к»),
# а в listings.district лежит транслит krisha («Alatauskiy_r-n»).
DISTRICT_TRANSLIT = {ru: translit for translit, ru in DISTRICT_RU.items()}


def listing_shard_label(district: str | None, rooms: int | None) -> str | None:
    """Шард «район × комнаты» лота по его детальным полям, None если не мапится.

    Фильтры выдачи по району и комнатам непересекаются, поэтому (district,
    rooms) детальной страницы однозначно определяют шард — это не оценка,
    а точная атрибуция (issue #166, бэкфилл listing_shards для лотов, у
    которых детали уже есть). «4к+» по ROOM_SHARDS = 4 и «5 и более»,
    поэтому rooms >= 4. Лоты вне 8 районов Алматы (district не из
    DISTRICT_RU) шарда не имеют: в выдачу шардов они не попадают.
    """
    ru = DISTRICT_RU.get(district or "")
    if ru is None or rooms is None:
        return None
    room_label = {1: "1к", 2: "2к", 3: "3к"}.get(int(rooms), "4к+")
    return f"{ru} {room_label}"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
def _env_float(name: str, default: str) -> float:
    """float из env с пустой строкой как «не задано» (issue #152).

    Воркфлоу выставляет env плейсхолдером input'а (`KRISHA_DELAY_MIN:
    "${{ github.event.inputs.delay_min }}"`) — без значения input'а это
    ПУСТАЯ строка, и float("") валил бы импорт модуля до любой диагностики.
    Пустое/пробельное значение читаем как дефолт: пустой input = «используй
    пресет режима».
    """
    raw = _os.environ.get(name)
    if raw is None or not raw.strip():
        return float(default)
    return float(raw)


# Бережный режим: пауза между запросами (секунды, случайная в диапазоне).
# Можно переопределить через env: KRISHA_DELAY_MIN / KRISHA_DELAY_MAX.
REQUEST_DELAY_RANGE = (
    _env_float("KRISHA_DELAY_MIN", "2.0"),
    _env_float("KRISHA_DELAY_MAX", "4.0"),
)
REQUEST_TIMEOUT = 30.0
MAX_RETRIES = 3

# --- Модель -------------------------------------------------------------
# Центр Алматы — пересечение Абая/Достык (те же линии, что у «золотого
# квадрата» в features.GOLDEN_SQUARE_BOUNDS). Фича "расстояние до центра"
# и подсказка «до центра ~N км».
ALMATY_CENTER = (43.2399, 76.9570)
# До 10.2026 здесь стояла точка ~4.9 км западнее (комментарий тоже говорил
# «Абая/Достык», а долгота была не та). Модели, обученные тогда, выучили
# расстояние именно до неё: точку центра модель хранит в мете (city_center),
# а у старых мет её нет — для них берётся эта (features.model_center).
LEGACY_ALMATY_CENTER = (43.2398, 76.8898)

# Фильтры адекватности данных (квартиры в Алматы, продажа)
PRICE_MIN = 5_000_000        # ₸
PRICE_MAX = 1_500_000_000    # ₸
# Аренда: цена — ₸/месяц, порядок величины другой. Проверять арендную цену
# продажным контрактом нельзя: PRICE_MIN=5 млн отбраковывает вообще любую
# аренду, из-за чего цены в krisha_rent.db переставали обновляться совсем.
RENT_PRICE_MIN = 20_000      # ₸/мес
RENT_PRICE_MAX = 10_000_000  # ₸/мес
AREA_MIN = 10.0              # м²
AREA_MAX = 500.0             # м²
PPSM_MIN = 100_000           # ₸/м² — ниже почти наверняка мусор
PPSM_MAX = 5_000_000         # ₸/м²
# Аренда, ₸/м² в месяц: те же ~0.15×..7× медианы (~5 800), что 100k..5M у продажи
RENT_PPSM_MIN = 1_000
RENT_PPSM_MAX = 40_000

# issue #104/#108: грубый bbox Алматы (город + пригороды с запасом) — координаты
# за его пределами почти всегда чужой город (Астана, Шымкент...) в базе из-за
# битого парсинга/ручного ввода, а не реальный Алматы.
ALMATY_BBOX = {
    "lat_min": 42.95,
    "lat_max": 43.50,
    "lon_min": 76.55,
    "lon_max": 77.25,
}

# issue #103: сколько объявлений должно сидеть на одной (округлённой) точке,
# чтобы считать её меткой ЖК, а не координатой конкретной квартиры. Раньше
# жило только в krisha.zones (тянет numpy/pandas) — вынесено сюда, чтобы
# db.py (лёгкий, на hot path API) мог посчитать coords_approx при upsert без
# тяжёлых зависимостей; krisha.zones импортирует значение отсюда же.
SHARED_PIN_MIN = 5

# issue #104: сколько дней после delisted_at ещё доверяем последней цене в
# train (лот снят с продажи недавно — цена ещё рыночная; снят месяцы назад —
# устарела, но is_active было бы слишком строго и выкинуло бы половину истории).
STALE_DELISTED_DAYS = 90

# issue #156: сколько дней между «видели лот живым» (last_seen) и «пометили
# снятым» (delisted_at) ещё считаем нормальной работой детектора снятий.
#
# Рескрейп ходит раз в сутки и снимает после DELIST_AFTER_DAYS = 3 дней
# отсутствия в выдаче, поэтому штатный лаг 3–4 дня — замер по проду даёт
# медиану ровно 4.0 при полном отсутствии значений между 4 и 20. Лаг больше
# порога означает, что лот не наблюдался этот отрезок: момент ухода с рынка
# неизвестен, а delisted_at говорит лишь о том, когда МЫ заметили пропажу.
#
# Порог общий намеренно. Он отвечает на один вопрос — «доверяем ли мы этому
# снятию» — и оба потребителя обязаны отвечать одинаково: иначе снятие с
# лагом 6 дней оказывается достаточно достоверным, чтобы отправить
# подписчику «🏁 Снято с продажи», но недостаточно — чтобы попасть в
# статистику срока продажи. Потребители: tracking.py (алерты /track) и
# market.py (оценка ликвидности).
MAX_TRUSTED_DELIST_LAG_DAYS = 7

RANDOM_STATE = 42

# --- Фича-флаги -----------------------------------------------------------
# issue #157: за флагом то, чей вклад в качество оценки не измерен. Дефолт —
# ВЫКЛЮЧЕНО: непроверенная фича на пользовательском пути стоит денег (поход
# в Gemini на каждый предикт), времени ответа и доверия — если она врёт,
# врёт вся карточка.
#
# Читаются функцией, а не константой на импорте: значение должно меняться
# перезапуском Space без пересборки образа, а тесты — подменять его
# monkeypatch'ем окружения, не перезагружая модуль.
FEATURE_VISION_ENV = "FEATURE_VISION"      # оценка ремонта по фото (Gemini Vision)
FEATURE_FORECAST_ENV = "FEATURE_FORECAST"  # прогноз цен на 3–6 месяцев

_TRUTHY = {"1", "true", "yes", "on"}


def _feature_enabled(env_name: str) -> bool:
    return _os.environ.get(env_name, "0").strip().lower() in _TRUTHY


def feature_vision() -> bool:
    """Оценка ремонта по фото. Выключена: вклад в точность не измерен, а
    каждый показ — живой запрос к Gemini Vision на пользовательском пути."""
    return _feature_enabled(FEATURE_VISION_ENV)


def feature_forecast() -> bool:
    """Прогноз цен на 3–6 месяцев. Выключен: истории меньше двух месяцев, и
    сбор за это время дважды прерывался. Полугодовой горизонт не показывался
    вообще никогда — на него просто нет данных."""
    return _feature_enabled(FEATURE_FORECAST_ENV)
