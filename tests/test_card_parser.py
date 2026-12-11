"""Тесты карточного сбора (map-ajax) и наследования статики по адресу."""

import json

import pytest

from krisha.config import ALMATY_DISTRICT_SLUGS, ROOM_SHARDS
from krisha.db import get_conn, init_db, upsert_listing
from krisha.scraping import rescrape
from krisha.scraping.card_parser import (
    address_key,
    build_address_lookup,
    inherit_static,
    parse_map_adverts,
)
from krisha.scraping.rescrape import map_shard_urls, sweep

ADDRESS = "Достык 128 — Березовая"


@pytest.fixture(autouse=True)
def _isolate_history(tmp_path, monkeypatch):
    monkeypatch.setattr(rescrape, "DATA_DIR", tmp_path)


def _advert(lid=900001, **over):
    adv = {
        "id": lid,
        "hasPrice": True,
        "price": 50_000_000,
        "title": "2-комнатная квартира · 72 м² · 5/9 этаж",
        "addressTitle": ADDRESS,
        "userType": "owner",
        "square": 72,
        "rooms": 2,
        "complexId": 7,
        "map": {"lat": 43.23, "lon": 76.95},
        "photos": [{"src": "a"}, {"src": "b"}, {"src": "c"}],
        "status": "live",
    }
    adv.update(over)
    return adv


def _payload(adverts, next_page=False):
    pager = (
        '<a class="paginator__btn paginator__btn--next" href="?page=2">2</a>'
        if next_page else ""
    )
    return {"adverts": {str(a["id"]): a for a in adverts}, "pager": pager, "page": 1}


def test_parse_map_adverts_maps_all_available_fields():
    out = parse_map_adverts(
        _payload([_advert()]),
        district="Bostandykskiy_r-n",
        complex_names={7: "ЖК Тест"},
    )
    listing = out[900001]
    assert listing["price"] == 50_000_000
    assert listing["rooms"] == 2
    assert listing["area"] == 72
    assert (listing["floor"], listing["total_floors"]) == (5, 9)
    assert listing["district"] == "Bostandykskiy_r-n"
    assert listing["address_title"] == ADDRESS
    assert listing["complex_name"] == "ЖК Тест"
    assert listing["lat"] == 43.23 and listing["lon"] == 76.95
    assert listing["photos_count"] == 3
    raw = json.loads(listing["raw_params"])
    assert raw["_source"] == "card"
    assert raw["flat.floor"] == "5 из 9"


def test_map_shard_urls_cover_same_shards():
    shards = map_shard_urls("prodazha")
    assert len(shards) == len(ALMATY_DISTRICT_SLUGS) * len(ROOM_SHARDS) == 32
    assert all("/a/ajax-map-list/map/prodazha/kvartiry/" in u for _, u in shards)
    assert any("das[live.rooms][]=4&das[live.rooms][]=5" in u for _, u in shards)
    assert all("/arenda/" in u for _, u in map_shard_urls("arenda"))


def _seed_detailed(db, lid=111):
    upsert_listing({
        "id": lid,
        "url": f"https://krisha.kz/a/show/{lid}",
        "title": "старая детальная",
        "price": 40_000_000,
        "address_title": "Достык 128 — Лучшее предложение",
        "year_built": 2008,
        "building_type": "монолитный",
        "ceiling": 3.0,
        "raw_params": json.dumps({
            "house.year": "2008",
            "flat.building": "монолитный",
            "ceiling": "3 м",
            "flat.renovation": "свежий ремонт",
            "flat.security": "охрана, домофон",
        }, ensure_ascii=False),
    }, db)


