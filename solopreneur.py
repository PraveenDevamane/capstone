#!/usr/bin/env python3
"""Prepare Meera's daily baking plan from WhatsApp message exports."""

from __future__ import annotations

import json
import os
import re
import ssl
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import certifi


ROOT = Path(__file__).resolve().parent
MESSAGES_FILE = ROOT / "messages.txt"
PARSED_FILE = ROOT / "parsed.json"
REPORT_FILE = ROOT / "report.md"

# The messages in the sample were received on Wednesday, 16 December 2026.
TODAY = date(2026, 12, 16)
CAKE_LIMIT_HALF_KG_UNITS = 8
REPEAT_CUSTOMERS = {"anjali", "farhan", "kavya"}
PRICE_PER_KG = {"chocolate truffle cake": 800, "red velvet cake": 950}
SIMPLE_ITEM_PRICES = {"brownies": 60, "cookie jars": 350}
GROQ_MODEL = "llama-3.3-70b-versatile"

MESSAGE_LINE = re.compile(r"^\s*(\d{1,2}:\d{2})\s+([^:]+):\s*(.*?)\s*$")


def parse_messages(text: str) -> list[dict[str, str]]:
    messages = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        match = MESSAGE_LINE.match(line)
        if not match:
            raise ValueError(f"Invalid messages.txt line {line_number}: {line!r}")
        time, customer, message = match.groups()
        messages.append({"time": time, "customer": customer.strip(), "message": message.strip()})
    return messages


def resolve_date(value: str | None) -> str | None:
    if not value:
        return None
    normalized = value.strip().lower()
    aliases = {
        "today": 0,
        "tomorrow": 1,
        "tmrw": 1,
    }
    if normalized in aliases:
        return (TODAY + timedelta(days=aliases[normalized])).isoformat()
    weekdays = {
        "mon": 0, "monday": 0, "tue": 1, "tuesday": 1, "wed": 2, "wednesday": 2,
        "thu": 3, "thursday": 3, "fri": 4, "friday": 4, "sat": 5, "saturday": 5,
        "sun": 6, "sunday": 6,
    }
    if normalized in weekdays:
        offset = (weekdays[normalized] - TODAY.weekday()) % 7
        return (TODAY + timedelta(days=offset)).isoformat()
    try:
        return date.fromisoformat(normalized).isoformat()
    except ValueError:
        return None


def _quantity_item(name: str, quantity: str | int, unit: str, *,
                   cake_type: str | None = None, eggless: bool = False) -> dict[str, Any]:
    return {
        "name": name,
        "quantity": quantity,
        "unit": unit,
        "cake_type": cake_type,
        "eggless": eggless,
    }


