"""Run the public walkthrough, including its per-stage assertions, on a clean copy."""

import unittest
from importlib.util import find_spec

from examples.run_fulfillment import EXAMPLE, run


class FulfillmentLifecycleTests(unittest.TestCase):
    def test_walkthrough_replays_real_calls_without_changing_the_example(self):
        sources = {path: path.read_bytes() for path in (EXAMPLE / "dispatch").rglob("*.py")}
        notes = run()
        for path, original in sources.items():
            self.assertEqual(path.read_bytes(), original, path)
        if find_spec("pytest") is not None:
            self.assertIn("original: 2 failed, 0 passed; fixed: 0 failed, 2 passed; "
                          "regressed: 1 failed, 1 passed; restored: 0 failed, 2 passed", notes[-1])
        else:
            self.assertIn("Exported tests were not executed", notes[-1])
