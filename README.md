# Home Depot Mexico MCP Server & Scraper: prices, stock by store and deals for AI agents

**Live public catalog of The Home Depot Mexico (homedepot.com.mx)** as a Model Context Protocol (MCP) server that
Claude, ChatGPT, Cursor, n8n or any MCP-compatible AI agent can call, plus a classic batch scraper that exports
products to a dataset.

For any product and any of the **145 Home Depot stores in Mexico** you get:

- current **price in MXN** (IVA included), regular price, **% discount** and promo badges
  (*Precio aún más bajo*, *Compra especial*, *Gran remate*, *Meses sin intereses*, *Hipoteca Verde*)
- **units in stock at the store**, stock in the store's market, home-delivery lead time and same-day delivery flag
- **extended catalog** detection (items shipped from the supplier, not on the shelf)
- rating and review count, brand, model, UPC, specifications, images and PDF manuals, aisle/bay when published
- store directory with address, postal code, phone, hours and coordinates; category tree (~1,000 categories)

It uses the same public JSON endpoints the website calls (HTTP only, no browser), with throttling and caching, so
calls are fast and cheap. No login, cart or personal data is ever touched.

## What can an AI agent do with it?

| Ask your agent… | Tool |
|---|---|
| "How much is a Truper wheelbarrow at Home Depot Zapopan?" | `search_products` |
| "Cheapest 20V cordless drills on sale in Monterrey" | `search_products` (`sort=price_asc`, `promotion=lower_price`) |
| "List the cordless drill category, cheapest first" | `list_categories` → `browse_category` |
| "Full specs, manual and aisle of SKU 246787" | `get_product_details` |
| "Which Home Depot in Jalisco has SKU 246787 in stock today?" | `check_store_availability` |
| "Did any of these 30 SKUs change price since last week?" | `check_prices` (with `reference_prices`) |
| "Home Depot stores within 15 km of Guadalajara" | `find_stores` (free) |

**Who uses it:** contractors and builders preparing quotes (*cotizaciones*), procurement teams, interior designers,
hardware-store owners benchmarking prices, deal hunters, price-intelligence analysts and shopping assistants.

## Pricing (pay per event)

You pay only for successful calls. No subscription, idle Standby time costs nothing extra.

| Event | When it is charged | Price (USD) | 1,000 events |
|---|---|---|---|
| `product-search` | `search_products`, `browse_category` (one page, up to 24 products with price and stock) | $0.003 | $3 |
| `product-detail` | each product returned by `get_product_details` | $0.002 | $2 |
| `price-check` | each SKU returned by `check_prices` | $0.001 | $1 |
| `store-check` | each store queried by `check_store_availability` | $0.001 | $1 |
| `product-result` | each dataset row in a batch (non-MCP) run | $0.002 | $2 |
| `find_stores`, `list_categories`, `get_server_info` | never | free | free |

Paid tools are charged before the work (detail and price checks only for SKUs that exist). When your spending
limit is reached the server answers with a clear error, so an autonomous agent can never overspend.

## Connect it to your MCP client

Streamable HTTP endpoint; authenticate with your Apify API token as a Bearer token.

```
https://TymdVA4n6cJXVsgVH.apify.actor/mcp
```

**Claude Desktop / Claude Code / Cursor** (`mcpServers` config):

```json
{
  "mcpServers": {
    "home-depot-mexico": {
      "type": "http",
      "url": "https://TymdVA4n6cJXVsgVH.apify.actor/mcp",
      "headers": { "Authorization": "Bearer <YOUR_APIFY_TOKEN>" }
    }
  }
}
```

**Claude Code CLI:**

```bash
claude mcp add --transport http home-depot-mexico \
  https://TymdVA4n6cJXVsgVH.apify.actor/mcp \
  --header "Authorization: Bearer $APIFY_TOKEN"
```

**Python (FastMCP client):**

```python
from fastmcp import Client
from fastmcp.client.auth import BearerAuth

async with Client("https://TymdVA4n6cJXVsgVH.apify.actor/mcp", auth=BearerAuth(APIFY_TOKEN)) as c:
    r = await c.call_tool("search_products", {"query": "taladro", "store": "Zapopan Acueducto", "page_size": 3})
    print(r.structured_content)
```

It also works through Apify's hosted MCP gateway at `https://mcp.apify.com`.

## Example: `search_products`

Input:

```json
{ "query": "taladro", "store": "8772", "page_size": 2 }
```

Output excerpt (real values captured at store 8772 Zapopan Acueducto on 2026-12-14; only one of the returned products is shown):

