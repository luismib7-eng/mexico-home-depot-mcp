"""Home Depot Mexico public catalog client (HCL Commerce search + store-locator JSON APIs).

Only anonymous, public product data is requested: no accounts, carts or personal data.
Endpoints (verified 2026-12-14 against www.homedepot.com.mx):

* GET /search/resources/api/v2/products   search, category listing and SKU lookup
* GET /search/resources/api/v2/categories category tree
* GET /wcs/resources/store/10351/hdm/physicalStore/ids         store id list
* GET /wcs/resources/store/10351/storelocator/byStoreIds       store directory

None of these paths is disallowed by robots.txt. Requests are throttled (small concurrency,
minimum interval) and cached in memory to keep load on the site low.
"""

from __future__ import annotations

import asyncio
import html
import math
import os
import random
import re
import time
import unicodedata
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

import httpx

from .models import (
    Availability,
    Category,
    FacetCount,
    ProductDetail,
    ProductSummary,
    Store,
    StoreRef,
)

BASE_URL = os.environ.get("HD_BASE_URL", "https://www.homedepot.com.mx")
CDN_URL = "https://cdn.homedepot.com.mx/"
STORE_ID = "10351"
CATALOG_ID = "10101"
LANG_ID = "-5"
CONTRACT_ID = "4000000000000000003"
DEFAULT_STORE = os.environ.get("HD_DEFAULT_STORE", "8702")  # same default the website uses (Coapa del Hueso, CDMX)
SEARCH_PROFILE = "HCL_V2_findProductsBySearchTermWithPrice"
CATEGORY_PROFILE = "HCL_V2_findProductsByCategoryWithPriceRange"
MAX_PAGE_SIZE = 24  # the API silently caps pages at 28

TZ_MX = timezone(timedelta(hours=-6))
SORT_CODES = {"relevance": "0", "price_asc": "3", "price_desc": "4"}
PROMO_FACETS = {
    "lower_price": "11003",  # Precio aún más bajo
    "special_buy": "11014",  # Compra especial
    "clearance": "11015",  # Gran remate
    "interest_free_months": "11018",  # Meses sin intereses
}
SALE_UNITS = {"EA": "pieza", "BX": "caja", "MTK": "m2", "MTR": "metro", "LTR": "litro", "KGM": "kg", "PR": "par"}
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "es-MX,es;q=0.9,en;q=0.8",
    "Referer": BASE_URL + "/",
}

STATES = {
    "aguascalientes": "Aguascalientes", "baja california": "Baja California",
    "baja california sur": "Baja California Sur", "campeche": "Campeche", "chiapas": "Chiapas",
    "chihuahua": "Chihuahua", "ciudad de mexico": "Ciudad de México", "coahuila": "Coahuila",
    "colima": "Colima", "durango": "Durango", "estado de mexico": "Estado de México",
    "guanajuato": "Guanajuato", "guerrero": "Guerrero", "hidalgo": "Hidalgo", "jalisco": "Jalisco",
    "michoacan": "Michoacán", "morelos": "Morelos", "nayarit": "Nayarit", "nuevo leon": "Nuevo León",
    "oaxaca": "Oaxaca", "puebla": "Puebla", "queretaro": "Querétaro", "quintana roo": "Quintana Roo",
    "san luis potosi": "San Luis Potosí", "sinaloa": "Sinaloa", "sonora": "Sonora", "tabasco": "Tabasco",
    "tamaulipas": "Tamaulipas", "tlaxcala": "Tlaxcala", "veracruz": "Veracruz", "yucatan": "Yucatán",
    "zacatecas": "Zacatecas",
}
STATE_ALIASES = {
    "cdmx": "ciudad de mexico", "df": "ciudad de mexico", "distrito federal": "ciudad de mexico",
    "mexico city": "ciudad de mexico", "edomex": "estado de mexico", "edo mex": "estado de mexico",
    "mexico": "estado de mexico", "state of mexico": "estado de mexico", "nl": "nuevo leon",
    "bc": "baja california", "bcs": "baja california sur", "qroo": "quintana roo", "slp": "san luis potosi",
    "michoacan de ocampo": "michoacan", "coahuila de zaragoza": "coahuila", "veracruz de ignacio de la llave": "veracruz",
}


class HDError(Exception):
    """Base error; message is safe to show to an MCP client."""


class QueryError(HDError):
    """Bad arguments from the caller."""


