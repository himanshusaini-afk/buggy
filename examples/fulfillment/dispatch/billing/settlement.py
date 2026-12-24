"""Allocate a carrier fee across an order in whole billing increments."""


def unit_charge(fee_cents: int, units: int, *, quantum: int) -> int:
    """Round the per-unit quote up to a multiple of quantum; no shipment costs zero."""
    if any(type(n) is not int for n in (fee_cents, units, quantum)):
        raise ValueError("billing inputs must be integers")
    if fee_cents < 0 or units < 0 or quantum <= 0:
        raise ValueError("negative amounts and non-positive increments are invalid")
    # Seeded defect: a fully backordered order has no shipped units.
    block = units * quantum
    return ((fee_cents + block - 1) // block) * quantum
