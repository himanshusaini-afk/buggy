# Examples

- [Fulfillment](fulfillment/) is the runnable Python example. It quotes shipments using stock reservations, carrier fees, and freight credits. From the repository root, run the walkthrough:

  ```bash
  python3 -m examples.run_fulfillment
  ```

  To investigate the package directly, run `buggy scan examples/fulfillment --budget 32`.
- [Expense API](expense-api/) is a historical test fixture. Its two Python modules and recorded investigation results are kept for comparison with the [`ts-final` baseline](https://github.com/himanshusaini-afk/buggy/tree/ts-final/examples).