class UpstreamError(HDError):
    """homedepot.com.mx did not answer as expected."""


class BlockedError(UpstreamError):
    """The site's bot protection refused the request."""


def now_mx() -> str:
    return datetime.now(TZ_MX).replace(microsecond=0).isoformat()


def fold(text: str | None) -> str:
    """Lowercase, strip accents and collapse spaces, for forgiving matching."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9+]+", " ", text.lower()).strip()


def canonical_state(text: str | None) -> str | None:
    key = fold(text)
    if not key:
        return None
    key = STATE_ALIASES.get(key, key)
    return STATES.get(key)


def _num(value: Any) -> float | None:
    if value in (None, "", "X"):
        return None
    try:
        out = float(str(value).replace(",", ""))
    except ValueError:
        return None
    return out if math.isfinite(out) else None


def _int(value: Any) -> int | None:
    n = _num(value)
    return int(n) if n is not None else None


def cdn(path: str | None) -> str | None:
    if not path:
        return None
    path = path.replace("/hclstore/HDM-CAS/", "").lstrip("/")
    return CDN_URL + path


def clean_text(text: str | None, limit: int = 2000) -> str | None:
    if not text:
        return None
    text = re.sub(r"<br\s*/?>|</p>|</li>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text).replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    return text[:limit] if text else None


def parse_part_number(value: str) -> str:
    """Accept a SKU (246787, 246787P) or a product URL (.../p/...-246787) and return the SKU."""
    value = (value or "").strip()
    m = re.search(r"(\d{4,9})[pP]?/?(?:[?#].*)?$", value)
    if not m:
        raise QueryError(f"'{value}' is not a Home Depot Mexico part number or product URL.")
    return m.group(1)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# --------------------------------------------------------------------------- parsing


def parse_store(raw: dict) -> Store:
    attrs = {a.get("name"): a.get("value") for a in raw.get("Attribute") or []}
    name = ((raw.get("Description") or [{}])[0].get("displayStoreName") or raw.get("storeName") or "").strip()
    city = (raw.get("city") or "").strip()
    if city.isupper():
        city = city.title()
    hours = attrs.get("StoreHours")
    if hours:
        hours = re.sub(r"(?<=[a-z0-9])(?=(Lunes|Martes|Miércoles|Jueves|Viernes|Sábado|Domingo))", "; ", hours).strip()
    state_raw = (raw.get("stateOrProvinceName") or "").strip()
    return Store(
        store_number=str(raw.get("storeName")),
        store_id=str(raw.get("uniqueID")),
        market_id=str(attrs.get("MarketId") or ""),
        name=name.title() if name.isupper() else name,
        city=city,
        state=canonical_state(state_raw) or state_raw.title(),
        address=", ".join(x.strip() for x in raw.get("addressLine") or [] if x and x.strip()),
        postal_code=(raw.get("postalCode") or "").strip() or None,
        phone=(raw.get("telephone1") or "").strip() or None,
        latitude=_num(raw.get("latitude")),
        longitude=_num(raw.get("longitude")),
        hours=hours,
        region=attrs.get("DistrictDesc"),
    )


def store_ref(s: Store) -> StoreRef:
    return StoreRef(store_number=s.store_number, name=s.name, city=s.city, state=s.state)


def _attr_values(attr: dict) -> list[str]:
    out: list[str] = []
    for v in attr.get("values") or []:
        val = v.get("value")
        if isinstance(val, list):
            out.extend(str(x) for x in val)
        elif val not in (None, ""):
            out.append(str(val))
    return out


def _promotions(attrs: Iterable[dict], store_number: str) -> tuple[list[str], bool]:
    """Promo badges (PROMOICON_*) active for the store, plus the extended-catalog flag."""
    promos: list[str] = []
    extended = False
    for a in attrs:
        ident = a.get("identifier") or ""
        if not ident.startswith("PROMOICON_"):
            continue
        values = _attr_values(a)
        if values and store_number not in values:
            continue
        if ident == "PROMOICON_VF":
            extended = True
            continue
        label = (a.get("name") or ident.removeprefix("PROMOICON_")).strip()
        if label and label not in promos:
            promos.append(label)
    return promos, extended


def _prices(raw: dict, store_number: str) -> tuple[float | None, float | None]:
    price = _num(raw.get(f"x_prices.{store_number}.mxn"))
    list_price = _num(raw.get(f"x_prices.{store_number}.field1"))
    offer = display = None
    for p in raw.get("price") or []:
        if p.get("usage") == "Offer":
            offer = _num(p.get("value"))
            lp = (p.get("field1") or {}).get("LP") if isinstance(p.get("field1"), dict) else None
            list_price = list_price or _num(lp)
        elif p.get("usage") == "Display":
            display = _num(p.get("value"))
    if price is None:
        price = offer if offer else None
    if list_price is None and display and price and display > price:
        list_price = display
    if price is not None and price <= 0:
        price = None
    if list_price is not None and (price is None or list_price <= price):
        list_price = None
    return price, list_price


def parse_product(raw: dict, store: Store) -> ProductSummary:
    return ProductSummary(**_summary_fields(raw, store))


def _summary_fields(raw: dict, store: Store) -> dict:
    sn, sl, mk = store.store_number, store.store_id, store.market_id
    attrs = raw.get("attributes") or []
    promos, extended = _promotions(attrs, sn)
    price, list_price = _prices(raw, sn)
    stock = _int(raw.get(f"inventories.{sl}.quantity"))
    market_stock = _int(raw.get(f"inventories.M{mk}.quantity"))
    availability: Availability
    if stock is not None and stock > 0:
        availability = "in_stock"
    elif extended:
        availability = "extended_catalog"
    elif stock is not None:
        availability = "out_of_stock"
    else:
        availability = "unknown"
    rating = _num(raw.get("x_ratings.rating"))
    reviews = _int(raw.get("x_ratings.total_reviews")) or 0
    model = next((_attr_values(a)[0] for a in attrs if a.get("identifier") == "MODELO" and _attr_values(a)), None)
    part = str(raw.get("partNumber") or "")
    if part[-1:] in ("P", "p") and part[:-1].isdigit():
        part = part[:-1]
    href = (raw.get("seo") or {}).get("href") or f"/p/{part}"
    unit = raw.get("x_measurements.weightMeasure")
    return dict(
        part_number=part,
        name=(raw.get("name") or "").strip(),
        brand=(raw.get("manufacturer") or None),
        model=model,
        url=BASE_URL + href,
        image_url=cdn(raw.get("thumbnailRaw") or raw.get("thumbnail")),
        price=price,
        list_price=list_price,
        discount_pct=round((1 - price / list_price) * 100, 1) if price and list_price else None,
        on_sale=bool(price and list_price),
        promotions=promos,
        rating=rating if reviews and rating else None,
        review_count=reviews,
        availability=availability,
        store_stock=stock,
        market_stock=market_stock,
        delivery_days=_int(raw.get(f"x_itemleadtime.{sn}")),
        same_day_delivery=str(raw.get(f"x_itemsameday.{sn}", "")).lower() == "true",
        sale_unit=SALE_UNITS.get(unit, unit) if unit else None,
    )


def parse_product_detail(raw: dict, store: Store) -> ProductDetail:
    fields = _summary_fields(raw, store)
    attrs = raw.get("attributes") or []
    specs: dict[str, str] = {}
    upc = None
    for a in attrs:
        vals = _attr_values(a)
        if a.get("identifier") == "UPC" and vals:
            upc = vals[0]
        if str(a.get("displayable")).lower() == "true" and vals and a.get("name"):
            specs[a["name"].strip()] = ", ".join(vals)
    files = [x.get("identifier") for x in raw.get("attachments") or [] if x.get("identifier")]
    files += [x for x in raw.get("attachments.url") or [] if x not in files]
    images = [cdn(f) for f in files if f.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))]
    if not images and raw.get("fullImage"):
        images = [cdn(raw["fullImage"])]
    docs = [cdn(f) for f in files if f.lower().endswith(".pdf")]
    sn = store.store_number

    def loc(key: str) -> str | None:
        v = raw.get(f"x_itemlocation.{sn}.{key}")
        return None if v in (None, "", "X", "0") else str(v)

    return ProductDetail(
        **fields,
        upc=upc,
        description=clean_text(raw.get("longDescription") or raw.get("shortDescription")),
        specifications=specs,
        images=[i for i in images if i][:12],
        documents=[d for d in docs if d],
        aisle=loc("aisle"),
        bay=loc("bay"),
        department=loc("description"),
    )


def parse_facets(raw: dict) -> tuple[list[FacetCount], list[FacetCount]]:
    brands: list[FacetCount] = []
    promos: list[FacetCount] = []
    for f in raw.get("facets") or []:
        target = brands if f.get("value") == "manufacturer.raw" else promos if f.get("name") == "Promociones" else None
        if target is None:
            continue
        for e in f.get("entry") or []:
            target.append(FacetCount(value=str(e.get("label")), count=_int(e.get("count")) or 0))
    brands.sort(key=lambda x: -x.count)
    return brands[:15], promos


def flatten_categories(contents: list[dict]) -> list[tuple[Category, str | None]]:
    """Category tree -> flat list of (Category, parent_id)."""
    out: list[tuple[Category, str | None]] = []

    def walk(node: dict, parent: str | None, path: list[str], depth: int) -> None:
        name = (node.get("name") or "").strip()
        children = node.get("children") or []
        here = path + [name]
        href = (node.get("seo") or {}).get("href") or ""
        out.append(
            (
                Category(
                    category_id=str(node.get("id") or node.get("uniqueID")),
                    name=name,
                    path=" > ".join(here),
                    url=BASE_URL + href,
                    depth=depth,
                    child_count=len(children),
                ),
                parent,
            )
        )
        for ch in children:
            walk(ch, str(node.get("id") or node.get("uniqueID")), here, depth + 1)

    for top in contents or []:
        walk(top, None, [], 0)
    return out


# --------------------------------------------------------------------------- HTTP


class TTLCache:
    def __init__(self, max_items: int = 2000):
        self.max_items = max_items
        self._data: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    def get(self, key: str) -> Any | None:
        hit = self._data.get(key)
        if not hit:
            return None
        expires, value = hit
        if expires < time.monotonic():
            self._data.pop(key, None)
            return None
        self._data.move_to_end(key)
        return value

    def set(self, key: str, value: Any, ttl: float) -> None:
        self._data[key] = (time.monotonic() + ttl, value)
        self._data.move_to_end(key)
        while len(self._data) > self.max_items:
            self._data.popitem(last=False)


class HDClient:
    """Polite async JSON client: concurrency limit, min interval, retries with exponential backoff,
    in-memory TTL cache, optional proxy, and a curl_cffi (browser TLS) fallback if Akamai blocks httpx."""

    def __init__(
        self,
        proxy_url: str | None = None,
        concurrency: int = 4,
        min_interval: float = 0.15,
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.proxy_url = proxy_url
        self._sem = asyncio.Semaphore(concurrency)
        self._min_interval = min_interval
        self._last = 0.0
        self._lock = asyncio.Lock()
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._use_browser_tls = os.environ.get("HD_BROWSER_TLS") == "1"
        self.cache = TTLCache()
        self.requests_made = 0

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=BASE_URL,
                headers=HEADERS,
                timeout=self._timeout,
                follow_redirects=True,
                proxy=self.proxy_url if not self._transport else None,
                transport=self._transport,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _throttle(self) -> None:
        async with self._lock:
            wait = self._last + self._min_interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()

    async def _fetch_browser_tls(self, path: str, params: list[tuple[str, str]]) -> tuple[int, str, str]:
        from curl_cffi.requests import AsyncSession  # optional dependency

        async with AsyncSession(impersonate="chrome", proxy=self.proxy_url, timeout=self._timeout) as s:
            r = await s.get(BASE_URL + path, params=params, headers={k: v for k, v in HEADERS.items() if k != "User-Agent"})
            return r.status_code, r.headers.get("content-type", ""), r.text

    async def _fetch(self, path: str, params: list[tuple[str, str]]) -> tuple[int, str, str]:
        if self._use_browser_tls:
            return await self._fetch_browser_tls(path, params)
        r = await self._http().get(path, params=params)
        return r.status_code, r.headers.get("content-type", ""), r.text

    async def get_json(self, path: str, params: list[tuple[str, str]], ttl: float = 600.0) -> dict:
        key = path + "?" + "&".join(f"{k}={v}" for k, v in params)
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        last_err: Exception | None = None
        for attempt in range(4):
            async with self._sem:
                await self._throttle()
                try:
                    self.requests_made += 1
                    status, ctype, text = await self._fetch(path, params)
                except (httpx.TransportError, OSError) as exc:
                    last_err = UpstreamError(f"Network error talking to homedepot.com.mx: {exc.__class__.__name__}")
                    status, ctype, text = 0, "", ""
                except ImportError:
                    self._use_browser_tls = False
                    raise BlockedError("Blocked by homedepot.com.mx bot protection and curl_cffi is not installed.") from None
            if status == 200 and text.lstrip().startswith(("{", "[")):
                import json

                data = json.loads(text)
                self.cache.set(key, data, ttl)
                return data
            if status in (403, 401) or (status == 200 and "html" in ctype):
                if not self._use_browser_tls:
                    try:
                        import curl_cffi  # noqa: F401

                        self._use_browser_tls = True
                        continue
                    except ImportError:
                        pass
                last_err = BlockedError(
                    "homedepot.com.mx refused the request (bot protection, HTTP %s). Try again later or configure "
                    "an Apify residential proxy (country MX)." % status
                )
            elif status == 404:
                raise UpstreamError(f"homedepot.com.mx returned 404 for {path}")
            elif status:
                last_err = UpstreamError(f"homedepot.com.mx returned HTTP {status}")
            await asyncio.sleep(min(8.0, 0.6 * 2**attempt) + random.random() * 0.3)
        raise last_err or UpstreamError("homedepot.com.mx did not answer")


# --------------------------------------------------------------------------- catalog service


class HomeDepotMX:
    """High-level operations used by the MCP tools and the batch mode."""

    STORE_TTL = 24 * 3600
    CATEGORY_TTL = 24 * 3600
    PRODUCT_TTL = 600

    def __init__(self, client: HDClient | None = None):
        self.client = client or HDClient()
        self._stores: dict[str, Store] = {}
        self._stores_at = 0.0
        self._stores_lock = asyncio.Lock()

    # ---- stores
    async def stores(self) -> dict[str, Store]:
        if self._stores and time.monotonic() - self._stores_at < self.STORE_TTL:
            return self._stores
        async with self._stores_lock:
            if self._stores and time.monotonic() - self._stores_at < self.STORE_TTL:
                return self._stores
            ids = await self.client.get_json(
                f"/wcs/resources/store/{STORE_ID}/hdm/physicalStore/ids", [("responseFormat", "json")], ttl=self.STORE_TTL
            )
            retail = [
                str(s["uniqueID"])
                for block in ids.get("DataList") or []
                for s in block.get("PhysicalStore") or []
                if str(s.get("storeName", "")).isdigit() and len(str(s.get("storeName"))) <= 4  # 6-digit = dropship suppliers
            ]
            stores: dict[str, Store] = {}
            for i in range(0, len(retail), 20):
                params = [("physicalStoreId", x) for x in retail[i : i + 20]] + [("responseFormat", "json")]
                data = await self.client.get_json(
                    f"/wcs/resources/store/{STORE_ID}/storelocator/byStoreIds", params, ttl=self.STORE_TTL
                )
                for raw in data.get("PhysicalStore") or []:
                    st = parse_store(raw)
                    stores[st.store_number] = st
            if not stores:
                raise UpstreamError("Could not load the Home Depot Mexico store directory.")
            self._stores, self._stores_at = stores, time.monotonic()
            return stores

    async def resolve_store(self, store: str | None) -> Store:
        """Store number (8772), store name ('Zapopan Acueducto'), city or state -> one Store."""
        stores = await self.stores()
        q = (store or DEFAULT_STORE).strip()
        if q in stores:
            return stores[q]
        key = fold(q)
        for field in ("name", "city"):
            exact = [s for s in stores.values() if fold(getattr(s, field)) == key]
            if exact:
                return sorted(exact, key=lambda s: s.store_number)[0]
        state = canonical_state(q)
        if state:
            in_state = [s for s in stores.values() if s.state == state]
            if in_state:
                return sorted(in_state, key=lambda s: s.store_number)[0]
        partial = [s for s in stores.values() if key and (key in fold(s.name) or key in fold(s.city))]
        if partial:
            return sorted(partial, key=lambda s: s.store_number)[0]
        raise QueryError(f"No Home Depot Mexico store matches '{store}'. Use find_stores to list store numbers.")

    async def find_stores(
        self,
        query: str | None = None,
        state: str | None = None,
        city: str | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        radius_km: float = 25.0,
        limit: int = 20,
    ) -> tuple[int, list[Store]]:
        stores = list((await self.stores()).values())
        if state:
            st = canonical_state(state)
            if not st:
                raise QueryError(f"Unknown Mexican state '{state}'.")
            stores = [s for s in stores if s.state == st]
        if city:
            c = fold(city)
            stores = [s for s in stores if c in fold(s.city)]
        if query:
            q = fold(query)
            stores = [s for s in stores if q in fold(f"{s.name} {s.city} {s.address} {s.store_number} {s.postal_code}")]
        if latitude is not None and longitude is not None:
            out = []
            for s in stores:
                if s.latitude is None or s.longitude is None:
                    continue
                d = haversine_km(latitude, longitude, s.latitude, s.longitude)
                if d <= radius_km:
                    out.append(s.model_copy(update={"distance_km": round(d, 2)}))
            stores = sorted(out, key=lambda s: s.distance_km or 0)
        else:
            stores = sorted(stores, key=lambda s: (s.state, s.city, s.name))
        return len(stores), stores[:limit]

    # ---- products
    def _ctx(self, store: Store) -> list[tuple[str, str]]:
        return [
            ("storeId", STORE_ID),
            ("catalogId", CATALOG_ID),
            ("langId", LANG_ID),
            ("physicalStoreId", store.store_number),
            ("marketId", store.market_id),
            ("stLocId", store.store_id),
            ("contractId", CONTRACT_ID),
            ("currency", "MXN"),
        ]

    async def search(
        self,
        store: Store,
        query: str | None = None,
        category_id: str | None = None,
        sort: str = "relevance",
        page: int = 1,
        page_size: int = 10,
        brand: str | None = None,
        min_price: float | None = None,
        max_price: float | None = None,
        promotion: str = "any",
        assortment: str = "all",
    ) -> tuple[dict, list[ProductSummary]]:
        if not query and not category_id:
            raise QueryError("Pass a search query or a category_id.")
        page_size = max(1, min(MAX_PAGE_SIZE, page_size))
        page = max(1, page)
        params = self._ctx(store)
        if category_id:
            params += [("profileName", CATEGORY_PROFILE), ("categoryId", str(category_id))]
            if query:
                params.append(("searchTerm", query))
        else:
            params += [("profileName", SEARCH_PROFILE), ("searchTerm", query or "")]
        params += [
            ("limit", str(page_size)),
            ("offset", str((page - 1) * page_size)),
            ("orderBy", SORT_CODES.get(sort, "0")),
            ("categoryDepth", "0"),
        ]
        client_brand = None
        if brand:
            if "+" in brand:  # the API cannot match '+' inside a facet value (e.g. BLACK+DECKER)
                client_brand = fold(brand)
            else:
                params.append(("facet", f'manufacturer.raw:"{brand.strip().upper()}"'))
        if min_price is not None:
            params.append(("minPrice", str(int(min_price))))
        if max_price is not None:
            params.append(("maxPrice", str(int(math.ceil(max_price)))))
        if promotion and promotion != "any":
            code = PROMO_FACETS.get(promotion)
            if not code:
                raise QueryError(f"Unknown promotion '{promotion}'.")
            params.append(("facet", f'facets.{code}.value.raw:"{store.store_number}"'))
        if assortment == "store":
            params.append(("facet", f"store.only:{store.store_number}_11013_49067"))
        elif assortment == "extended_catalog":
            params.append(("facet", f"extended.catalog:{store.store_number}_11013_49067#50"))
        raw = await self.client.get_json("/search/resources/api/v2/products", params, ttl=self.PRODUCT_TTL)
        products = [parse_product(c, store) for c in raw.get("contents") or []]
        if client_brand:
            products = [p for p in products if fold(p.brand) == client_brand]
        return raw, products

    async def lookup(self, store: Store, part_numbers: list[str]) -> dict[str, dict]:
        """SKU -> raw item dict (detail view), batching 25 SKUs per request."""
        out: dict[str, dict] = {}
        for i in range(0, len(part_numbers), 25):
            chunk = part_numbers[i : i + 25]
            params = self._ctx(store) + [("partNumber", p) for p in chunk]
            raw = await self.client.get_json("/search/resources/api/v2/products", params, ttl=self.PRODUCT_TTL)
            for c in raw.get("contents") or []:
                pn = str(c.get("partNumber") or "")
                out[pn[:-1] if pn[-1:] in ("P", "p") else pn] = c
        return out

    # ---- categories
    async def categories(self) -> list[tuple[Category, str | None]]:
        raw = await self.client.get_json(
            "/search/resources/api/v2/categories",
            [("storeId", STORE_ID), ("depthAndLimit", "-1,-1"), ("contractId", CONTRACT_ID), ("langId", LANG_ID)],
            ttl=self.CATEGORY_TTL,
        )
        return flatten_categories(raw.get("contents") or [])
