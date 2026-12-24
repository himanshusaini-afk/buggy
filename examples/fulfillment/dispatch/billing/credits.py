"""A merchant can stack freight credits, but cannot receive a cash payout."""


class FreightCredit:
    def __init__(self, percent: int):
        if type(percent) is not int or percent < 0:
            raise ValueError("a credit percentage must be a non-negative integer")
        self.percent = percent

    def apply(self, fee_cents: int) -> int:
        """Return the freight still owed, between zero and the quoted fee."""
        if type(fee_cents) is not int or fee_cents < 0:
            raise ValueError("the carrier fee must be non-negative cents")
        # Seeded defect: stacked credits above 100% create a negative invoice.
        return fee_cents * (100 - self.percent) // 100
