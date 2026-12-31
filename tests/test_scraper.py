"""Tests for the Home Depot Mexico MCP Actor.

Offline tests replay real API responses captured from www.homedepot.com.mx (tests/fixtures).
Live tests (marker `live`) call the real site and are skipped automatically when it is unreachable.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from src import scraper
from src.scraper import (
    HDClient,
    HomeDepotMX,
    QueryError,
    canonical_state,
    parse_part_number,
    parse_product,
    parse_product_detail,
    parse_store,
)

FX = Path(__file__).parent / "fixtures"


def fx(name: str) -> dict:
    return json.loads((FX / name).read_text(encoding="utf-8"))


ZAPOPAN = parse_store(fx("stores_byids_sample.json")["PhysicalStore"][2])


# ----------------------------------------------------------------- mock transport


class Router:
    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        q = parse_qsl(urlsplit(str(request.url)).query)
        params = dict(q)
        if path.endswith("/hdm/physicalStore/ids"):
            return httpx.Response(200, json=fx("store_ids_sample.json"))
        if path.endswith("/storelocator/byStoreIds"):
            return httpx.Response(200, json=fx("stores_byids_sample.json"))
        if path.endswith("/api/v2/categories"):
            return httpx.Response(200, json=fx("categories_sample.json"))
        if path.endswith("/api/v2/products"):
            parts = [v for k, v in q if k == "partNumber"]
            if parts:
                data = fx("products_154152_246787_8772.json")
                contents = [c for c in data["contents"] if c["partNumber"] in parts]
                return httpx.Response(200, json={"total": len(contents), "contents": contents})
            if params.get("searchTerm") == "taladro":
                return httpx.Response(200, json=fx("search_taladro_8772.json"))
            return httpx.Response(200, json=fx("empty.json"))
        return httpx.Response(404, text="not found")


@pytest.fixture
def router():
    return Router()


@pytest.fixture
def service(router):
    return HomeDepotMX(HDClient(transport=httpx.MockTransport(router), min_interval=0))


# ----------------------------------------------------------------- pure parsing


def test_parse_store_normalizes_fields():
    s = ZAPOPAN
    assert s.store_number == "8772" and s.store_id == "12618" and s.market_id == "60"
    assert s.name == "Zapopan Acueducto" and s.city == "Zapopan" and s.state == "Jalisco"
    assert s.postal_code == "45110" and s.phone == "(33) 3648 6400"
    assert s.latitude == pytest.approx(20.7228) and s.longitude == pytest.approx(-103.41302)
    assert s.hours == "Lunes a Viernes: 8:00am - 7:00pm; Domingo: Cerrado"
    assert s.region == "OCCIDENTE"


@pytest.mark.parametrize(
    "raw,expected",
    [("CDMX", "Ciudad de México"), ("nuevo leon", "Nuevo León"), ("Michoacan", "Michoacán"), ("JALISCO", "Jalisco"), ("Narnia", None)],
)
def test_canonical_state(raw, expected):
    assert canonical_state(raw) == expected


@pytest.mark.parametrize(
    "value,sku",
    [
        ("246787", "246787"),
        ("246787P", "246787"),
        ("https://www.homedepot.com.mx/p/ryobi-microtech-kit-de-destornillador-electrico-de-precision-fvd02k-246787", "246787"),
        ("https://www.homedepot.com.mx/p/x-154152?srsltid=abc", "154152"),
    ],
)
def test_parse_part_number(value, sku):
    assert parse_part_number(value) == sku


def test_parse_part_number_rejects_text():
    with pytest.raises(QueryError):
        parse_part_number("taladro")


def test_search_item_on_sale_with_stock():
    item = fx("search_taladro_8772.json")["contents"][1]
    p = parse_product(item, ZAPOPAN)
    assert p.part_number == "246787" and p.brand == "RYOBI"
    assert p.price == 877.0 and p.list_price == 997.0 and p.on_sale is True
    assert p.discount_pct == pytest.approx(12.0)
    assert p.promotions == ["Precio Aún Más Bajo", "Meses sin intereses", "Compra Especial"]
    assert p.availability == "in_stock" and p.store_stock == 16 and p.market_stock == 71
    assert p.delivery_days == 1 and p.rating == 4.6 and p.review_count == 135
    assert p.sale_unit == "caja"
    assert p.url.startswith("https://www.homedepot.com.mx/p/ryobi-microtech")
    assert p.image_url == "https://cdn.homedepot.com.mx/productos/246787/246787.jpg"


def test_search_item_regular_price_no_reviews():
    p = parse_product(fx("search_taladro_8772.json")["contents"][0], ZAPOPAN)
    assert p.price == 697.0 and p.list_price is None and p.on_sale is False and p.discount_pct is None
    assert p.rating is None and p.review_count == 0  # 0.0 rating with 0 reviews is "no rating"
    assert p.availability == "in_stock" and p.store_stock == 57


def test_search_item_same_day_flag():
    p = parse_product(fx("search_taladro_8772.json")["contents"][2], ZAPOPAN)
    assert p.same_day_delivery is True and p.price == 1497.0 and p.list_price == 1697.0


def test_extended_catalog_and_store_scoped_promo():
    p = parse_product(fx("search_taladro_8772.json")["contents"][3], ZAPOPAN)
    assert p.availability == "extended_catalog" and p.store_stock == 0
    assert "Catálogo extendido" not in p.promotions
    assert "Hipoteca Verde" in p.promotions  # store list includes 8772
    coapa = parse_store(fx("stores_byids_sample.json")["PhysicalStore"][0])
    raw = json.loads(json.dumps(fx("search_taladro_8772.json")["contents"][3]).replace("8772", "8702").replace("12618", "12605").replace("M60", "M21"))
    raw["attributes"][2]["values"][0]["value"].remove("8702")
    assert "Hipoteca Verde" not in parse_product(raw, coapa).promotions


def test_out_of_stock_when_not_extended():
    raw = dict(fx("search_taladro_8772.json")["contents"][0])
    raw["inventories.12618.quantity"] = "0.0"
    assert parse_product(raw, ZAPOPAN).availability == "out_of_stock"
    raw.pop("inventories.12618.quantity")
    assert parse_product(raw, ZAPOPAN).availability == "unknown"


def test_product_detail_specs_images_upc():
    raw = fx("products_154152_246787_8772.json")["contents"][1]
    d = parse_product_detail(raw, ZAPOPAN)
    assert d.upc == "0033287242214" and d.model == "Fvd02k"
    assert d.specifications == {"Modelo": "Fvd02k", "Color": "Negro", "Garantía proveedor": "2 años", "Torque": "200 rpm"}
    assert d.images[0] == "https://cdn.homedepot.com.mx/productos/246787/246787-m.jpg" and len(d.images) == 3
    assert d.description.startswith("El destornillador eléctrico de precisión MICROTECH")
    assert d.aisle is None


def test_product_detail_documents_from_search_row():
    d = parse_product_detail(fx("search_taladro_8772.json")["contents"][0], ZAPOPAN)
    assert d.documents == [
        "https://cdn.homedepot.com.mx/productos/246869/246869-g.pdf",
        "https://cdn.homedepot.com.mx/productos/246869/246869-m.pdf",
    ]


def test_clean_text_strips_html():
    assert scraper.clean_text("<p>Hola&nbsp;<b>mundo</b></p><ul><li>a</li></ul>") == "Hola mundo\na"


# ----------------------------------------------------------------- service with mocked HTTP


async def test_store_directory_skips_dropship_ids(service, router):
    stores = await service.stores()
    assert sorted(stores) == ["8702", "8703", "8772"]
    byids = [r for r in router.calls if r.url.path.endswith("byStoreIds")][0]
    assert "40001" not in str(byids.url)  # 6-digit supplier ids are not queried


@pytest.mark.parametrize("q,num", [("8772", "8772"), ("Zapopan Acueducto", "8772"), ("zapopan", "8772"), ("Monterrey", "8703"), ("CDMX", "8702"), (None, "8702")])
async def test_resolve_store(service, q, num):
    assert (await service.resolve_store(q)).store_number == num


async def test_resolve_store_unknown(service):
    with pytest.raises(QueryError):
        await service.resolve_store("Tombuctú")


async def test_find_stores_by_distance(service):
    total, stores = await service.find_stores(latitude=20.6736, longitude=-103.344, radius_km=20)
    assert total == 1 and stores[0].store_number == "8772" and 0 < stores[0].distance_km < 20


async def test_search_builds_store_context_and_filters(service, router):
    st = await service.resolve_store("8772")
    raw, products = await service.search(st, query="taladro", sort="price_asc", brand="bosch", promotion="clearance", assortment="store", page=2, page_size=5, max_price=999.5)
    params = parse_qsl(urlsplit(str(router.calls[-1].url)).query)
    d = dict(params)
    assert d["physicalStoreId"] == "8772" and d["stLocId"] == "12618" and d["marketId"] == "60"
    assert d["profileName"] == scraper.SEARCH_PROFILE and d["orderBy"] == "3" and d["offset"] == "5" and d["limit"] == "5"
    assert d["maxPrice"] == "1000"
    facets = [v for k, v in params if k == "facet"]
    assert facets == ['manufacturer.raw:"BOSCH"', 'facets.11015.value.raw:"8772"', "store.only:8772_11013_49067"]
    assert raw["total"] == 65 and len(products) == 4


async def test_search_brand_with_plus_filters_client_side(service, router):
    st = await service.resolve_store("8772")
    _, products = await service.search(st, query="taladro", brand="Black+Decker")
    assert products == []
    assert not [v for k, v in parse_qsl(urlsplit(str(router.calls[-1].url)).query) if k == "facet"]


async def test_search_requires_query_or_category(service):
    st = await service.resolve_store("8772")
    with pytest.raises(QueryError):
        await service.search(st)


async def test_lookup_not_found(service):
    st = await service.resolve_store("8772")
    raw = await service.lookup(st, ["154152", "999999999"])
    assert set(raw) == {"154152"}


async def test_cache_avoids_second_request(service, router):
    st = await service.resolve_store("8772")
    await service.lookup(st, ["246787"])
    n = len(router.calls)
    await service.lookup(st, ["246787"])
    assert len(router.calls) == n


async def test_categories_flatten(service):
    flat = await service.categories()
    names = {c.category_id: (c, p) for c, p in flat}
    assert names["10007"][0].depth == 0 and names["10007"][1] is None and names["10007"][0].child_count == 2
    child, parent = names["130014"]
    assert parent == "129510" and child.path == "Herramientas > Combos de herramienta eléctrica > Combos de herramientas inalámbricos"
    assert child.url.endswith("/combos-de-herramientas-inalambricos")


async def test_retry_then_success(router):
    state = {"n": 0}

    def flaky(req):
        state["n"] += 1
        return httpx.Response(503) if state["n"] == 1 else router(req)

    svc = HomeDepotMX(HDClient(transport=httpx.MockTransport(flaky), min_interval=0))
    assert "8772" in await svc.stores()


async def test_blocked_html_raises(monkeypatch):
    monkeypatch.setattr(scraper.asyncio, "sleep", _nosleep)
    client = HDClient(transport=httpx.MockTransport(lambda r: httpx.Response(403, text="<HTML>Access Denied</HTML>")), min_interval=0)
    client._use_browser_tls = False

    async def no_cffi(*a, **k):
        return 403, "text/html", "<HTML>Access Denied</HTML>"

    monkeypatch.setattr(client, "_fetch_browser_tls", no_cffi)
    with pytest.raises(scraper.BlockedError):
        await client.get_json("/search/resources/api/v2/products", [("partNumber", "1")])


async def _nosleep(*_a, **_k):
    return None


# ----------------------------------------------------------------- MCP tools end to end (in-process)


@pytest.fixture
def mcp_server(service, monkeypatch):
    from src import main

    charges: list[tuple[str, int]] = []

    async def fake_charge(event_name, count=1, **_kw):
        charges.append((event_name, count))
        limit = int(os.environ.get("TEST_CHARGE_CAP", "1000"))
        return SimpleNamespace(charged_count=min(count, limit), event_charge_limit_reached=count > limit)

    monkeypatch.setattr(main, "hd", service)
    monkeypatch.setattr(main.Actor, "charge", fake_charge)
    monkeypatch.setattr(main, "memory", main.PriceMemory())
    return main.get_server(), charges


async def call(server, tool, args):
    from fastmcp import Client

    async with Client(server) as c:
        return (await c.call_tool(tool, args)).structured_content


async def test_tool_search_products(mcp_server):
    server, charges = mcp_server
    out = await call(server, "search_products", {"query": "taladro", "store": "Zapopan Acueducto", "page_size": 4})
    assert out["store"]["store_number"] == "8772" and out["total_results"] == 65
    assert [p["part_number"] for p in out["products"]] == ["246869", "246787", "236954", "154152"]
    assert out["brands"][0] == {"value": "MILWAUKEE", "count": 15}
    assert out["checked_at"].endswith("-06:00")
    assert charges == [("product-search", 1)]


async def test_tool_search_no_results(mcp_server):
    server, _ = mcp_server
    out = await call(server, "search_products", {"query": "zzqxwvkjqq", "store": "8772"})
    assert out["total_results"] == 0 and out["products"] == []


async def test_tool_product_details_charges_found_only(mcp_server):
    server, charges = mcp_server
    out = await call(server, "get_product_details", {"part_numbers": ["154152", "999999999", "https://www.homedepot.com.mx/p/x-246787"], "store": "8772"})
    assert [p["part_number"] for p in out["products"]] == ["154152", "246787"]
    assert out["not_found"] == ["999999999"]
    assert out["products"][0]["availability"] == "extended_catalog"
    assert charges == [("product-detail", 2)]


async def test_tool_check_prices_reference_and_memory(mcp_server):
    server, charges = mcp_server
    out = await call(server, "check_prices", {"part_numbers": ["246787", "154152", "999999999"], "store": "8772", "reference_prices": {"246787": 997}})
    by = {i["part_number"]: i for i in out["items"]}
    assert by["246787"]["price_change"] == -120.0 and by["246787"]["price_change_pct"] == pytest.approx(-12.04)
    assert by["154152"]["last_seen_price"] is None and by["154152"]["price_change"] is None
    assert by["999999999"]["found"] is False
    assert out["changed"] == 1 and charges == [("price-check", 2)]
    again = await call(server, "check_prices", {"part_numbers": ["154152"], "store": "8772"})
    assert again["items"][0]["last_seen_price"] == 3949.0 and again["items"][0]["price_change"] == 0.0


async def test_tool_store_availability(mcp_server):
    server, charges = mcp_server
    out = await call(server, "check_store_availability", {"part_numbers": ["246787", "154152"], "stores": ["8772", "Zapopan"]})
    assert out["stores_checked"] == 1 and charges == [("store-check", 1)]
    assert out["offers"][0]["part_number"] == "246787" and out["offers"][0]["store_stock"] == 16
    assert out["stores_with_stock"] == 1 and out["cheapest_price"] == 877.0


async def test_tool_store_availability_budget_cut(mcp_server, monkeypatch):
    server, _ = mcp_server
    monkeypatch.setenv("TEST_CHARGE_CAP", "0")
    from fastmcp.exceptions import ToolError

    with pytest.raises(ToolError, match="maximum charge"):
        await call(server, "check_store_availability", {"part_numbers": ["246787"], "state": "Jalisco"})


async def test_tool_free_tools(mcp_server):
    server, charges = mcp_server
    stores = await call(server, "find_stores", {"state": "Jalisco"})
    assert stores["total_matches"] == 1 and stores["stores"][0]["name"] == "Zapopan Acueducto"
    cats = await call(server, "list_categories", {})
    assert [c["category_id"] for c in cats["categories"]] == ["10007", "10016"]
    sub = await call(server, "list_categories", {"query": "inalambricos"})
    assert sub["categories"][0]["category_id"] == "130014"
    info = await call(server, "get_server_info", {})
    assert info["stores_known"] == 3
    assert charges == []


async def test_tool_bad_input_is_tool_error(mcp_server):
    server, _ = mcp_server
    from fastmcp.exceptions import ToolError

    with pytest.raises(ToolError):
        await call(server, "get_product_details", {"part_numbers": ["martillo"]})


# ----------------------------------------------------------------- live (real site)


def _site_reachable() -> bool:
    if os.environ.get("HD_SKIP_LIVE") == "1":
        return False
    try:
        r = httpx.get(scraper.BASE_URL + "/robots.txt", timeout=8, headers=scraper.HEADERS)
        return r.status_code == 200
    except Exception:  # noqa: BLE001
        return False


live = pytest.mark.skipif(not _site_reachable(), reason="www.homedepot.com.mx not reachable from this network")


@pytest.mark.live
@live
async def test_live_store_directory_and_search():
    svc = HomeDepotMX()
    try:
        stores = await svc.stores()
        assert len(stores) >= 120 and "8772" in stores and stores["8772"].store_id == "12618"
        st = stores["8772"]
        raw, products = await svc.search(st, query="taladro", page_size=24)
        assert raw["total"] > 20 and len(products) >= 10
        priced = [p for p in products if p.price]
        assert len(priced) >= 10 and all(10 < p.price < 200_000 for p in priced)
        assert any(p.store_stock is not None for p in products)
        _, cheap = await svc.search(st, query="taladro", sort="price_asc", page_size=10)
        prices = [p.price for p in cheap if p.price]
        assert prices == sorted(prices)
    finally:
        await svc.client.aclose()


@pytest.mark.live
@live
async def test_live_lookup_detail_and_not_found():
    svc = HomeDepotMX()
    try:
        st = await svc.resolve_store("8702")
        raw = await svc.lookup(st, ["246787", "999999999"])
        assert "246787" in raw and "999999999" not in raw
        d = parse_product_detail(raw["246787"], st)
        assert d.brand == "RYOBI" and d.price and d.specifications and d.images
        cats = await svc.categories()
        assert len(cats) > 500
    finally:
        await svc.client.aclose()


# ----------------------------------------------------------------- batch mode input handling


@pytest.fixture
def batch(service, monkeypatch):
    from src import main

    pushed, status = [], {}

    async def push_data(item, charged_event_name=None):
        pushed.append(item)
        return SimpleNamespace(event_charge_limit_reached=False)

    async def set_status_message(msg, is_terminal=None):
        status["msg"], status["terminal"] = msg, is_terminal

    monkeypatch.setattr(main, "hd", service)
    monkeypatch.setattr(main.Actor, "push_data", push_data)
    monkeypatch.setattr(main.Actor, "set_status_message", set_status_message)
    return main, pushed, status


async def test_batch_products_mode_without_skus_searches_keywords(batch):
    # Real failing input from run Zh5wPsMayduIBEXjX (2026-12-31): mode=products, query only.
    main, pushed, status = batch
    await main.run_batch({"includeDetails": False, "mode": "products", "proxyConfiguration": {"useApifyProxy": False},
                          "query": "taladro", "store": "8702", "sort": "relevance", "promotion": "any", "maxItems": 48})
    assert len(pushed) == 4 and pushed[0]["part_number"] == "246869"
    assert status["terminal"] is True and "keywords were searched" in status["msg"]


async def test_batch_products_mode_with_nothing_is_clear_error(batch):
    main, pushed, _ = batch
    with pytest.raises(QueryError, match="no part numbers"):
        await main.run_batch({"mode": "products", "store": "8702"})
    assert pushed == []


async def test_batch_products_mode_with_skus(batch):
    main, pushed, status = batch
    await main.run_batch({"mode": "products", "partNumbers": ["246787", "999999999"], "store": "8772"})
    assert [p["part_number"] for p in pushed] == ["246787"] and status["msg"].startswith("Done: 1 products")


async def test_batch_no_results_status(batch):
    main, pushed, status = batch
    await main.run_batch({"mode": "search", "query": "zzqxwvkjqq", "store": "8772"})
    assert pushed == [] and status["msg"].startswith("No products found")
