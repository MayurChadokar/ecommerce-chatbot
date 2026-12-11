"""Request-time product verification. No vector writes or price/stock cache."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import math
import json
import os
import threading
import time

from product_availability import availability_fields
from product_index import product_image_url, product_url
from product_pricing import price_number, pricing_fields


def worker_count():
    """Bound live API concurrency while allowing one default search batch per wave."""
    try:
        value = int(os.getenv("LOTUS_LIVE_ENRICHMENT_WORKERS", "12"))
        return value if 1 <= value <= 24 else 12
    except ValueError:
        return 12


_pool = ThreadPoolExecutor(max_workers=worker_count(), thread_name_prefix="lotus-live")
_slots = threading.BoundedSemaphore(24)
PRICE_FIELDS = ("price", "product_mrp", "product_msrp", "selling_price", "mrp",
                "store_offer_price", "eff_price", "discount_amount", "discount_percent")
VERIFICATION_NOTICE = {
    "title": "Verify live price & stock",
    "message": "Live price or stock could not be verified for some products. "
               "Catalogue prices are last-known and may change. "
               "Use View product to confirm the current price and availability before buying.",
}


def enabled():
    return os.getenv("LOTUS_LIVE_ENRICHMENT", "false").lower() == "true"


def deadline_seconds():
    try:
        value = float(os.getenv("LOTUS_LIVE_ENRICHMENT_TIMEOUT", "6"))
        return value if math.isfinite(value) and 0 < value <= 30 else 6.0
    except ValueError:
        return 6.0


class LiveResults(list):
    """Keep verification/error metadata request-local, including empty results."""
    def __init__(self, records, metadata, error=None, *, nearest_above_budget=None):
        super().__init__(records)
        self.verification = metadata
        self.verification_error = error
        self.nearest_above_budget = nearest_above_budget


def merge_live(record, detail, city):
    result = dict(record)
    catalogue_price = price_number(record.get("selling_price")) or price_number(record.get("price")) or price_number(record.get("product_mrp"))
    result["snapshot_instock"] = record.get("instock", "Unknown")
    for key in PRICE_FIELDS:
        result.pop(key, None)
    result.update(price=None, price_verified=False, price_source="unverified",
                  live_checked=True, source="sql_snapshot",
                  web_display_verified=False, web_display_source="unverified",
                  catalogue_price=catalogue_price, catalogue_fallback=True,
                  verification_message="Current price and stock could not be verified.",
                  **availability_fields(city=city))
    if isinstance(detail, dict) and detail.get("error_code") == "web_display_disabled":
        result.update(web_display=False, web_display_verified=True,
                      web_display_source="live_api", catalogue_fallback=False,
                      verification_message="Product is not enabled for website display.")
        result.pop("catalogue_price", None)
        return result
    if not isinstance(detail, dict) or detail.get("error"):
        return result
    if str(detail.get("product_id")) != str(record["product_id"]):
        return result
    if detail.get("source") != "live_api":
        return result
    old_sku, new_sku = str(record.get("sku") or "").strip(), str(detail.get("product_sku") or "").strip()
    if old_sku and new_sku and old_sku.casefold() != new_sku.casefold():
        return result
    if detail.get("stock_city") != city:
        return result
    result.update(source="live_api", checked_at=detail.get("checked_at") or datetime.now(timezone.utc).isoformat())
    live_image = product_image_url(detail.get("product_image"))
    if live_image:
        result["image_url"] = live_image
    if detail.get("web_display_verified"):
        result.update(web_display=bool(detail.get("web_display")),
                      web_display_verified=True, web_display_source="live_api")
    live_url = product_url(detail.get("uri_slug"), record["product_id"])
    if live_url:
        result.update(product_url=live_url, uri_slug=detail["uri_slug"])
    result.update(availability_fields(detail.get("instock"), live=True, city=city))
    # Only the current API price can become a current card/filter price.
    price = price_number(detail.get("selling_price"))
    if price is not None:
        result.update(pricing_fields(detail))
        result.update(price=price, price_verified=True, price_source="live_api")
    if result["availability_status"] == "out_of_stock":
        result["verification_message"] = f"Currently unavailable in {city}."
        result.pop("catalogue_price", None)
        result.pop("catalogue_fallback", None)
    elif result["price_verified"] and result["stock_verified"]:
        result.pop("verification_message", None)
        result.pop("catalogue_price", None)
        result.pop("catalogue_fallback", None)
    else:
        result["verification_message"] = "Some current price or stock information could not be verified."
    return result


def enrich(records, *, top_k, city, price_min=None, price_max=None, fetch=None,
           include_out_of_stock=False, request_deadline=None, preview=False):
    if fetch is None:
        from tools.Product_details import fetch_live_details
        fetch = fetch_live_details
    # Overfetch a few candidates for live budget checks, never scan the catalogue.
    candidates = records[:20] if preview else records[:min(20, max(top_k, 10))]
    checked = {}
    budget = price_min is not None or price_max is not None
    def budget_match(record):
        # A catalogue price can suggest options during an outage, never confirm
        # a current budget match or override a successfully verified live price.
        price = record["price"] if record["price_verified"] else record.get("catalogue_price")
        return price is not None and (price_min is None or price >= price_min) and (price_max is None or price <= price_max)

    def eligible(record):
        if preview and (not record["price_verified"] or not record["stock_verified"]):
            return False
        return ((include_out_of_stock or record["availability_status"] != "out_of_stock")
                and not (record.get("web_display_verified") and not record.get("web_display"))
                and (not budget or budget_match(record)))

    deadline = time.monotonic() + deadline_seconds()
    if request_deadline is not None:
        deadline = min(deadline, request_deadline)
    batch_start = 0
    while True:
        pending = {}
        for position in range(batch_start, len(candidates)):
            remaining = deadline - time.monotonic()
            # Under load, wait for a first worker, then use immediately available
            # slots. Leave the unscheduled suffix for the next wave.
            acquired = remaining > 0 and (_slots.acquire(timeout=remaining) if preview and not pending
                                          else _slots.acquire(blocking=False))
            if not acquired:
                if preview:
                    candidates = candidates[:position]
                    break
                continue
            try:
                future = _pool.submit(fetch, int(candidates[position]["product_id"]), city)
                future.add_done_callback(lambda _: _slots.release())
                pending[future] = position
            except Exception:
                _slots.release()
        verified_count = 0
        # Lookups are already running concurrently. Consume them in catalogue
        # order so an early response can resume at the correct candidate.
        for future, position in pending.items():
            try:
                detail = future.result(timeout=max(0, deadline - time.monotonic()))
            except Exception:
                continue
            record = merge_live(candidates[position], detail, city)
            checked[position] = record
            if preview and eligible(record):
                verified_count += 1
                if verified_count == top_k:
                    candidates = candidates[:position + 1]
                    break
        for future in pending:
            if not future.done():
                future.cancel()
        # All batches share one deadline and the existing worker capacity.
        merged = [checked[i] if i in checked else merge_live(record, None, city)
                  for i, record in enumerate(candidates)]
        unknown_price = sum(not r["price_verified"] for r in merged)
        unknown_stock = sum(not r["stock_verified"] for r in merged)
        filtered = [r for r in merged if eligible(r)]
        if (preview or len(filtered) >= top_k or unknown_price or unknown_stock
                or len(candidates) >= min(20, len(records)) or time.monotonic() >= deadline):
            break
        # Sold-out or over-budget first results must not hide a suitable later
        # candidate. Continue within the already retrieved set, capped at 20.
        batch_start = len(candidates)
        candidates.extend(records[batch_start:min(20, batch_start + 10)])
    if budget and unknown_price and not filtered and not preview:
        # During an outage, also use the remaining already-retrieved Pinecone
        # candidates. No additional API calls or catalogue-wide scan are made.
        extra = [merge_live(r, None, city) for r in records[len(candidates):20]]
        filtered.extend(r for r in extra if budget_match(r))
        candidates.extend(records[len(candidates):20])
        unknown_price += len(extra)
        unknown_stock += len(extra)
    error = "Current prices could not be verified for some candidates; budget matches are incomplete." if budget and unknown_price and not filtered else None
    verification = {
        "enabled": True, "city": city, "candidate_count": len(candidates),
        "price_unverified_count": unknown_price, "stock_unverified_count": unknown_stock,
        "out_of_stock_count": sum(r["availability_status"] == "out_of_stock" for r in merged),
        "web_hidden_count": sum(r.get("web_display_verified") and not r.get("web_display")
                                for r in merged),
        "web_visibility_unverified_count": sum(not r.get("web_display_verified") for r in merged),
        "complete": unknown_price == 0 and unknown_stock == 0,
        "catalogue_fallback_count": sum(bool(r.get("catalogue_fallback")) for r in filtered[:top_k]),
        "scope": "retrieved_candidates_only", "cached": False,
    }
    nearest = None
    if price_max is not None:
        above_budget = [r for r in merged if r["price_verified"] and r["stock_verified"]
                        and not (r["web_display_verified"] and not r["web_display"])
                        and r["availability_status"] == "in_stock" and r["price"] > price_max]
        if above_budget:
            nearest = min(above_budget, key=lambda r: r["price"])
            verification["nearest_above_budget"] = {
                key: nearest[key] for key in ("product_id", "product_name", "selling_price", "stock_city")
            }
    return LiveResults(filtered[:top_k], verification, error, nearest_above_budget=nearest)


def live_card_fields(record):
    """Overlay existing card fields; never expose an old price as current."""
    if not record.get("live_checked"):
        return {}
    fields = {key: record[key] for key in (
        "instock", "availability_status", "stock_verified", "stock_source", "stock_city",
        "price_verified", "price_source", "source", "checked_at", "verification_message",
        "snapshot_instock",
        "uri_slug",
        "web_display", "web_display_verified", "web_display_source",
        "catalogue_fallback", "catalogue_price",
    ) if key in record}
    fields["product_mrp"] = f"₹{record['price']:,.2f}" if record.get("price_verified") else "Price unavailable"
    if record.get("price_verified") and record.get("mrp") is not None:
        # Existing Lotus product components bind the raw list-price field.
        fields["product_msrp"] = record["mrp"]
    if not record.get("price_verified") and record.get("catalogue_price") is not None:
        fields["price_source"] = "sql_snapshot"
    return fields


def collect_live_products(messages):
    """Only current-turn tool facts; never reuse an old assistant's price."""
    products = {}
    for message in messages:
        if getattr(message, "type", None) == "human":
            products = {}
        if getattr(message, "type", None) != "tool":
            continue
        if getattr(message, "name", "") not in {"search_products", "browse_catalog", "smart_discovery", "recommend_products", "get_filtered_product_details"}:
            continue
        try:
            payload = message.content
            payload = json.loads(payload) if isinstance(payload, str) else payload
        except (TypeError, ValueError):
            continue
        rows = payload if isinstance(payload, list) else payload.get("products", [payload]) if isinstance(payload, dict) else []
        if isinstance(payload, dict) and isinstance(payload.get("catalogue_products"), list):
            rows = list(rows) + payload["catalogue_products"] if isinstance(rows, list) else payload["catalogue_products"]
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict) and row.get("product_id") and "price_verified" in row:
                products[str(row["product_id"])] = dict(row)
    return products


