"""Dispatch orders in priority order against one stock snapshot per wave."""

from .billing import FreightCredit, unit_charge
from .inventory import StockLedger
from .tariffs import freight_cents


def plan_wave(requests: list[int], stock: list[int], zone: str, rebate_percent: int = 0) -> dict:
    """Reserve shared stock in order, quote each shipment, and return the closing balance.

    :raises ValueError: invalid stock, order quantity, delivery zone, or credit.
    """
    if not isinstance(requests, list):
        raise ValueError("a wave must contain a list of requested quantities")
    ledger = StockLedger(stock)
    credit = FreightCredit(rebate_percent)
    receipts = []
    for requested in requests:
        picks = ledger.reserve(requested)
        shipped = sum(picks)
        gross = freight_cents(picks, zone)
        net = credit.apply(gross)
        receipts.append({
            "picks": picks,
            "shipped": shipped,
            "backordered": requested - shipped,
            "freight_cents": gross,
            "net_cents": net,
            "unit_cents": unit_charge(net, shipped, quantum=1),
        })
    return {"orders": receipts, "remaining": ledger.remaining,
            "net_cents": sum(row["net_cents"] for row in receipts)}


def plan_dispatch(requested: int, stock: list[int], zone: str, rebate_percent: int = 0) -> dict:
    """Quote a single order without consuming the caller's stock.

    :raises ValueError: invalid stock, order quantity, delivery zone, or credit.
    """
    return plan_wave([requested], stock, zone, rebate_percent)["orders"][0]