def test_address_inheritance_takes_static_but_not_apartment_fields(tmp_path):
    db = tmp_path / "test.db"
    init_db(db)
    _seed_detailed(db)
    lookup = build_address_lookup(db)

    card = parse_map_adverts(
        _payload([_advert(lid=900001)]), complex_names={7: "ЖК Тест"}
    )[900001]
    inherit_static(card, lookup)

    assert card["year_built"] == 2008
    assert card["building_type"] == "монолитный"
    assert card["ceiling"] == 3.0
    raw = json.loads(card["raw_params"])
    assert raw["house.year"] == "2008"
    assert raw["flat.security"] == "охрана, домофон"
    assert "flat.renovation" not in raw  # чужой ремонт не наследуем
    assert card["complex_name"] == "ЖК Тест"  # из complexId, не из наследования


class FakeMapClient:
    def __init__(self, pages):
        self.pages = pages
        self.requested = []

    def get(self, url, headers=None):
        self.requested.append((url, headers))
        return self.pages.get(url, json.dumps(_payload([])))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


def test_sweep_map_fills_new_listing_and_inherits_static(tmp_path, monkeypatch):
    db = tmp_path / "test.db"
    init_db(db)
    _seed_detailed(db)
    first_url = map_shard_urls()[0][1]
    client = FakeMapClient({first_url: json.dumps(_payload([_advert()]))})
    monkeypatch.setattr(rescrape, "PoliteClient", lambda **_kw: client)

    stats = sweep(max_pages=1, db_path=db, collector="map")

    assert stats["collector"] == "map"
    assert stats["found_in_search"] == 1
    assert stats["new_listings"] == 1
    assert stats["cards_filled"] == 1
    assert len(stats["failed_shards"]) == 31
    with get_conn(db) as conn:
        row = conn.execute(
            "SELECT price, floor, total_floors, area, year_built, building_type, "
            "district, raw_params FROM listings WHERE id = 900001"
        ).fetchone()
    assert row[:6] == (50_000_000, 5, 9, 72.0, 2008, "монолитный")
    assert row[6] == "Alatauskiy_r-n"
    raw = json.loads(row[7])
    assert raw["_source"] == "card"
    assert raw["house.year"] == "2008"


def test_sweep_map_does_not_overwrite_historical_raw_params(tmp_path, monkeypatch):
    db = tmp_path / "test.db"
    init_db(db)
    _seed_detailed(db, lid=900001)
    first_url = map_shard_urls()[0][1]
    advert = _advert(lid=900001, price=55_000_000)
    client = FakeMapClient({first_url: json.dumps(_payload([advert]))})
    monkeypatch.setattr(rescrape, "PoliteClient", lambda **_kw: client)

    sweep(max_pages=1, db_path=db, collector="map")

    with get_conn(db) as conn:
        price, raw = conn.execute(
            "SELECT price, raw_params FROM listings WHERE id = 900001"
        ).fetchone()
    assert price == 55_000_000  # цена обновилась штатным путём known_seen
    raw = json.loads(raw)
    assert raw["flat.renovation"] == "свежий ремонт"
    assert "_source" not in raw  # карточка не переписала исторические детали


def test_address_key_ignores_landmark_suffix():
    assert address_key("Достык 128 — Березовая") == "достык 128"
    assert address_key("  ДОСТЫК   128 ") == "достык 128"
    assert address_key("Кульджинский тракт 153/30 — Бухтарминская") == (
        "кульджинский тракт 153/30"
    )
    # Без номера дома (микрорайон/перекрёсток) наследование запрещено.
    assert address_key("мкр Гажайып") == ""
    assert address_key("Богенбай батыра — Айманова") == ""
    assert address_key(None) == ""


# --- 2026-12: правки продавца у уже детальных строк с карточки -------------


def _seed_full(db, lid=900001):
    upsert_listing({
        "id": lid,
        "url": f"https://krisha.kz/a/show/{lid}",
        "title": "детальная",
        "price": 50_000_000,
        "rooms": 2,
        "area": 70.0,
        "floor": 4,
        "total_floors": 9,
        "district": "Bostandykskiy_r-n",
        "address_title": ADDRESS,
        "lat": 43.23,
        "lon": 76.95,
        "photos_count": 3,
        "description": "детальное описание",
        "raw_params": json.dumps({"flat.renovation": "свежий ремонт"}, ensure_ascii=False),
    }, db)