def normalize_live_response(response, products, *, preserve_message=False):
    """Pin structured cards to backend facts before they are displayed or saved."""
    def normalize(card):
        if not isinstance(card, dict):
            return card
        pid = str(card.get("product_id", ""))
        if pid in products:
            return dict(products[pid])
        result = dict(card)
        for field in (*PRICE_FIELDS, "sale_price", "product_selling_price", "catalogue_price", "catalogue_fallback"):
            result.pop(field, None)
        result.update(product_mrp="Price unavailable", price_verified=False,
                      price_source="unverified", **availability_fields())
        return result
    result = dict(response)
    result.pop("verification_notice", None)  # Notices must come from backend facts.
    for key in ("products", "recommendations"):
        if isinstance(result.get(key), list):
            result[key] = [normalize(card) for card in result[key]
                           if isinstance(card, dict) and (not products or str(card.get("product_id")) in products)]
    if isinstance(result.get("product_details"), dict) and result["product_details"]:
        result["product_details"] = normalize(result["product_details"])
    fallback_products = [dict(p) for p in products.values() if p.get("catalogue_fallback")]
    if fallback_products:
        # Keep real catalogue cards and links even if the model returns only a
        # generic apology. Facts come from this turn's tools, never old history.
        shown = {str(p.get("product_id")) for key in ("products", "recommendations")
                 for p in (result.get(key) or []) if isinstance(p, dict)}
        detail = result.get("product_details")
        if isinstance(detail, dict) and detail.get("product_id"):
            shown.add(str(detail["product_id"]))
        missing = [p for p in fallback_products if str(p["product_id"]) not in shown]
        if missing:
            if not isinstance(result.get("products"), list):
                result["products"] = []
            result["products"].extend(missing)
        result["verification_notice"] = dict(VERIFICATION_NOTICE)
        if preserve_message:
            notice = " Live price or stock is unconfirmed; shown catalogue prices are last-known."
            if notice.strip() not in str(result.get("answer", "")):
                result["answer"] = str(result.get("answer", "")).rstrip() + notice
            result["end"] = "Use View product to verify current price and stock, or ask me to compare two options."
        elif not any(result.get(key) for key in ("stores", "policy_info", "comparison", "order", "ticket", "bulk_enquiry")):
            result["answer"] = "Here are product options from our catalogue. Some live price or stock checks could not be completed; catalogue prices are last-known and availability is unconfirmed where indicated."
            result["end"] = "Use View product to verify the current price and stock before buying."
    return result
