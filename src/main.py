"""Apify Actor entry point: Home Depot Mexico MCP server (Standby) + batch export (normal run).

* Standby (MCP) mode: FastMCP Streamable-HTTP server at /mcp, stateless so any Standby run can
  serve any request. Paid tools are charged with Actor.charge() (request id from the
  X-Actor-Request-ID header). When the caller's budget is spent the tool refuses with a clear
  error instead of doing work.
* Normal run (batch) mode: one search / category / SKU list from the input -> dataset rows, each
  pushed with Actor.push_data(item, charged_event_name="product-result"); the loop stops as soon
  as charge_result.event_charge_limit_reached is True.
"""

from __future__ import annotations

import asyncio
import os
from typing import Annotated, Literal

import uvicorn
from apify import Actor
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from .models import (
    Assortment,
    AvailabilityResult,
    CategoryList,
    PriceCheck,
    PriceCheckResult,
    ProductDetails,
    Promotion,
    SearchResult,
    ServerInfo,
    Sort,
    StoreList,
    StoreOffer,
)
from .scraper import (
    DEFAULT_STORE,
    HDClient,
    HDError,
    HomeDepotMX,
    QueryError,
    fold,
    now_mx,
    parse_facets,
    parse_part_number,
    parse_product,
    parse_product_detail,
    store_ref,
)

SERVER_NAME = "mexico-home-depot-mcp"
EV_SEARCH = "product-search"
EV_DETAIL = "product-detail"
EV_PRICE = "price-check"
EV_STORE = "store-check"
EV_ROW = "product-result"
PRICING = {
    EV_SEARCH: "USD 0.003 per call: search_products, browse_category (one page, up to 24 products)",
    EV_DETAIL: "USD 0.002 per product returned by get_product_details",
    EV_PRICE: "USD 0.001 per SKU returned by check_prices",
    EV_STORE: "USD 0.001 per store queried by check_store_availability",
    EV_ROW: "USD 0.002 per dataset row in batch (non-MCP) runs",
    "find_stores, list_categories, get_server_info": "free",
}
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
MEMORY_STORE = "hd-mx-price-memory"
MEMORY_KEY = "PRICES"

hd = HomeDepotMX(HDClient(proxy_url=os.environ.get("HD_PROXY_URL") or None))


class PriceMemory:
    """Last price this server saw for each (store, SKU). Shared by all callers (public market data),
    persisted to a named key-value store so it survives Standby restarts."""

    MAX = 100_000

    def __init__(self) -> None:
        self.data: dict[str, list] = {}
        self.dirty = False

    def get(self, store: str, sku: str) -> tuple[float | None, str | None]:
        v = self.data.get(f"{store}:{sku}")
        return (v[0], v[1]) if v else (None, None)

    def put(self, store: str, sku: str, price: float | None, at: str) -> None:
        if price is None:
            return
        self.data[f"{store}:{sku}"] = [price, at]
        self.dirty = True
        if len(self.data) > self.MAX:
            for k in list(self.data)[: len(self.data) - self.MAX]:
                del self.data[k]

    async def load(self) -> None:
        try:
            kv = await Actor.open_key_value_store(name=MEMORY_STORE)
            saved = await kv.get_value(MEMORY_KEY)
            if isinstance(saved, dict):
                self.data = {**saved, **self.data}
        except Exception as exc:  # noqa: BLE001 - memory is best effort
            Actor.log.warning("Price memory not loaded: %s", exc)

    async def save(self) -> None:
        if not self.dirty:
            return
        try:
            kv = await Actor.open_key_value_store(name=MEMORY_STORE)
            saved = await kv.get_value(MEMORY_KEY)
            merged = {**(saved if isinstance(saved, dict) else {}), **self.data}
            await kv.set_value(MEMORY_KEY, merged)
            self.data, self.dirty = merged, False
        except Exception as exc:  # noqa: BLE001
            Actor.log.warning("Price memory not saved: %s", exc)


memory = PriceMemory()