def _row(db, lid=900001):
    with get_conn(db) as conn:
        return dict(conn.execute(
            "SELECT rooms, area, floor, total_floors, lat, lon, photos_count, description, "
            "raw_params, fingerprint FROM listings WHERE id = ?", (lid,)
        ).fetchone())


def test_sweep_map_refreshes_seller_edits_of_known_rows(tmp_path, monkeypatch):
    db = tmp_path / "test.db"
    init_db(db)
    _seed_full(db)
    fp_before = _row(db)["fingerprint"]
    first_url = map_shard_urls()[0][1]
    # Продавец поправил площадь и этаж; координаты сдвинуты на ~10 м — шум.
    advert = _advert(square=72, map={"lat": 43.2301, "lon": 76.95})
    client = FakeMapClient({first_url: json.dumps(_payload([advert]))})
    monkeypatch.setattr(rescrape, "PoliteClient", lambda **_kw: client)

    stats = sweep(max_pages=1, db_path=db, collector="map")

    row = _row(db)
    assert (row["area"], row["floor"], row["total_floors"]) == (72.0, 5, 9)
    assert (row["lat"], row["lon"]) == (43.23, 76.95)  # шум метки не пишем
    assert row["description"] == "детальное описание"
    assert json.loads(row["raw_params"]) == {"flat.renovation": "свежий ремонт"}
    assert row["fingerprint"] != fp_before  # отпечаток дублей пересчитан
    assert stats["cards_filled"] == 0
    assert stats["cards_refreshed"] == {"floor": 1, "area": 1, "rows": 1}


def test_card_refresh_skips_implausible_values(tmp_path):
    db = tmp_path / "test.db"
    init_db(db)
    _seed_full(db)
    card = parse_map_adverts(_payload([_advert(
        title="2-комнатная квартира · 72 м² · 12/9 этаж",  # этаж выше этажности
        square=3,  # площадь вне диапазона
        rooms=2,
        map={"lat": 51.1, "lon": 71.4},  # Астана
    )]))

    with get_conn(db) as conn:
        counts = rescrape.refresh_known_from_cards(conn, card)

    assert counts == {}
    row = _row(db)
    assert (row["area"], row["floor"], row["lat"]) == (70.0, 4, 43.23)


def test_card_refresh_moves_coords_beyond_tolerance(tmp_path):
    db = tmp_path / "test.db"
    init_db(db)
    _seed_full(db)
    card = parse_map_adverts(_payload([_advert(square=70, map={"lat": 43.24, "lon": 76.95})]))
    card[900001]["floor"] = 4

    with get_conn(db) as conn:
        counts = rescrape.refresh_known_from_cards(conn, card)

    assert counts == {"lat": 1, "lon": 1, "rows": 1}
    assert _row(db)["lat"] == 43.24


# --- пагинатор карты без BeautifulSoup -------------------------------------


def test_map_pager_has_next_matches_soup_check():
    from pathlib import Path

    from krisha.scraping.listing_parser import has_next_page, map_pager_has_next

    real = (Path(__file__).parent / "fixtures" / "map_pager_page1.html").read_text(
        encoding="utf-8"
    )
    last = real.replace(
        'class="paginator__btn paginator__btn--next"',
        'class="paginator__btn paginator__btn--next paginator__btn--disabled"',
    )
    single_quotes = "<a class='paginator__btn paginator__btn--next' href='?page=3'></a>"
    for pager in (real, last, "", "<nav></nav>", single_quotes):
        assert map_pager_has_next(pager) == has_next_page(pager, 1), pager[:80]
    assert map_pager_has_next(real) is True
    assert map_pager_has_next(last) is False