```json
{
  "query": "taladro",
  "store": { "store_number": "8772", "name": "Zapopan Acueducto", "city": "Zapopan", "state": "Jalisco" },
  "total_results": 65,
  "page": 1,
  "page_size": 2,
  "sort": "relevance",
  "products": [
    {
      "part_number": "246787",
      "name": "MICROTECH KIT DE DESTORNILLADOR ELÉCTRICO DE PRECISIÓN",
      "brand": "RYOBI",
      "url": "https://www.homedepot.com.mx/p/ryobi-microtech-kit-de-destornillador-electrico-de-precision-fvd02k-246787",
      "image_url": "https://cdn.homedepot.com.mx/productos/246787/246787.jpg",
      "price": 877.0,
      "list_price": 997.0,
      "discount_pct": 12.0,
      "on_sale": true,
      "promotions": ["Precio Aún Más Bajo", "Meses sin intereses", "Compra Especial"],
      "rating": 4.6,
      "review_count": 135,
      "availability": "in_stock",
      "store_stock": 16,
      "market_stock": 71,
      "delivery_days": 1,
      "same_day_delivery": false,
      "sale_unit": "caja"
    }
  ],
  "brands": [{ "value": "MILWAUKEE", "count": 15 }, { "value": "BOSCH", "count": 14 }],
  "promotion_counts": [{ "value": "Precio aún más bajo", "count": 8 }, { "value": "Gran Remate", "count": 4 }],
  "checked_at": "2026-12-14T00:20:00-06:00"
}
```

`availability` is `in_stock`, `out_of_stock`, `extended_catalog` (ships from supplier) or `unknown`.

## Batch mode (no MCP)

A normal run (Console, API or schedule) exports one keyword search, one category or a SKU list to the dataset,
one charged `product-result` row per product, and stops cleanly at your charge limit.

```json
{ "mode": "search", "query": "pintura vinilica", "store": "Monterrey", "sort": "price_asc", "maxItems": 100 }
```

```json
{ "mode": "products", "partNumbers": ["246787", "154152"], "store": "8772" }
```

Schedule the second one daily to build your own price history.

## Data notes

- Prices and stock are **per store**. Default store is 8702 (Coapa del Hueso, CDMX), the website's default for
  anonymous visitors. Pass a store number, store name, city or state.
- Prices are what the public website shows; online coupons, Pro/volume pricing and cart-level discounts are not
  included. Stock is the store count reported by the site and can lag the shelf.
- `check_prices` compares against the `reference_prices` you pass, or else the last price this server saw for that
  SKU in that store (`last_seen_at`).
- Timestamps are ISO 8601 in Mexico City time (UTC-6).
- Only public product and store information is collected. This Actor is not affiliated with or endorsed by
  The Home Depot. You are responsible for using the data in line with homedepot.com.mx terms and applicable law.

## More Mexico data Actors by the same developer

| Actor | Source | Best for | Price |
|---|---|---|---|
| **[Mexico SAT 69-B EFOS Blacklist Checker](https://apify.com/mibaowlaw/mx-sat-69b-checker)** | SAT (Art. 69-B CFF) | RFC compliance, KYC, supplier due diligence | `$5.00 / 1,000` checks |
| **[Mexico DOF Intelligence Scraper](https://apify.com/mibaowlaw/mx-dof-intelligence-scraper)** | Diario Oficial de la Federación | Daily regulatory monitoring & clean Markdown for RAG | `$10.00 / 1,000` documents |
| **[Mexico Gas Prices API (CNE)](https://apify.com/mibaowlaw/mx-fuel-prices-cne)** | CNE (ex-CRE) Open Data | Current Magna, Premium & Diesel prices by GPS radius or state | `$2.00 / 1,000` stations |
| **[Mexico Government Tenders API (ComprasMX)](https://apify.com/mibaowlaw/mx-comprasmx-tenders-scraper)** | ComprasMX Open Data | Federal *licitaciones públicas*, CUCoP codes & deadlines | `$15.00 / 1,000` tenders |
| **[Mexico Trademark Search API (IMPI)](https://apify.com/mibaowlaw/mx-impi-trademark-monitor)** | IMPI Marcanet 2.0 | Brand clearance, Nice class lookup & expiration tracking | `$20.00 / 1,000` records |
| **[Mexico B2B Leads API (INEGI DENUE)](https://apify.com/mibaowlaw/mx-inegi-denue-prospector)** | INEGI DENUE (5M+ businesses) | B2B prospecting by SCIAN activity, state or GPS radius | `$3.00 / 1,000` leads |
| **[Mexico Gas Prices API & MCP Server](https://apify.com/mibaowlaw/mexico-gas-prices-mcp-server-live-cne-fuel-prices-by-station)** | CNE + INEGI DENUE | Price trends, price changes, city rankings and station reports for AI agents | from `$0.01` per tool call |

## Run it yourself

```bash
pip install -r requirements-dev.txt
pytest                       # offline tests on real captured responses + live tests when the site is reachable
pytest -m "not live"         # offline only
HD_FORCE_MCP=1 python -m src # local MCP server on :3000/mcp
apify push                   # deploy (Standby is enabled in .actor/actor.json)
```

Environment variables: `HD_DEFAULT_STORE` (default `8702`), `HD_PROXY_URL` (optional proxy),
`HD_BROWSER_TLS=1` (start with the curl_cffi browser-TLS client; it is also used automatically if the site's bot
protection refuses plain HTTP).

**Keywords:** Home Depot Mexico API, Home Depot México precios, homedepot.com.mx scraper, inventario por tienda,
ferretería, materiales de construcción, herramientas, price monitoring Mexico, retail MCP server, cotizaciones.