async def charge(event: str, count: int = 1) -> int:
    """Charge `count` events for the current MCP request. Returns how many were charged
    (fewer when the caller's budget runs out); raises ToolError when nothing could be charged."""
    if count <= 0:
        return 0
    headers = get_http_headers(include={"x-actor-request-id"})
    request_id = headers.get("x-actor-request-id")
    kwargs = {"count": count}
    if request_id:
        kwargs["request_id"] = request_id
    result = await Actor.charge(event, **kwargs)
    charged = result.charged_count if result.charged_count is not None else count
    if result.event_charge_limit_reached and charged == 0:
        raise ToolError("Your maximum charge for this Actor has been reached. Raise the spending limit in Apify to keep querying.")
    return charged


def _skus(values: list[str], max_items: int) -> list[str]:
    out: list[str] = []
    for v in values:
        sku = parse_part_number(str(v))
        if sku not in out:
            out.append(sku)
    if not out:
        raise QueryError("Pass at least one part number.")
    if len(out) > max_items:
        raise QueryError(f"At most {max_items} part numbers per call.")
    return out


async def _run(coro):
    try:
        return await coro
    except HDError as exc:
        raise ToolError(str(exc)) from exc


StoreArg = Annotated[
    str | None,
    Field(description=f"Store number (e.g. 8772), store name, city or Mexican state. Default {DEFAULT_STORE} (the website's default store, CDMX)."),
]
SortArg = Annotated[Sort, Field(description="relevance, price_asc or price_desc.")]
PageArg = Annotated[int, Field(ge=1, le=50, description="1-based page number.")]
PageSizeArg = Annotated[int, Field(ge=1, le=24, description="Products per page (max 24).")]
BrandArg = Annotated[str | None, Field(description="Exact brand, e.g. TRUPER, DEWALT, BOSCH, RYOBI, MILWAUKEE.")]
PromoArg = Annotated[
    Promotion,
    Field(description="Deal filter: lower_price (Precio aún más bajo), special_buy (Compra especial), clearance (Gran remate), interest_free_months (Meses sin intereses)."),
]
AssortArg = Annotated[
    Assortment, Field(description="store = only items stocked by the store; extended_catalog = shipped from supplier; all = both.")
]


async def _search(store, query, category_id, sort, brand, min_price, max_price, promotion, assortment, page, page_size) -> SearchResult:
    st = await hd.resolve_store(store)
    raw, products = await hd.search(
        st, query=query, category_id=category_id, sort=sort, page=page, page_size=page_size, brand=brand,
        min_price=min_price, max_price=max_price, promotion=promotion, assortment=assortment,
    )
    at = now_mx()
    for p in products:
        memory.put(st.store_number, p.part_number, p.price, at)
    brands, promos = parse_facets(raw)
    return SearchResult(
        query=query,
        category_id=category_id,
        category_path=[b.get("label", "") for b in raw.get("breadCrumbTrailEntryView") or []],
        store=store_ref(st),
        total_results=int(raw.get("total") or 0) if not (brand and "+" in brand) else len(products),
        page=page,
        page_size=page_size,
        sort=sort,
        products=products,
        brands=brands,
        promotion_counts=promos,
        checked_at=at,
    )