def extract_offline(message: dict[str, str]) -> dict[str, Any]:
    """Parse common appended-message formats without a network or extra package."""
    body = message["message"]
    lower = body.lower()
    base: dict[str, Any] = {
        **message,
        "event_type": "unclear",
        "items": [],
        "quantity": None,
        "cake_type": None,
        "eggless": False,
        "date": None,
        "mode": None,
        "address": None,
        "amount_paid": 0,
    }

    paid = re.search(r"\bpaid\s+(?:rs\.?\s*)?(\d+)", lower)
    if paid:
        base.update(event_type="payment", amount_paid=int(paid.group(1)))
        return base
    if re.search(r"\bcancel(?:led|ed)?\b", lower):
        base["event_type"] = "cancellation"
        return base
    if "?" in body or lower.startswith(("do you ", "can you ", "what ", "when ")):
        base["event_type"] = "question"
        return base
    amendment = re.search(r"make the cupcakes\s+(\d+)", lower)
    if amendment:
        base.update(
            event_type="amendment",
            items=[_quantity_item("cupcakes", int(amendment.group(1)), "each")],
            quantity=int(amendment.group(1)),
        )
        return base

    items: list[dict[str, Any]] = []
    cake_pattern = re.compile(
        r"(?P<quantity>one and a half|half|\d+(?:\.\d+)?)\s*kg\s+"
        r"(?P<kind>chocolate\s+truffle|choco\s+truffle|red\s+velvet|chocolate(?:\s+cake)?)"
    )
    for match in cake_pattern.finditer(lower):
        quantity_text = match.group("quantity")
        quantity = {"half": "0.5", "one and a half": "1.5"}.get(quantity_text, quantity_text)
        kind = match.group("kind")
        if "red velvet" in kind:
            name, cake_type = "red velvet cake", "red velvet"
        elif "truffle" in kind:
            name, cake_type = "chocolate truffle cake", "chocolate truffle"
        else:
            name, cake_type = "chocolate cake", "chocolate"
        items.append(_quantity_item(name, quantity, "kg", cake_type=cake_type, eggless="eggless" in lower))

    for singular, plural, name in (
        ("brownie", "brownies", "brownies"),
        ("cupcake", "cupcakes", "cupcakes"),
        ("cookie jar", "cookie jars", "cookie jars"),
    ):
        for match in re.finditer(rf"\b(\d+)\s+{singular}s?\b", lower):
            items.append(_quantity_item(name, int(match.group(1)), "each"))

    if items:
        base["event_type"] = "new_order"
        base["items"] = items
        base["quantity"] = items[0]["quantity"] if len(items) == 1 else None
        cakes = [item for item in items if item["unit"] == "kg"]
        if cakes:
            base["cake_type"] = cakes[0]["cake_type"]
            base["eggless"] = cakes[0]["eggless"]
        date_match = re.search(
            r"\b(today|tomorrow|tmrw|fri(?:day)?|sat(?:urday)?|sun(?:day)?|"
            r"mon(?:day)?|tue(?:sday)?|wed(?:nesday)?)\b",
            lower,
        )
        if date_match:
            base["date"] = date_match.group(1)
        if re.search(r"\b(pickup|pick up)\b", lower):
            base["mode"] = "pickup"
        elif re.search(r"\b(deliver|delivery)\b", lower):
            base["mode"] = "delivery"
        address = re.search(r"\bto\s+(.+?)(?:\s+on\s+(?:fri|sat|tomorrow|tmrw)\b|[,.]|$)", body, re.I)
        if address:
            base["address"] = address.group(1).strip()
        return base
    return base


def _groq_ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=certifi.where())
    return context


def extract_with_groq(messages: list[dict[str, str]], api_key: str) -> list[dict[str, Any]]:
    prompt = (
        "Extract each WhatsApp message into JSON, preserving message order. Return one JSON "
        "object with an 'events' array containing one event object per message. Each event "
        "has fields time, customer, message, event_type (new_order, "
        "amendment, cancellation, payment, question, unclear), items (array of objects with "
        "name, quantity, unit, cake_type, eggless), quantity, cake_type, eggless, date, mode, "
        "address, amount_paid. Keep unknown values null, use kg quantities as decimal strings, "
        "and do not infer missing details. Dates may be relative words exactly as written.\n\n"
        + json.dumps(messages, ensure_ascii=False)
    )
    request = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=json.dumps({
            "model": GROQ_MODEL,
            "messages": [
                {"role": "system", "content": "Extract message events exactly as instructed. Return valid JSON only."},
                {"role": "user", "content": prompt},
            ],
            "response_format": {"type": "json_object"},
        }).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(
            request,
            timeout=30,
            context=_groq_ssl_context(),
        ) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            error_response = json.loads(exc.read().decode("utf-8"))
            detail = error_response.get("error", {}).get("message", "")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            detail = ""
        if exc.code == 404:
            message = f"Groq model {GROQ_MODEL!r} was not found or is unavailable for this API key."
        else:
            message = f"Groq returned HTTP {exc.code}."
        if detail:
            message = f"{message} {detail}"
        raise RuntimeError(message) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ssl.SSLCertVerificationError):
            raise RuntimeError(
                "Groq TLS certificate verification failed. Update the certifi package "
                "or configure SSL_CERT_FILE with your trusted CA bundle."
            ) from exc
        raise RuntimeError(f"Groq extraction failed: {exc}") from exc
    except TimeoutError as exc:
        raise RuntimeError(f"Groq extraction failed: {exc}") from exc
    try:
        text = result["choices"][0]["message"]["content"]
        response_data = json.loads(text)
        events = response_data["events"]
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Groq returned an invalid extraction response") from exc
    if not isinstance(events, list) or len(events) != len(messages):
        raise ValueError("Groq must return exactly one event per message")
    return events


