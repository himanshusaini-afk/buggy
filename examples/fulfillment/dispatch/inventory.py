"""Reserve units from depots in pick order; a shortage is a backorder."""


class StockLedger:
    def __init__(self, stock: list[int]):
        if not isinstance(stock, list) or not all(type(n) is int and n >= 0 for n in stock):
            raise ValueError("stock must be a list of non-negative unit counts")
        self.remaining = stock.copy()

    def reserve(self, requested: int) -> list[int]:
        """Return picks per depot and retain the remaining stock for the next order."""
        if type(requested) is not int or requested < 0:
            raise ValueError("requested units must be a non-negative integer")
        picks = []
        for depot, available in enumerate(self.remaining):
            take = min(requested, available)
            picks.append(take)
            self.remaining[depot] -= take
            requested -= take
        return picks