def get_server() -> FastMCP:
    mcp = FastMCP(
        SERVER_NAME,
        version="1.0.0",
        instructions=(
            "Live public catalog of The Home Depot Mexico (homedepot.com.mx): product search, prices in MXN "
            "(IVA included), discounts and promo badges, ratings, units in stock per store, delivery lead time, "
            "specifications and the 145 store directory. Prices and stock depend on the store: pass `store` "
            "(number, name, city or state) or use find_stores first. Start with search_products, then "
            "get_product_details or check_store_availability. Timestamps are ISO 8601 in UTC-6."
        ),
    )

    @mcp.custom_route("/", methods=["GET"])
    async def root(request: Request):
        if "x-apify-container-server-readiness-probe" in request.headers:
            return PlainTextResponse("ok")
        return JSONResponse({"server": SERVER_NAME, "mcp_endpoint": "/mcp", "pricing": PRICING})

    @mcp.tool(annotations=READ_ONLY)
    async def search_products(
        query: Annotated[str, Field(min_length=2, description="Search words in Spanish or English, e.g. 'taladro inalámbrico', 'pintura vinílica', 'cemento'.")],
        store: StoreArg = None,
        sort: SortArg = "relevance",
        brand: BrandArg = None,
        min_price: Annotated[float | None, Field(ge=0, description="Minimum price in MXN.")] = None,
        max_price: Annotated[float | None, Field(ge=0, description="Maximum price in MXN.")] = None,
        promotion: PromoArg = "any",
        assortment: AssortArg = "all",
        page: PageArg = 1,
        page_size: PageSizeArg = 10,
    ) -> SearchResult:
        """Search The Home Depot Mexico catalog and get, for one store: price (MXN), regular price and % off,
        promo badges, rating, units in stock, delivery days and product URL, plus top brands and deal counts.
        Use for price lookups, product research, quotes (cotizaciones) and finding deals."""
        await charge(EV_SEARCH)
        return await _run(_search(store, query, None, sort, brand, min_price, max_price, promotion, assortment, page, page_size))

    @mcp.tool(annotations=READ_ONLY)
    async def browse_category(
        category_id: Annotated[str, Field(description="Category id from list_categories, e.g. 127008 (Taladros inalámbricos).")],
        store: StoreArg = None,
        query: Annotated[str | None, Field(description="Optional words to narrow the category.")] = None,
        sort: SortArg = "relevance",
        brand: BrandArg = None,
        min_price: Annotated[float | None, Field(ge=0, description="Minimum price in MXN.")] = None,
        max_price: Annotated[float | None, Field(ge=0, description="Maximum price in MXN.")] = None,
        promotion: PromoArg = "any",
        page: PageArg = 1,
        page_size: PageSizeArg = 10,
    ) -> SearchResult:
        """List the products of a Home Depot Mexico category (department) with store prices, deals and stock,
        sortable by price. Use to scan a whole category, build price lists or find the cheapest option."""
        await charge(EV_SEARCH)
        return await _run(_search(store, query, category_id, sort, brand, min_price, max_price, promotion, "all", page, page_size))

    @mcp.tool(annotations=READ_ONLY)
    async def get_product_details(
        part_numbers: Annotated[list[str], Field(min_length=1, max_length=10, description="1-10 SKUs (e.g. 246787) or product URLs.")],
        store: StoreArg = None,
    ) -> ProductDetails:
        """Full product sheet from Home Depot Mexico: description, specifications (dimensions, weight, material,
        voltage...), UPC, model, all images, PDF manuals, price and promos, stock and aisle/bay location in the
        store. Charged per product found."""

        async def work():
            skus = _skus(part_numbers, 10)
            st = await hd.resolve_store(store)
            raw = await hd.lookup(st, skus)
            found = [s for s in skus if s in raw]
            n = await charge(EV_DETAIL, len(found)) if found else 0
            at = now_mx()
            products = [parse_product_detail(raw[s], st) for s in found[:n]]
            for p in products:
                memory.put(st.store_number, p.part_number, p.price, at)
            return ProductDetails(store=store_ref(st), products=products, not_found=[s for s in skus if s not in raw], checked_at=at)

        return await _run(work())

    @mcp.tool(annotations=READ_ONLY)
    async def check_prices(
        part_numbers: Annotated[list[str], Field(min_length=1, max_length=50, description="1-50 SKUs or product URLs to re-price.")],
        store: StoreArg = None,
        reference_prices: Annotated[
            dict[str, float] | None,
            Field(description="Optional {sku: price_you_saw_before} to compute changes; otherwise the last price this server saw is used."),
        ] = None,
    ) -> PriceCheckResult:
        """Lightweight price and stock monitor for a list of Home Depot Mexico SKUs at one store: current price,
        sale flag, stock and the change versus your reference price or the last price seen by this server.
        Use for price tracking, alerts and repricing. Charged per SKU found."""

        async def work():
            skus = _skus(part_numbers, 50)
            st = await hd.resolve_store(store)
            raw = await hd.lookup(st, skus)
            found = [s for s in skus if s in raw]
            n = await charge(EV_PRICE, len(found)) if found else 0
            allowed = set(found[:n])
            at = now_mx()
            refs = {parse_part_number(k): float(v) for k, v in (reference_prices or {}).items()}
            items: list[PriceCheck] = []
            changed = 0
            for s in skus:
                if s not in raw:
                    items.append(PriceCheck(part_number=s, found=False))
                    continue
                if s not in allowed:
                    continue
                p = parse_product(raw[s], st)
                seen_price, seen_at = memory.get(st.store_number, s)
                base = refs.get(s, seen_price)
                change = round(p.price - base, 2) if p.price is not None and base is not None else None
                if change:
                    changed += 1
                items.append(
                    PriceCheck(
                        part_number=s, name=p.name, price=p.price, list_price=p.list_price, on_sale=p.on_sale,
                        discount_pct=p.discount_pct, availability=p.availability, store_stock=p.store_stock,
                        reference_price=refs.get(s), last_seen_price=seen_price, last_seen_at=seen_at,
                        price_change=change, price_change_pct=round(change / base * 100, 2) if change is not None and base else None,
                        url=p.url,
                    )
                )
                memory.put(st.store_number, s, p.price, at)
            return PriceCheckResult(store=store_ref(st), items=items, changed=changed, checked_at=at)

        return await _run(work())

    @mcp.tool(annotations=READ_ONLY)
    async def check_store_availability(
        part_numbers: Annotated[list[str], Field(min_length=1, max_length=5, description="1-5 SKUs or product URLs.")],
        stores: Annotated[list[str] | None, Field(max_length=30, description="Explicit store numbers/names. If omitted, stores are picked by state/city/coordinates.")] = None,
        state: Annotated[str | None, Field(description="Mexican state, e.g. Jalisco, Nuevo León, CDMX.")] = None,
        city: Annotated[str | None, Field(description="City, e.g. Zapopan, Monterrey, Mérida.")] = None,
        latitude: Annotated[float | None, Field(description="Center latitude for nearest stores.")] = None,
        longitude: Annotated[float | None, Field(description="Center longitude for nearest stores.")] = None,
        radius_km: Annotated[float, Field(gt=0, le=500, description="Radius around the coordinates.")] = 30.0,
        max_stores: Annotated[int, Field(ge=1, le=30, description="Max stores to query (each one is charged).")] = 10,
        in_stock_only: Annotated[bool, Field(description="Drop rows with no stock.")] = False,
    ) -> AvailabilityResult:
        """Compare price and units in stock of 1-5 Home Depot Mexico products across stores in a state, city or
        around a point, sorted in-stock first, then cheapest, then nearest. Use for 'where can I buy it today',
        regional price comparison and inventory checks. Charged per store queried."""

        async def work():
            skus = _skus(part_numbers, 5)
            if stores:
                targets = []
                for s in stores[:max_stores]:
                    st = await hd.resolve_store(s)
                    if st.store_number not in {t.store_number for t in targets}:
                        targets.append(st)
            elif state or city or (latitude is not None and longitude is not None):
                _, targets = await hd.find_stores(None, state, city, latitude, longitude, radius_km, max_stores)
            else:
                raise QueryError("Pass stores, a state, a city or latitude/longitude.")
            if not targets:
                raise QueryError("No Home Depot Mexico store matches that location.")
            n = await charge(EV_STORE, len(targets))
            targets = targets[:n]
            at = now_mx()

            async def one(st):
                try:
                    return st, await hd.lookup(st, skus)
                except HDError:
                    return st, None

            offers: list[StoreOffer] = []
            for st, raw in await asyncio.gather(*(one(t) for t in targets)):
                for s in skus:
                    if raw is None or s not in raw:
                        offers.append(StoreOffer(store=st, part_number=s, found=False))
                        continue
                    p = parse_product(raw[s], st)
                    memory.put(st.store_number, s, p.price, at)
                    offers.append(
                        StoreOffer(store=st, part_number=s, price=p.price, list_price=p.list_price, on_sale=p.on_sale,
                                   availability=p.availability, store_stock=p.store_stock, promotions=p.promotions)
                    )
            if in_stock_only:
                offers = [o for o in offers if (o.store_stock or 0) > 0]
            offers.sort(key=lambda o: (
                not ((o.store_stock or 0) > 0), o.price if o.price is not None else 1e12, o.store.distance_km or 0,
            ))
            prices = [o.price for o in offers if o.price is not None]
            return AvailabilityResult(
                part_numbers=skus, stores_checked=len(targets), offers=offers,
                cheapest_price=min(prices) if prices else None, most_expensive_price=max(prices) if prices else None,
                stores_with_stock=len({o.store.store_number for o in offers if (o.store_stock or 0) > 0}), checked_at=at,
            )

        return await _run(work())

    @mcp.tool(annotations=READ_ONLY)
    async def find_stores(
        query: Annotated[str | None, Field(description="Words in store name, address, city, postal code or store number.")] = None,
        state: Annotated[str | None, Field(description="Mexican state, e.g. Jalisco, CDMX, Nuevo León.")] = None,
        city: Annotated[str | None, Field(description="City, e.g. Zapopan.")] = None,
        latitude: Annotated[float | None, Field(description="Latitude for nearest stores (with longitude).")] = None,
        longitude: Annotated[float | None, Field(description="Longitude.")] = None,
        radius_km: Annotated[float, Field(gt=0, le=1000, description="Radius around the coordinates.")] = 25.0,
        limit: Annotated[int, Field(ge=1, le=150, description="Max stores returned.")] = 20,
    ) -> StoreList:
        """Free. Home Depot Mexico store directory (145 stores): store number, name, address, postal code, phone,
        opening hours, coordinates and distance. Use the store number in the other tools."""
        total, found = await _run(hd.find_stores(query, state, city, latitude, longitude, radius_km, limit))
        return StoreList(total_matches=total, stores=found)

    @mcp.tool(annotations=READ_ONLY)
    async def list_categories(
        parent_id: Annotated[str | None, Field(description="Return the children of this category id; omit for the 24 departments.")] = None,
        query: Annotated[str | None, Field(description="Search category names instead, e.g. 'taladros', 'pisos', 'tinacos'.")] = None,
        limit: Annotated[int, Field(ge=1, le=200, description="Max categories returned.")] = 50,
    ) -> CategoryList:
        """Free. Home Depot Mexico category tree (about 1,000 categories) with ids for browse_category."""
        flat = await _run(hd.categories())
        if query:
            q = fold(query)
            rows = [c for c, _ in flat if q in fold(c.path)]
            rows.sort(key=lambda c: (q not in fold(c.name), c.depth))
        else:
            rows = [c for c, parent in flat if parent == (str(parent_id) if parent_id else None)]
        return CategoryList(parent_id=parent_id, total=len(rows), categories=rows[:limit])

    @mcp.tool(annotations=READ_ONLY)
    async def get_server_info() -> ServerInfo:
        """Free. Data source, default store, number of stores and the price of each tool."""
        stores = await _run(hd.stores())
        return ServerInfo(
            source="Public catalog API of www.homedepot.com.mx (The Home Depot Mexico), queried live with short caching.",
            stores_known=len(stores),
            default_store=DEFAULT_STORE,
            pricing=PRICING,
            notes=[
                "Prices are MXN with IVA, per store; online-only prices, coupons and Pro/volume prices are not included.",
                "Stock is the store's on-hand count reported by the site; it can lag real shelves.",
                "extended_catalog items are shipped from the supplier and are not on the shelf.",
                "Not affiliated with or endorsed by The Home Depot.",
            ],
            checked_at=now_mx(),
        )

    return mcp