def load_dotenv() -> None:
    """Load simple KEY=VALUE entries without overwriting existing environment values."""
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line_number, line in enumerate(env_file.read_text(encoding="utf-8").splitlines(), start=1):
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        key, separator, value = entry.partition("=")
        key = key.strip()
        if not separator or not key:
            raise ValueError(f"Invalid .env entry on line {line_number}")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


def load_events(
    messages: list[dict[str, str]], *, use_groq: bool = True
) -> list[dict[str, Any]]:
    load_dotenv()
    api_key = os.environ.get("groq_API_KEY", "").strip() if use_groq else ""
    if api_key:
        events = extract_with_groq(messages, api_key)
    else:
        cached = json.loads(PARSED_FILE.read_text(encoding="utf-8"))
        cached_by_message = {
            (event["customer"].casefold(), re.sub(r"\s+", " ", event["message"]).strip().casefold()): event
            for event in cached
        }
        events = []
        for message in messages:
            key = (
                message["customer"].casefold(),
                re.sub(r"\s+", " ", message["message"]).strip().casefold(),
            )
            events.append(cached_by_message.get(key) or extract_offline(message))
    PARSED_FILE.write_text(json.dumps(events, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    resolved_events = []
    for event in events:
        resolved = dict(event)
        resolved["date"] = resolve_date(event.get("date"))
        resolved_events.append(resolved)
    return resolved_events


def _to_internal_items(event_items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for item in event_items:
        name = str(item["name"]).strip().lower()
        quantity = item["quantity"]
        if item["unit"] == "kg":
            half_kg_units = Decimal(str(quantity)) * 2
            if half_kg_units != half_kg_units.to_integral_value():
                raise ValueError(f"Cakes must be ordered in 0.5 kg steps: {quantity} kg")
            result[name] = {
                "quantity": int(half_kg_units),
                "unit": "half_kg",
                "eggless": bool(item.get("eggless", False)),
            }
        elif item["unit"] == "each":
            result[name] = {"quantity": int(quantity), "unit": "each", "eggless": False}
        else:
            raise ValueError(f"Unsupported unit for {name}: {item['unit']!r}")
    return result


def price_order(customer: str, items: dict[str, dict[str, Any]], mode: str | None) -> dict[str, int]:
    """Return integer-rupee item, discount, delivery, and total amounts."""
    item_total = 0
    for name, item in items.items():
        quantity = item["quantity"]
        if item["unit"] == "half_kg":
            if name not in PRICE_PER_KG:
                raise ValueError(f"Unsupported cake on price list: {name}")
            per_kg = PRICE_PER_KG[name] + (100 if item["eggless"] else 0)
            item_total += per_kg * quantity // 2
        elif name == "cupcakes":
            boxes, singles = divmod(quantity, 6)
            item_total += boxes * 270 + singles * 50
        elif name in SIMPLE_ITEM_PRICES:
            item_total += SIMPLE_ITEM_PRICES[name] * quantity
        else:
            raise ValueError(f"Unsupported item on price list: {name}")

    discount = item_total // 10 if customer.casefold() in REPEAT_CUSTOMERS else 0
    delivery = 80 if mode == "delivery" and item_total - discount < 1500 else 0
    return {
        "items": item_total,
        "discount": discount,
        "delivery": delivery,
        "total": item_total - discount + delivery,
    }


def apply_events(events: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    orders: dict[str, dict[str, Any]] = {}
    replies: list[dict[str, Any]] = []
    seen_messages: set[tuple[str, str]] = set()
    payments: defaultdict[str, int] = defaultdict(int)

    for index, event in enumerate(events):
        customer = str(event.get("customer") or "Unknown").strip()
        body = str(event.get("message") or "")
        identity = (customer.casefold(), re.sub(r"\s+", " ", body).strip().casefold())
        if identity in seen_messages:
            replies.append({
                "kind": "duplicate",
                "customer": customer,
                "message": body,
                "text": "I already have this order noted once, thank you!",
            })
            continue
        seen_messages.add(identity)
        kind = event.get("event_type", "unclear")
        if kind == "new_order":
            items = _to_internal_items(event.get("items") or [])
            order = {
                "customer": customer,
                "items": items,
                "date": event.get("date"),
                "mode": event.get("mode"),
                "address": event.get("address"),
                "status": "Confirmed",
                "created_index": index,
                "source_messages": [body],
            }
            known_items = set(PRICE_PER_KG) | set(SIMPLE_ITEM_PRICES) | {"cupcakes"}
            if not order["items"] or not order["date"] or not order["mode"]:
                order["status"] = "Needs clarification"
            elif order["date"] == TODAY.isoformat():
                order["status"] = "Rejected - same day"
            elif any(name not in known_items for name in order["items"]):
                order["status"] = "Needs clarification"
            orders[customer.casefold()] = order
        elif kind == "amendment":
            order = orders.get(customer.casefold())
            if order and order["status"] not in {"Cancelled", "Rejected - same day"}:
                order["items"].update(_to_internal_items(event.get("items") or []))
                if event.get("date"):
                    order["date"] = event["date"]
                if event.get("mode"):
                    order["mode"] = event["mode"]
                if event.get("address"):
                    order["address"] = event["address"]
                order["source_messages"].append(body)
            else:
                replies.append({
                    "kind": "clarification",
                    "customer": customer,
                    "message": body,
                    "text": "I couldn't match that change to an active order. Could you share the order details?",
                })
        elif kind == "cancellation":
            order = orders.get(customer.casefold())
            if order:
                order["status"] = "Cancelled"
                order["source_messages"].append(body)
            else:
                replies.append({
                    "kind": "clarification",
                    "customer": customer,
                    "message": body,
                    "text": "I couldn't find an active order to cancel. Could you share its date and items?",
                })
        elif kind == "payment":
            payments[customer.casefold()] += int(event.get("amount_paid") or 0)
            order = orders.get(customer.casefold())
            if order:
                order["source_messages"].append(body)
            replies.append({
                "kind": "payment",
                "customer": customer,
                "message": body,
                "text": f"Thanks, I've noted your Rs {int(event.get('amount_paid') or 0)} advance.",
            })
        elif kind == "question":
            reply = (
                "Gluten-free items aren't on my current menu, so I can't promise a gluten-free bake."
                if "gluten" in body.casefold()
                else "Thanks for asking! Please tell me a little more about what you'd like to know."
            )
            replies.append({"kind": "question", "customer": customer, "message": body, "text": reply})
        else:
            orders[customer.casefold()] = {
                "customer": customer,
                "items": {},
                "date": event.get("date"),
                "mode": event.get("mode"),
                "address": event.get("address"),
                "status": "Needs clarification",
                "created_index": index,
                "source_messages": [body],
            }

    for order in orders.values():
        order["paid"] = payments[order["customer"].casefold()]

    # Reserve cake capacity in message order; cancellation and same-day rules take priority.
    daily_cake_units: defaultdict[str, int] = defaultdict(int)
    for order in sorted(orders.values(), key=lambda value: value["created_index"]):
        if order["status"] != "Confirmed":
            continue
        cake_units = sum(
            item["quantity"] for item in order["items"].values() if item["unit"] == "half_kg"
        )
        if daily_cake_units[order["date"]] + cake_units > CAKE_LIMIT_HALF_KG_UNITS:
            order["status"] = "Rejected - capacity"
        else:
            daily_cake_units[order["date"]] += cake_units
    return orders, replies


def _quantity_text(name: str, item: dict[str, Any]) -> str:
    quantity = item["quantity"]
    if item["unit"] == "half_kg":
        kg = Decimal(quantity) / 2
        qualifier = " eggless" if item["eggless"] else ""
        return f"{kg.normalize()} kg{qualifier} {name}"
    return f"{quantity} {name}"


def order_items_text(items: dict[str, dict[str, Any]]) -> str:
    return ", ".join(_quantity_text(name, item) for name, item in items.items()) or "—"


def build_report(orders: dict[str, dict[str, Any]], replies: list[dict[str, Any]]) -> tuple[str, dict[str, int]]:
    active = [
        order for order in orders.values()
        if order["status"] == "Confirmed"
    ]
    active.sort(key=lambda order: order["created_index"])
    bills: dict[str, dict[str, int]] = {}
    for order in active:
        bills[order["customer"]] = price_order(order["customer"], order["items"], order["mode"])
    paid_by_name = {
        order["customer"]: min(order["paid"], bills[order["customer"]]["total"])
        for order in active
    }
    due_by_name = {
        name: max(0, bill["total"] - paid_by_name[name])
        for name, bill in bills.items()
    }

    sections = ["## 1. ORDER TABLE", "", "| Customer | Items | Date | Pickup/delivery | Status |",
                "|---|---|---|---|---|"]
    for order in sorted(orders.values(), key=lambda value: value["created_index"]):
        sections.append(
            f"| {order['customer']} | {order_items_text(order['items'])} | "
            f"{order['date'] or '—'} | {order['mode'] or '—'} | {order['status']} |"
        )

    sections.extend(["", "## 2. BILLS & DUES", ""])
    for order in active:
        customer = order["customer"]
        bill = bills[customer]
        paid = paid_by_name[customer]
        due = due_by_name[customer]
        sections.append(
            f"- **{customer}:** items Rs {bill['items']} ({order_items_text(order['items'])}); "
            f"discount Rs {bill['discount']}; delivery Rs {bill['delivery']}; "
            f"total Rs {bill['total']}; paid Rs {paid}; due Rs {due}."
        )
    totals = {
        "revenue": sum(bill["total"] for bill in bills.values()),
        "paid": sum(paid_by_name.values()),
        "due": sum(due_by_name.values()),
    }
    sections.extend([
        f"- **Total revenue:** Rs {totals['revenue']}",
        f"- **Total paid:** Rs {totals['paid']}",
        f"- **Total due:** Rs {totals['due']}",
    ])

    bake_by_day: defaultdict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    cake_units_by_day: defaultdict[str, int] = defaultdict(int)
    for order in active:
        for name, item in order["items"].items():
            bake_by_day[order["date"]][name] += item["quantity"]
            if item["unit"] == "half_kg":
                cake_units_by_day[order["date"]] += item["quantity"]
    sections.extend(["", "## 3. BAKING PLAN", ""])
    for day in sorted(bake_by_day):
        items = []
        for name, quantity in bake_by_day[day].items():
            if name in PRICE_PER_KG:
                amount = f"{Decimal(quantity) / 2} kg {name}"
            else:
                amount = f"{quantity} {name}"
            items.append(amount)
        cake_kg = Decimal(cake_units_by_day[day]) / 2
        flag = "OK" if cake_units_by_day[day] <= CAKE_LIMIT_HALF_KG_UNITS else "EXCEEDED"
        sections.append(
            f"- **{day}:** {', '.join(items)}. Cake total: {cake_kg} kg / 4 kg — **{flag}**."
        )
    if not bake_by_day:
        sections.append("- No confirmed orders to bake.")

    # Map each message back to its order so confirmations include final totals and dues.
    sections.extend(["", "## 4. REPLIES", ""])
    reply_rows = list(replies)
    processed_order_messages: set[tuple[str, str]] = set()
    for order in sorted(orders.values(), key=lambda value: value["created_index"]):
        customer = order["customer"]
        if order["status"] == "Cancelled":
            reply_rows.append({
                "kind": "cancellation",
                "customer": customer,
                "message": order["source_messages"][-1],
                "text": "No problem, your order is cancelled and there is no bill.",
            })
            continue
        if order["status"] == "Needs clarification":
            reply_rows.append({
                "kind": "clarification",
                "customer": customer,
                "message": order["source_messages"][0],
                "text": "Could you confirm the items, date, and pickup or delivery so I can check the order?",
            })
            continue
        if order["status"].startswith("Rejected"):
            message = order["source_messages"][0]
            if order["status"] == "Rejected - same day":
                text = "I'm sorry, I can't accept this order because I need at least 24 hours' notice."
                alternative = find_capacity_alternative(order, active)
                if alternative:
                    text += (
                        f" {alternative} has room for this cake quantity; "
                        "would you like to reschedule? Please confirm the cake type and delivery address."
                    )
            else:
                text = "I'm sorry, I can't accept this order because that day has reached the 4 kg cake limit."
                alternative = find_capacity_alternative(order, active)
                if alternative:
                    text += f" {alternative} has enough cake capacity; would you like to reschedule?"
            reply_rows.append({
                "kind": "rejection", "customer": customer, "message": message, "text": text,
            })
            continue

        bill = bills[customer]
        paid = paid_by_name[customer]
        due = due_by_name[customer]
        confirmation = (
            f"Thanks, your order is confirmed: {order_items_text(order['items'])} for "
            f"{order['date']} ({order['mode']}). Total Rs {bill['total']}; "
            f"paid Rs {paid}; due Rs {due}."
        )
        for source_message in order["source_messages"]:
            key = (customer.casefold(), source_message.casefold())
            processed_order_messages.add(key)
            kind = next(
                (r["kind"] for r in reply_rows
                 if r.get("customer", "").casefold() == customer.casefold()
                 and r.get("message", "").casefold() == source_message.casefold()),
                "confirmation",
            )
            if kind in {"payment", "duplicate"}:
                continue
            reply_rows.append({
                "kind": "confirmation",
                "customer": customer,
                "message": source_message,
                "text": confirmation,
            })
    for reply in reply_rows:
        sections.append(f"- **{reply['customer']}** ({reply['kind']}): {reply['text']}")

    return "\n".join(sections).rstrip() + "\n", totals


def find_capacity_alternative(order: dict[str, Any], active: list[dict[str, Any]]) -> str | None:
    cake_units = sum(
        item["quantity"] for item in order["items"].values() if item["unit"] == "half_kg"
    )
    if cake_units == 0:
        return None
    booked: defaultdict[str, int] = defaultdict(int)
    for other in active:
        for item in other["items"].values():
            if item["unit"] == "half_kg":
                booked[other["date"]] += item["quantity"]
    for offset in range(1, 8):
        day = (TODAY + timedelta(days=offset)).isoformat()
        if booked[day] + cake_units <= CAKE_LIMIT_HALF_KG_UNITS:
            return f"{date.fromisoformat(day).strftime('%a %d %b')}"
    return None


def _assert_pricing() -> None:
    rohit = {
        "red velvet cake": {"quantity": 1, "unit": "half_kg", "eggless": True},
        "cupcakes": {"quantity": 12, "unit": "each", "eggless": False},
    }
    kavya = {
        "chocolate truffle cake": {"quantity": 4, "unit": "half_kg", "eggless": False},
        "brownies": {"quantity": 12, "unit": "each", "eggless": False},
    }
    imran = {
        "red velvet cake": {"quantity": 3, "unit": "half_kg", "eggless": False},
    }
    divya = {
        "cookie jars": {"quantity": 3, "unit": "each", "eggless": False},
        "cupcakes": {"quantity": 10, "unit": "each", "eggless": False},
    }
    assert price_order("Rohit", rohit, "delivery")["total"] == 1145
    kavya_bill = price_order("Kavya", kavya, "delivery")
    assert kavya_bill["total"] == 2088
    assert max(0, kavya_bill["total"] - 1000) == 1088
    assert price_order("Imran", imran, "pickup")["total"] == 1425
    assert price_order("Divya", divya, "delivery")["total"] == 1520


def main() -> None:
    _assert_pricing()
    messages = parse_messages(MESSAGES_FILE.read_text(encoding="utf-8"))
    events = load_events(messages)
    orders, replies = apply_events(events)
    report, totals = build_report(orders, replies)
    REPORT_FILE.write_text(report, encoding="utf-8")
    print(report, end="")
    print(
        f"\nSummary: revenue Rs {totals['revenue']}; paid Rs {totals['paid']}; "
        f"due Rs {totals['due']}."
    )
    print(
        "\nAssumptions: today is configured as 2026-12-16; tomorrow and weekday names "
        "are resolved relative to that date. Date-only bookings for a later calendar day "
        "are treated as meeting the 24-hour notice rule. A confirmed booking requires items, date, "
        "and pickup/delivery mode. The first active order that would exceed 4 kg on a "
        "day is rejected; unpriced menu items need clarification. Repeat-customer discounts "
        "are rounded down to whole rupees."
    )


if __name__ == "__main__":
    main()
