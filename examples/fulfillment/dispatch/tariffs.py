"""A carrier bills each dispatching depot separately, in whole parcels."""

PARCEL_CAPACITY = 4
# Cents for the first parcel and each additional parcel from the same depot.
RATES = {"local": (300, 75), "regional": (450, 125)}


def freight_cents(picks: list[int], zone: str) -> int:
    if not isinstance(zone, str) or zone not in RATES:
        raise ValueError("unknown delivery zone")
    if not isinstance(picks, list) or not all(type(n) is int and n >= 0 for n in picks):
        raise ValueError("picks must be a list of non-negative unit counts")
    first, additional = RATES[zone]
    return sum(first + ((n - 1) // PARCEL_CAPACITY) * additional for n in picks if n)
