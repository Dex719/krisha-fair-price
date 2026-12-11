"""Парсер карты Krisha: объявления из JSON `/a/ajax-map-list/`.

Детальные страницы `/a/show/<id>` закрыты SafeLine с 2026-11-02, но map-ajax
отдаёт по 20 объявлений на страницу: цену, комнаты, площадь, этаж/этажность
(в title), адрес, координаты, тип продавца, photos и `complexId`. Это
заменяет и выдачу, и деталку сразу: по карточке не нужен ни один запрос.

Модуль также собирает «наследование по адресу»: год постройки, тип дома и
потолки — свойства дома, а не квартиры. Они берутся из исторических
детальных строк той же базы (`title IS NOT NULL`) с тем же адресом. Поля
квартиры (ремонт, мебель, санузел, балкон, парковка) НЕ наследуются —
чужой ремонт в обучающей строке хуже пропуска.

Проверено на реальном map-ajax 2026-12-11.
"""

import json
import logging
import re
from typing import Any

from krisha.db import get_conn

logger = logging.getLogger(__name__)

FLOOR_TITLE_RE = re.compile(r"(\d+)\s*/\s*(\d+)\s*этаж")
# Номер дома — последнее слово адреса: «128», «153/30», «73А», «116/31-56».
# Без него ключ («мкр Гажайып») — микрорайон целиком, и наследование
# размазало бы свойства одного дома на десятки чужих. Такие адреса пропускаем.
HOUSE_NUMBER_RE = re.compile(r"^\d[\d/.\-]*[А-Яа-яA-Za-z]?$")
# Маркер происхождения строки: пишется в raw_params, чтобы обучение и
# мониторинг отличали карточные строки от исторических детальных.
CARD_SOURCE = "card"
# Свойства дома, которые можно честно взять у соседнего объявления того же
# адреса. Ключи — в словаре raw_params (см. features.RAW_PARAM_CAT_MAP).
INHERIT_RAW_KEYS = ("house.year", "flat.building", "ceiling", "map.complex", "flat.security")
INHERIT_FIELDS = ("year_built", "building_type", "ceiling")


def _parse_floor(title: str) -> tuple[int | None, int | None]:
    m = FLOOR_TITLE_RE.search(title)
    if not m:
        return None, None
    return int(m.group(1)), int(m.group(2))


def parse_map_adverts(
    payload: dict[str, Any],
    district: str | None = None,
    complex_names: dict[int, str] | None = None,
) -> dict[int, dict]:
    """JSON map-ajax → {id: listing-dict в словаре parse_detail()}.

    district — транслит района шарда (запрос уже отфильтрован по нему);
    complex_names — id ЖК → имя из локальной таблицы complexes.
    """
    adverts = payload.get("adverts") or {}
    values = adverts.values() if isinstance(adverts, dict) else adverts
    names = complex_names or {}
    out: dict[int, dict] = {}
    for adv in values:
        if not isinstance(adv, dict):
            continue
        try:
            lid = int(adv["id"])
        except (KeyError, TypeError, ValueError):
            continue
        title = adv.get("title") or ""
        floor, total_floors = _parse_floor(title)
        coords = adv.get("map") or {}
        area = adv.get("square")
        cid = adv.get("complexId")
        user_type = adv.get("userType")
        photos = adv.get("photos") or []
        raw: dict[str, Any] = {"_source": CARD_SOURCE}
        if floor is not None and total_floors is not None:
            raw["flat.floor"] = f"{floor} из {total_floors}"
        out[lid] = {
            "id": lid,
            "url": f"https://krisha.kz/a/show/{lid}",
            "title": title,
            "price": adv.get("price") if adv.get("hasPrice") else None,
            "rooms": adv.get("rooms"),
            "area": float(area) if area else None,
            "floor": floor,
            "total_floors": total_floors,
            "building_type": None,
            "year_built": None,
            "ceiling": None,
            "district": district,
            "microdistrict": None,  # чинится по координатам в features.resolve_zones
            "street": None,
            "house_num": None,
            "address_title": adv.get("addressTitle"),
            "complex_name": names.get(int(cid)) if cid else None,
            "lat": coords.get("lat"),
            "lon": coords.get("lon"),
            "user_type": user_type,
            "category": "novostroiki" if user_type == "complex" else "kvartiry",
            "description": None,
            "photos_count": len(photos),
            "raw_params": json.dumps(raw, ensure_ascii=False),
        }
    return out


def address_key(address_title: str | None) -> str:
    """Ключ дома: «Достык 128 — Березовая» → «достык 128».

    Krisha пишет к адресу ориентир через «—»; ориентир у разных объявлений
    одного дома разный, а сам адрес — один. Регистр и лишние пробелы
    нормализуем. Адрес без номера дома (чистый микрорайон) ключом не
    считается: иначе чужие дома делят одну строку наследования.
    """
    if not address_title:
        return ""
    head = str(address_title).split("—")[0]
    head = " ".join(head.lower().split())
    tokens = head.split()
    if not tokens or not HOUSE_NUMBER_RE.match(tokens[-1]):
        return ""
    return head


def build_address_lookup(db_path) -> dict[str, dict]:
    """Адрес дома → статические поля из самой свежей детальной строки.

    Наследование бесплатное: база уже содержит ~43k строк, собранных до
    закрытия `/a/show/`. Бережём только свойства дома, не квартиры.
    """
    lookup: dict[str, dict] = {}
    with get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT address_title, year_built, building_type, ceiling, raw_params "
            "FROM listings WHERE title IS NOT NULL AND address_title IS NOT NULL "
            "AND (year_built IS NOT NULL OR building_type IS NOT NULL "
            "OR ceiling IS NOT NULL OR raw_params IS NOT NULL) "
            "ORDER BY scraped_at DESC"
        ).fetchall()
    for address_title, year_built, building_type, ceiling, raw_params in rows:
        key = address_key(address_title)
        if not key:
            continue
        try:
            raw = json.loads(raw_params) if raw_params else {}
        except (TypeError, json.JSONDecodeError):
            raw = {}
        entry = lookup.setdefault(key, {"raw_static": {}})
        for field, value in (
            ("year_built", year_built),
            ("building_type", building_type),
            ("ceiling", ceiling),
        ):
            if entry.get(field) is None and value is not None:
                entry[field] = value
        for raw_key in INHERIT_RAW_KEYS:
            value = raw.get(raw_key)
            if raw_key not in entry["raw_static"] and value:
                entry["raw_static"][raw_key] = value
    logger.info("Наследование по адресу: %s домов-доноров", len(lookup))
    return lookup


def inherit_static(listing: dict, lookup: dict[str, dict]) -> dict:
    """Дополнить карточку статикой дома из исторической строки того же адреса."""
    donor = lookup.get(address_key(listing.get("address_title")))
    if not donor:
        return listing
    for field in INHERIT_FIELDS:
        if listing.get(field) is None and donor.get(field) is not None:
            listing[field] = donor[field]
    try:
        raw = json.loads(listing.get("raw_params") or "{}")
    except (TypeError, json.JSONDecodeError):
        raw = {}
    for raw_key, value in donor.get("raw_static", {}).items():
        raw.setdefault(raw_key, value)
    if not listing.get("complex_name") and raw.get("map.complex"):
        listing["complex_name"] = raw["map.complex"]
    listing["raw_params"] = json.dumps(raw, ensure_ascii=False)
    return listing
