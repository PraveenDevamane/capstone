#!/usr/bin/env python3
"""Local Flask dashboard for Meera's daily baking plan."""

from __future__ import annotations

import hashlib
import os
import re
from collections import defaultdict
from decimal import Decimal
from functools import lru_cache

from flask import Flask, render_template_string, request

import solopreneur


app = Flask(__name__)


@lru_cache(maxsize=2)
def analyze_messages(messages_text: str, api_key_hash: str, model: str):
    del api_key_hash, model
    messages = solopreneur.parse_messages(messages_text)
    warning = None
    try:
        events = solopreneur.load_events(messages)
    except RuntimeError as exc:
        events = solopreneur.load_events(messages, use_groq=False)
        warning = f"Groq is unavailable: {exc} Showing cached/offline results. Use Reload messages to retry."
    orders, replies = solopreneur.apply_events(events)
    return orders, replies, warning


def build_dashboard_data(
    orders: dict[str, dict], replies: list[dict], selected_date: str,
) -> dict:
    visible_orders = [
        order for order in orders.values()
        if selected_date == "all" or order.get("date") == selected_date
    ]
    visible_orders.sort(key=lambda order: order["created_index"])
    confirmed_orders = [order for order in visible_orders if order["status"] == "Confirmed"]

    bills = {
        order["customer"]: solopreneur.price_order(
            order["customer"], order["items"], order["mode"]
        )
        for order in confirmed_orders
    }
    paid_by_name = {
        order["customer"]: min(order["paid"], bills[order["customer"]]["total"])
        for order in confirmed_orders
    }
    due_by_name = {
        customer: max(0, bill["total"] - paid_by_name[customer])
        for customer, bill in bills.items()
    }

    order_rows = [
        {
            "customer": order["customer"],
            "items": solopreneur.order_items_text(order["items"]),
            "date": order.get("date") or "—",
            "mode": order.get("mode") or "—",
            "address": order.get("address") or "—",
            "status": order["status"],
        }
        for order in visible_orders
    ]
    bill_rows = []
    for order in confirmed_orders:
        customer = order["customer"]
        bill = bills[customer]
        bill_rows.append({
            "customer": customer,
            "items": solopreneur.order_items_text(order["items"]),
            "items_total": bill["items"],
            "discount": bill["discount"],
            "delivery": bill["delivery"],
            "total": bill["total"],
            "paid": paid_by_name[customer],
            "due": due_by_name[customer],
        })

    bake_items: defaultdict[str, defaultdict[str, int]] = defaultdict(
        lambda: defaultdict(int)
    )
    cake_units_by_day: defaultdict[str, int] = defaultdict(int)
    for order in confirmed_orders:
        day = order["date"]
        for name, item in order["items"].items():
            bake_items[day][name] += item["quantity"]
            if item["unit"] == "half_kg":
                cake_units_by_day[day] += item["quantity"]

    bake_rows = []
    for day in sorted(bake_items):
        items = []
        for name, quantity in bake_items[day].items():
            if name in solopreneur.PRICE_PER_KG:
                items.append(f"{Decimal(quantity) / 2} kg {name}")
            else:
                items.append(f"{quantity} {name}")
        cake_units = cake_units_by_day[day]
        bake_rows.append({
            "date": day,
            "items": ", ".join(items),
            "cake_total": f"{Decimal(cake_units) / 2} kg",
            "capacity": (
                "OK" if cake_units <= solopreneur.CAKE_LIMIT_HALF_KG_UNITS
                else "EXCEEDED"
            ),
        })

    report, _ = solopreneur.build_report(orders, replies)
    reply_section = report.split("## 4. REPLIES", maxsplit=1)[-1]
    reply_rows = []
    for line in reply_section.splitlines():
        match = re.match(r"- \*\*(.*?)\*\* \((.*?)\): (.*)", line)
        if match:
            reply_rows.append({
                "customer": match.group(1),
                "kind": match.group(2),
                "text": match.group(3),
            })

    return {
        "order_rows": order_rows,
        "bill_rows": bill_rows,
        "bake_rows": bake_rows,
        "reply_rows": reply_rows,
        "order_count": len(visible_orders),
        "confirmed_count": len(confirmed_orders),
        "revenue": sum(bill["total"] for bill in bills.values()),
        "paid": sum(paid_by_name.values()),
        "due": sum(due_by_name.values()),
    }


PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Solopreneur OS</title>
  <style>
    :root { color-scheme: light; font-family: system-ui, sans-serif; color: #24202b; }
    body { margin: 0; background: #f7f5f8; }
    main { max-width: 1200px; margin: 0 auto; padding: 2rem 1.25rem 4rem; }
    header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 1rem; }
    h1 { margin: 0; font-size: clamp(1.7rem, 4vw, 2.4rem); }
    h2 { margin-top: 2.25rem; }
    .muted { color: #686273; }
    .controls { display: flex; flex-wrap: wrap; gap: .6rem; align-items: center; }
    select, button { font: inherit; padding: .55rem .75rem; border: 1px solid #d5cfdd; border-radius: .5rem; background: white; }
    button { cursor: pointer; background: #653d78; border-color: #653d78; color: white; }
    .metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: .8rem; margin: 1.5rem 0; }
    .card, .panel { background: white; border: 1px solid #e8e3ec; border-radius: .8rem; padding: 1rem; }
    .metric-label { color: #686273; font-size: .9rem; }
    .metric-value { font-size: 1.5rem; font-weight: 700; margin-top: .2rem; }
    .panel { overflow-x: auto; margin: .8rem 0 1.3rem; padding: 0; }
    table { border-collapse: collapse; width: 100%; min-width: 680px; }
    th, td { padding: .75rem .85rem; text-align: left; border-bottom: 1px solid #eeeaf1; vertical-align: top; }
    th { background: #f2eef5; font-size: .88rem; }
    tr:last-child td { border-bottom: 0; }
    .status { font-weight: 600; }
    .error { border-radius: .6rem; padding: 1rem; color: #762727; background: #fbe9e9; }
    .warning { border-radius: .6rem; padding: 1rem; color: #62440d; background: #fff3cd; }
    .reply { padding: .8rem 0; border-bottom: 1px solid #eeeaf1; }
    .reply:last-child { border-bottom: 0; }
    .reply-label { font-weight: 700; }
    @media (max-width: 600px) { main { padding: 1rem .7rem 3rem; } }
  </style>
</head>
<body>
<main>
  <header>
    <div>
      <h1>🧁 Solopreneur OS</h1>
      <p class="muted">Orders, bills, baking capacity, and customer replies</p>
    </div>
    <form class="controls" method="get" action="/">
      <label for="date">Show orders for</label>
      <select id="date" name="date" onchange="this.form.submit()">
        <option value="all" {% if selected_date == "all" %}selected{% endif %}>All dates</option>
        {% for day in dates %}
        <option value="{{ day }}" {% if selected_date == day %}selected{% endif %}>{{ day }}</option>
        {% endfor %}
      </select>
      <button type="submit" name="refresh" value="1">Reload messages</button>
    </form>
  </header>
  <p class="muted">Extraction: {{ extraction_mode }}</p>
  {% if warning %}<div class="warning">{{ warning }}</div>{% endif %}
  {% if error %}
    <div class="error">{{ error }}</div>
  {% else %}
    <section class="metrics">
      <div class="card"><div class="metric-label">Orders</div><div class="metric-value">{{ data.order_count }}</div></div>
      <div class="card"><div class="metric-label">Confirmed</div><div class="metric-value">{{ data.confirmed_count }}</div></div>
      <div class="card"><div class="metric-label">Revenue</div><div class="metric-value">Rs {{ "{:,}".format(data.revenue) }}</div></div>
      <div class="card"><div class="metric-label">Paid / Due</div><div class="metric-value">Rs {{ "{:,}".format(data.paid) }} / {{ "{:,}".format(data.due) }}</div></div>
    </section>

    <h2>1. Orders</h2>
    {% if data.order_rows %}
    <div class="panel"><table><thead><tr><th>Customer</th><th>Items</th><th>Date</th><th>Mode</th><th>Address</th><th>Status</th></tr></thead>
    <tbody>{% for row in data.order_rows %}<tr>
      <td>{{ row["customer"] }}</td><td>{{ row["items"] }}</td><td>{{ row["date"] }}</td><td>{{ row["mode"] }}</td><td>{{ row["address"] }}</td><td class="status">{{ row["status"] }}</td>
    </tr>{% endfor %}</tbody></table></div>
    {% else %}<p class="muted">No orders for this date.</p>{% endif %}

    <h2>2. Bills &amp; dues</h2>
    {% if data.bill_rows %}
    <div class="panel"><table><thead><tr><th>Customer</th><th>Items</th><th>Items (Rs)</th><th>Discount (Rs)</th><th>Delivery (Rs)</th><th>Total (Rs)</th><th>Paid (Rs)</th><th>Due (Rs)</th></tr></thead>
    <tbody>{% for row in data.bill_rows %}<tr>
      <td>{{ row["customer"] }}</td><td>{{ row["items"] }}</td><td>{{ row["items_total"] }}</td><td>{{ row["discount"] }}</td><td>{{ row["delivery"] }}</td><td>{{ row["total"] }}</td><td>{{ row["paid"] }}</td><td>{{ row["due"] }}</td>
    </tr>{% endfor %}</tbody></table></div>
    {% else %}<p class="muted">No billable confirmed orders for this date.</p>{% endif %}
    <p><strong>Totals:</strong> revenue Rs {{ "{:,}".format(data.revenue) }} · paid Rs {{ "{:,}".format(data.paid) }} · due Rs {{ "{:,}".format(data.due) }}. Cancelled, rejected, and clarification-needed orders are excluded.</p>

    <h2>3. Baking plan</h2>
    {% if data.bake_rows %}
    <div class="panel"><table><thead><tr><th>Date</th><th>Items to bake</th><th>Cake total</th><th>Limit</th><th>Capacity</th></tr></thead>
    <tbody>{% for row in data.bake_rows %}<tr>
      <td>{{ row["date"] }}</td><td>{{ row["items"] }}</td><td>{{ row["cake_total"] }}</td><td>4 kg</td><td class="status">{{ row["capacity"] }}</td>
    </tr>{% endfor %}</tbody></table></div>
    {% else %}<p class="muted">No confirmed orders to bake for this date.</p>{% endif %}

    <h2>4. Replies</h2>
    <p class="muted">Follow-ups and confirmations are shown across all dates.</p>
    {% if data.reply_rows %}
    <div class="panel">{% for row in data.reply_rows %}
      <div class="reply"><span class="reply-label">{{ row["customer"] }} · {{ row["kind"] }}:</span> {{ row["text"] }}</div>
    {% endfor %}</div>
    {% else %}<p class="muted">No messages currently need a reply.</p>{% endif %}
  {% endif %}
</main>
</body>
</html>
"""


@app.get("/")
def dashboard():
    solopreneur.load_dotenv()
    api_key = os.environ.get("groq_API_KEY", "").strip()
    api_key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    selected_date = request.args.get("date", "all")
    if request.args.get("refresh") == "1":
        analyze_messages.cache_clear()

    try:
        messages_text = solopreneur.MESSAGES_FILE.read_text(encoding="utf-8")
        orders, replies, warning = analyze_messages(
            messages_text, api_key_hash, solopreneur.GROQ_MODEL
        )
        dates = sorted({
            order["date"] for order in orders.values() if order.get("date")
        })
        if selected_date != "all" and selected_date not in dates:
            selected_date = "all"
        data = build_dashboard_data(orders, replies, selected_date)
        error = None
    except (OSError, ValueError, RuntimeError) as exc:
        dates = []
        data = None
        warning = None
        error = f"Could not process messages: {exc}"

    extraction_mode = "Groq" if api_key else "Cached events + offline parser"
    return render_template_string(
        PAGE,
        data=data,
        dates=dates,
        selected_date=selected_date,
        extraction_mode=extraction_mode,
        warning=warning,
        error=error,
    )


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
