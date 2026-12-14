"""FR-01..05: connect, 90-day backfill, 15-minute incremental sync, conversation assembly, retries."""
import hashlib
import logging
from datetime import timedelta

from . import db, notify
from .config import settings
from .gorgias import GorgiasError, source_for
from .redact import redact
from .security import decrypt, email_hash, encrypt
from .timeutil import iso, parse, utcnow

log = logging.getLogger(__name__)
BOT_VIAS = {"rule", "api", "gorgias_ai", "automation", "ai-agent", "self_service"}


def source_for_tenant(tenant):
    return source_for(tenant["gorgias_subdomain"], tenant["gorgias_email"], decrypt(tenant["gorgias_api_key_enc"]))


def role_of(message: dict) -> str:
    if not message.get("from_agent"):
        return "CUSTOMER"
    if (message.get("via") or "") in BOT_VIAS or (message.get("sender") or {}).get("is_bot"):
        return "BOT"
    return "AGENT"


def assemble(ticket: dict, messages: list[dict], names: list[str]) -> tuple[str, str | None]:
    """FR-04: one conversation per ticket, messages in time order, turns labelled, PII redacted."""
    lines, last_customer = [], None
    for m in sorted(messages, key=lambda m: (m["created_datetime"], m["id"])):
        role = role_of(m)
        body = redact((m.get("body_text") or m.get("stripped_text") or "").strip(), names)
        if not body:
            continue
        lines.append(f"[{m['created_datetime'][:16].replace('T', ' ')}] {role}: {body}")
        if role == "CUSTOMER":
            last_customer = m["created_datetime"]
    return "\n".join(lines), last_customer


def order_stats(customer: dict) -> tuple[int | None, float | None, float | None]:
    """Order count, 12-month order value, latest order value from Shopify data inside the Gorgias customer.
    Returns (None, None, None) when the brand has no Shopify integration: shown as 'amount unknown'."""
    shop = None
    for data in (customer.get("integrations") or {}).values():
        if isinstance(data, dict) and data.get("__integration_type__") == "shopify":
            shop = data
            break
    if not shop:
        return None, None, None
    orders = shop.get("orders") or []
    cutoff = utcnow() - timedelta(days=365)
    value_12m = sum(float(o.get("total_price") or 0) for o in orders if parse(o["created_at"]) >= cutoff)
    count = (shop.get("customer") or {}).get("orders_count", len(orders))
    latest = max(orders, key=lambda o: o["created_at"]) if orders else None
    return count, round(value_12m, 2), (float(latest["total_price"]) if latest else None)


def upsert_customer(conn, tenant_id: int, customer: dict) -> int:
    count, value_12m, last_value = order_stats(customer)
    conn.execute(
        """INSERT INTO customers (tenant_id, gorgias_customer_id, email_hash, display_name_enc, order_count,
               order_value_12m, last_order_value, refreshed_at)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT (tenant_id, gorgias_customer_id) DO UPDATE SET email_hash=excluded.email_hash,
               display_name_enc=excluded.display_name_enc, order_count=excluded.order_count,
               order_value_12m=excluded.order_value_12m, last_order_value=excluded.last_order_value,
               refreshed_at=excluded.refreshed_at""",
        (tenant_id, str(customer["id"]), email_hash(customer.get("email") or ""),
         encrypt(customer.get("name") or customer.get("email") or "Customer"), count, value_12m, last_value, iso(utcnow())),
    )
    return conn.execute("SELECT id FROM customers WHERE tenant_id=? AND gorgias_customer_id=?",
                        (tenant_id, str(customer["id"]))).fetchone()["id"]


