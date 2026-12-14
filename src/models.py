"""Pydantic v2 output models. Flat, typed, no raw HTML, MXN prices, ISO 8601 timestamps in UTC-6."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Availability = Literal["in_stock", "out_of_stock", "extended_catalog", "unknown"]
Sort = Literal["relevance", "price_asc", "price_desc"]
Promotion = Literal["any", "lower_price", "special_buy", "clearance", "interest_free_months"]
Assortment = Literal["all", "store", "extended_catalog"]


class StoreRef(BaseModel):
    store_number: str = Field(description="Home Depot Mexico store number, e.g. 8772.")
    name: str
    city: str
    state: str


class Store(StoreRef):
    store_id: str = Field(description="Internal location id (stLocId) used for inventory.")
    market_id: str
    address: str
    postal_code: str | None = None
    phone: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    hours: str | None = None
    region: str | None = Field(None, description="Home Depot district, e.g. OCCIDENTE, NORTE, DF.")
    distance_km: float | None = None


class StoreList(BaseModel):
    total_matches: int
    stores: list[Store]


class ProductSummary(BaseModel):
    part_number: str = Field(description="Home Depot Mexico SKU (número de artículo), e.g. 246787.")
    name: str
    brand: str | None = None
    model: str | None = None
    url: str
    image_url: str | None = None
    price: float | None = Field(None, description="Current selling price at the store, MXN, IVA included.")
    list_price: float | None = Field(None, description="Regular price before discount, only when on sale.")
    discount_pct: float | None = None
    on_sale: bool = False
    promotions: list[str] = Field(default_factory=list, description="Active promo badges at the store.")
    rating: float | None = None
    review_count: int = 0
    availability: Availability = "unknown"
    store_stock: int | None = Field(None, description="Units on hand at the selected store.")
    market_stock: int | None = Field(None, description="Units reported for the store's market (region).")
    delivery_days: int | None = Field(None, description="Home delivery lead time in days from this store.")
    same_day_delivery: bool = False
    sale_unit: str | None = None


class ProductDetail(ProductSummary):
    upc: str | None = None
    description: str | None = None
    specifications: dict[str, str] = Field(default_factory=dict)
    images: list[str] = Field(default_factory=list)
    documents: list[str] = Field(default_factory=list, description="PDF manuals / guides.")
    aisle: str | None = None
    bay: str | None = None
    department: str | None = None


class FacetCount(BaseModel):
    value: str
    count: int


class SearchResult(BaseModel):
    query: str | None = None
    category_id: str | None = None
    category_path: list[str] = Field(default_factory=list)
    store: StoreRef
    total_results: int
    page: int
    page_size: int
    sort: Sort
    products: list[ProductSummary]
    brands: list[FacetCount] = Field(default_factory=list, description="Top brands in the full result set.")
    promotion_counts: list[FacetCount] = Field(default_factory=list)
    checked_at: str


class ProductDetails(BaseModel):
    store: StoreRef
    products: list[ProductDetail]
    not_found: list[str] = Field(default_factory=list)
    checked_at: str


class PriceCheck(BaseModel):
    part_number: str
    name: str | None = None
    found: bool = True
    price: float | None = None
    list_price: float | None = None
    on_sale: bool = False
    discount_pct: float | None = None
    availability: Availability = "unknown"
    store_stock: int | None = None
    reference_price: float | None = Field(None, description="Price you passed in reference_prices.")
    last_seen_price: float | None = Field(None, description="Price this server saw on a previous check.")
    last_seen_at: str | None = None
    price_change: float | None = Field(None, description="price - (reference_price or last_seen_price).")
    price_change_pct: float | None = None
    url: str | None = None


class PriceCheckResult(BaseModel):
    store: StoreRef
    items: list[PriceCheck]
    changed: int = Field(description="Items whose price differs from the reference or last seen price.")
    checked_at: str


class StoreOffer(BaseModel):
    store: Store
    part_number: str
    found: bool = True
    price: float | None = None
    list_price: float | None = None
    on_sale: bool = False
    availability: Availability = "unknown"
    store_stock: int | None = None
    promotions: list[str] = Field(default_factory=list)


class AvailabilityResult(BaseModel):
    part_numbers: list[str]
    stores_checked: int
    offers: list[StoreOffer] = Field(description="One row per store x SKU; in-stock first, then cheapest, then nearest.")
    cheapest_price: float | None = None
    most_expensive_price: float | None = None
    stores_with_stock: int = 0
    checked_at: str


class Category(BaseModel):
    category_id: str
    name: str
    path: str
    url: str
    depth: int
    child_count: int = 0


class CategoryList(BaseModel):
    parent_id: str | None = None
    total: int
    categories: list[Category]


class ServerInfo(BaseModel):
    source: str
    stores_known: int
    default_store: str
    pricing: dict[str, str]
    notes: list[str]
    checked_at: str
