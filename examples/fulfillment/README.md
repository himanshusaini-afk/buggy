# Fulfillment: from a failed order to a regression test

This Python project quotes an order against stock at several depots. It also plans a wave of orders against one shared ledger: an item reserved for the first order cannot ship again on the second. Each depot charges for its own parcels, freight credits reduce the invoice, and billing rounds the per-unit quote in whole cents. The package has no runtime dependencies and does no I/O on import.

| Module | Responsibility |
|---|---|
| [`dispatch/inventory.py`](dispatch/inventory.py) | Reserve units in depot order; retain remaining stock without modifying the caller's list. |
| [`dispatch/tariffs.py`](dispatch/tariffs.py) | Price the first and additional four-unit parcels per depot and delivery zone. |
| [`dispatch/billing/credits.py`](dispatch/billing/credits.py) | Apply a merchant's stacked freight credits. The charge must stay between zero and the carrier fee. |
| [`dispatch/billing/settlement.py`](dispatch/billing/settlement.py) | Round the quote using the required keyword `quantum`. No shipped units means a zero per-unit quote. |
| [`dispatch/orders.py`](dispatch/orders.py) | Combine allocations and billing into order receipts and a closing stock balance. |

## Run the walkthrough

From the **Buggy repository root**, with Python 3.10 or later:

```bash
python3 -m examples.run_fulfillment
```

The [runner](../run_fulfillment.py) copies only the application package and its project metadata to a fresh directory in the checkout. It uses the real CLI, Python API and a new MCP server over stdio. Findings, source edits and exported tests stay in the copy, which is removed afterward. The two seeded defects in this template remain reproducible.

With **pytest installed in the same interpreter**, the walkthrough also executes the generated regression tests and verifies the individual failure messages. In an activated test environment, `python3 -m pip install -e '.[dev]'` installs that extra. Without pytest the walkthrough still exports the tests, checks they compile, runs the other stages, and explicitly reports that the exported tests were not executed.

## What to look for

| Exact call | Business impact | Observed repair evidence |
|---|---|---|
| `FreightCredit(101).apply(1)` | A one-cent fee becomes **−1 cent**. Credits may cover freight but must not pay out cash. | The zero floor left 7 working inputs unchanged and fixed 4/4 similar failures. |
| `unit_charge(0, 0, quantum=1)` | An entirely backordered order raises `ZeroDivisionError` instead of returning a zero quote. | The zero-unit guard left 34 working inputs unchanged and fixed 3/3 similar failures. |

Both triggers recurred in 3/3 verification calls. The runner asks Buggy for candidate diffs and separately verifies its own two fixture fixes: keep input validation first and leave the credit object's percentage unchanged. A `verified` verdict describes the calls Buggy tried; checking the complete receipts and a multi-order wave tests the business choice as well.

| Version in the copy | Stored-trigger recheck | Exported pytest tests |
|---|---|---|
| Original | Both `still_failing`; recording the same charge twice keeps one finding | 2 fail for the recorded reasons |
| Both fixes applied | Both `fixed` | 2 pass |
| Required keyword renamed | Charge `unreachable`: the recorded call no longer binds | Not run at this step |
| Zero-unit defect restored | Charge `regressed` on two consecutive rechecks (CLI exit 1); credit stays `fixed` | 1 fails, 1 passes |
| Fix restored | Both `fixed` (exit 0) | 2 pass |

## Inspect the example yourself

These commands do not record findings or change the example's source. The first parses only; the other commands execute the trusted example.

```bash
base=examples/fulfillment/dispatch/billing
python3 -m buggy.cli functions "$base/settlement.py"
python3 -m buggy.cli scan examples/fulfillment --budget 32
python3 -m buggy.cli investigate FreightCredit.apply -f "$base/credits.py" \
  --pre 'type(percent) is int and 0 <= percent <= 200' \
  --pre 'type(fee_cents) is int and 0 <= fee_cents <= 100000' \
  --post 'result >= 0 and result <= fee_cents'
```

An unconstrained directory scan can reproduce intentional `ValueError`s on invalid orders. Use the domain conditions to distinguish those from the two billing defects. The stock reservation control checks `0 <= sum(result) <= requested`; `unconfirmed` means it found no failure within its budget.