def store_ticket(conn, tenant_id: int, src, ticket: dict, customer_cache: dict) -> bool:
    """Returns True when the conversation content changed (so it needs (re-)analysis, FR-10)."""
    cust_ref = ticket.get("customer") or {}
    customer_id = None
    names = [cust_ref.get("name") or ""]
    if cust_ref.get("id"):
        if cust_ref["id"] not in customer_cache:
            try:
                customer_cache[cust_ref["id"]] = src.get_customer(cust_ref["id"])
            except GorgiasError:
                customer_cache[cust_ref["id"]] = dict(cust_ref)
        full = customer_cache[cust_ref["id"]]
        names.append(full.get("name") or "")
        customer_id = upsert_customer(conn, tenant_id, full)
    messages = src.list_messages(ticket["id"])
    text, last_customer = assemble(ticket, messages, [n for n in names if n])
    digest = hashlib.sha256(text.encode()).hexdigest()
    existing = conn.execute("SELECT id, content_hash FROM conversations WHERE tenant_id=? AND gorgias_ticket_id=?",
                            (tenant_id, str(ticket["id"]))).fetchone()
    conn.execute(
        """INSERT INTO conversations (tenant_id, gorgias_ticket_id, customer_id, channel, status, subject, created_at,
               updated_at, last_customer_message_at, redacted_text, message_count, content_hash)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT (tenant_id, gorgias_ticket_id) DO UPDATE SET customer_id=excluded.customer_id,
               channel=excluded.channel, status=excluded.status, subject=excluded.subject,
               updated_at=excluded.updated_at, last_customer_message_at=excluded.last_customer_message_at,
               redacted_text=excluded.redacted_text, message_count=excluded.message_count,
               content_hash=excluded.content_hash""",
        (tenant_id, str(ticket["id"]), customer_id, ticket.get("channel"), ticket.get("status"),
         redact(ticket.get("subject") or "", [n for n in names if n]), ticket["created_datetime"],
         ticket["updated_datetime"], last_customer, text, len(messages), digest),
    )
    return existing is None or existing["content_hash"] != digest


def sync_tenant(conn, tenant_id: int, backfill: bool = False) -> dict:
    tenant = db.tenant(conn, tenant_id)
    src = source_for_tenant(tenant)
    if backfill or not tenant["sync_cursor"]:
        stop_before = iso(utcnow() - timedelta(days=settings.backfill_days))
        mode = "backfill"
    else:
        stop_before = tenant["sync_cursor"]
        mode = "incremental"
    newest, seen, changed, cache = tenant["sync_cursor"], 0, 0, {}
    for ticket in src.iter_tickets_updated_desc():
        if ticket["updated_datetime"] < stop_before:  # "<": same-second updates are re-read, hash skips dupes
            break
        seen += 1
        if store_ticket(conn, tenant_id, src, ticket, cache):
            changed += 1
        if newest is None or ticket["updated_datetime"] > newest:
            newest = ticket["updated_datetime"]
        if seen % 100 == 0:
            conn.commit()
    updates = {"sync_cursor": newest or iso(utcnow()), "sync_failures": 0}
    if mode == "backfill":
        updates["backfill_status"] = "done"
        if not tenant["live_since"]:
            updates["live_since"] = iso(utcnow())  # alerts only for messages after go-live (no backfill floods)
    conn.execute("UPDATE tenants SET " + ", ".join(f"{k}=?" for k in updates) + " WHERE id=?",
                 (*updates.values(), tenant_id))
    conn.commit()
    return {"mode": mode, "tickets_seen": seen, "conversations_changed": changed, "api_calls": src.calls}


def sync_with_retry(conn, tenant_id: int, attempts: int = 3, backfill: bool = False) -> dict | None:
    """FR-05: retry, and tell the internal team after 3 consecutive failed runs."""
    last_error = None
    for _ in range(attempts):
        try:
            return sync_tenant(conn, tenant_id, backfill=backfill)
        except Exception as exc:  # noqa: BLE001 - any failure counts toward the alert
            last_error = exc
            log.warning("sync failed for tenant %s: %s", tenant_id, exc)
    conn.execute("UPDATE tenants SET sync_failures = sync_failures + 1 WHERE id=?", (tenant_id,))
    conn.commit()
    failures = db.tenant(conn, tenant_id)["sync_failures"]
    if failures >= 3:
        notify.internal(f"Sync failing for tenant {tenant_id} ({failures} runs in a row): {last_error}")
    return None