async def _memory_flusher() -> None:
    while True:
        await asyncio.sleep(300)
        await memory.save()


async def _configure_proxy(inp: dict) -> None:
    cfg = inp.get("proxyConfiguration")
    if not cfg or not (cfg.get("useApifyProxy") or cfg.get("proxyUrls")):
        return
    proxy = await Actor.create_proxy_configuration(actor_proxy_input=cfg)
    if proxy:
        hd.client.proxy_url = await proxy.new_url()
        Actor.log.info("Using proxy for homedepot.com.mx requests.")


async def run_batch(inp: dict) -> None:
    """Normal run: export one search, category or SKU list to the dataset, charged per row."""
    mode = inp.get("mode") or ("products" if inp.get("partNumbers") else "category" if inp.get("categoryId") else "search")
    note = ""
    if mode == "products" and not inp.get("partNumbers"):
        # Common mistake: "SKU list" selected but only keywords (or a category) typed. Run what was typed.
        if inp.get("categoryId"):
            mode, note = "category", " (SKU list mode had no part numbers, so the category was used)"
        elif inp.get("query"):
            mode, note = "search", " (SKU list mode had no part numbers, so the keywords were searched)"
        else:
            raise QueryError(
                "Mode is 'SKU list' but no part numbers were given. Add SKUs (e.g. 246787) or product URLs, "
                "or switch Mode to 'Keyword search' and type a query."
            )
        Actor.log.warning("No partNumbers in mode=products; running mode=%s instead.", mode)
    if mode == "category" and not inp.get("categoryId"):
        raise QueryError("Mode is 'Category' but no category id was given. Get one with the list_categories MCP tool, e.g. 127008.")
    max_items = int(inp.get("maxItems") or 48)
    st = await hd.resolve_store(inp.get("store"))
    rows = []
    if mode == "products":
        skus = _skus(inp.get("partNumbers") or [], 1000)
        raw = await hd.lookup(st, skus)
        rows = [parse_product_detail(raw[s], st) for s in skus if s in raw][:max_items]
    else:
        page = 1
        while len(rows) < max_items:
            _, products = await hd.search(
                st, query=inp.get("query") or ("taladro" if mode == "search" else None),
                category_id=inp.get("categoryId") if mode == "category" else None,
                sort=inp.get("sort") or "relevance", page=page, page_size=24, brand=inp.get("brand"),
                min_price=inp.get("minPrice"), max_price=inp.get("maxPrice"), promotion=inp.get("promotion") or "any",
            )
            if not products:
                break
            rows.extend(products)
            if len(products) < 24:
                break
            page += 1
        rows = rows[:max_items]
        if inp.get("includeDetails") and rows:
            raw = await hd.lookup(st, [p.part_number for p in rows])
            rows = [parse_product_detail(raw[p.part_number], st) if p.part_number in raw else p for p in rows]
    at = now_mx()
    pushed = 0
    for p in rows:
        item = {**p.model_dump(), "store_number": st.store_number, "store_name": st.name, "checked_at": at}
        charge_result = await Actor.push_data(item, charged_event_name=EV_ROW)
        pushed += 1
        if charge_result and charge_result.event_charge_limit_reached:
            Actor.log.info("Charge limit reached after %d products; stopping cleanly.", pushed)
            break
    Actor.log.info("Pushed %d products (%s, store %s %s).", pushed, mode, st.store_number, st.name)
    if pushed:
        msg = f"Done: {pushed} products from store {st.store_number} {st.name}{note}."
    else:
        msg = f"No products found for this input at store {st.store_number} {st.name}{note}. Try other keywords or SKUs."
    await Actor.set_status_message(msg, is_terminal=True)


