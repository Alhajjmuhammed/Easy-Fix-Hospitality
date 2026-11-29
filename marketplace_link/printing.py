"""Ticket text for marketplace orders (used by orders.printing.create_print_job)."""
from .services import marketplace_info

WIDTH = 48


def marketplace_lines(order) -> list:
    """MARKETPLACE + marketplace order number + customer. Never the pickup code."""
    info = marketplace_info(order) if order is not None else None
    if not info:
        return []
    how = "PICKUP - customer collects" if info.fulfilment == "pickup" else "DELIVERY - rider collects"
    lines = [
        "*" * WIDTH,
        "EASYFIX MARKETPLACE".center(WIDTH),
        f"Marketplace order: {info.marketplace_order}",
        f"Customer: {info.customer_name or '-'}"[:WIDTH],
        how,
    ]
    if info.collected_by == "seller":
        lines.append("PAY AT COUNTER")
    else:
        lines.append("PAID - do not take money")
    lines.append("*" * WIDTH)
    return lines


def add_marketplace_header(content: str, order) -> str:
    extra = marketplace_lines(order)
    if not extra or not content:
        return content
    lines = content.split("\n")
    at = next((i + 1 for i, line in enumerate(lines) if line.startswith("Table:")), None)
    if at is None:
        at = next((i + 1 for i, line in enumerate(lines) if line.startswith("Order #")), 3 if len(lines) > 3 else len(lines))
    return "\n".join(lines[:at] + extra + lines[at:])