async def main() -> None:
    async with Actor:
        inp = await Actor.get_input() or {}
        await _configure_proxy(inp)
        try:
            if Actor.configuration.meta_origin != "STANDBY" and os.environ.get("HD_FORCE_MCP") != "1":
                try:
                    await run_batch(inp)
                except QueryError as exc:  # bad input: clear message, no traceback, nothing charged
                    Actor.log.error("Invalid input: %s", exc)
                    await Actor.fail(exit_code=1, status_message=f"Invalid input: {exc}")
                except HDError as exc:  # homedepot.com.mx unreachable or blocking
                    Actor.log.error("%s", exc)
                    await Actor.fail(exit_code=2, status_message=f"Home Depot Mexico did not answer: {exc}")
                return
            await memory.load()
            try:
                await hd.stores()  # warm the store directory before the first tool call
            except HDError as exc:
                Actor.log.warning("Store directory not preloaded: %s", exc)
            asyncio.create_task(_memory_flusher())
            port = int(os.environ.get("APIFY_CONTAINER_PORT") or Actor.configuration.web_server_port or 3000)
            app = get_server().http_app(transport="streamable-http", stateless_http=True)
            Actor.log.info("MCP server listening on :%d/mcp (started %s)", port, now_mx())
            await uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=port, log_level="info")).serve()  # noqa: S104
        finally:
            await memory.save()
            await hd.client.aclose()
