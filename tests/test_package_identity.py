"""The worker must import the supplied source as the package's one target."""

import tempfile
import textwrap
import unittest
from pathlib import Path

from buggy.executor import Executor
from buggy.models import Outcome


class TestPackageIdentity(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="buggy-import-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def write(self, relative, source):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")
        return path

    def call(self, path, name, *args, source=None):
        if source is None:
            source = path.read_text(encoding="utf-8")
        with Executor(source, filename=str(path)) as executor:
            self.assertIsNone(executor.load_error, executor.load_error)
            result = executor.call(name, list(args))
            self.assertIs(result.outcome, Outcome.OK, result)
            return result.value

    def test_nested_reexports_share_one_class_and_module(self):
        self.write("shop/__init__.py", "from .eu import Price\n")
        self.write("shop/eu/__init__.py", "from .receipt import Price\n")
        self.write("shop/eu/receipt.py", "loads = []\nfrom .price import Price\n")
        target = self.write("shop/eu/price.py", """
            import sys
            from .receipt import loads
            loads.append(__name__)

            class Price:
                pass

            def identities():
                import shop
                from . import receipt
                return [Price is shop.Price is shop.eu.Price is receipt.Price,
                        sys.modules[__name__] is shop.eu.price, loads]
        """)
        self.assertEqual(self.call(target, "identities"), [True, True, ["shop.eu.price"]])

    def test_sibling_calls_patched_source_without_changing_disk_imports(self):
        self.write("ledger/__init__.py", "from .client import charge\n")
        self.write("ledger/client.py", "from .rates import rate as charge\n")
        target = self.write("ledger/rates.py", """
            def rate(n):
                return n + 1

            def through_sibling(n):
                from .client import charge
                return charge(n)
        """)
        # Import from disk before and after, including any normal bytecode cache.
        reader = self.write("ordinary.py", "from ledger import charge\n")
        original = target.read_text(encoding="utf-8")
        self.assertEqual(self.call(reader, "charge", 3), 4)
        self.assertEqual(self.call(target, "through_sibling", 3,
                                   source=original.replace("n + 1", "n + 7")), 10)
        self.assertEqual(target.read_text(encoding="utf-8"), original)
        self.assertEqual(self.call(reader, "charge", 3), 4)

    def test_patched_nested_initializer_is_the_package(self):
        self.write("shop/__init__.py", "from .eu import rate\n")
        self.write("shop/eu/data.py", "STEP = 3\n")
        target = self.write("shop/eu/__init__.py", """
            from .data import STEP

            def rate(n):
                return n + STEP

            def check(n):
                import shop.eu
                import sys
                return [shop.rate(n), shop.eu is sys.modules[__name__],
                        __spec__.name, __package__, __path__ == __spec__.submodule_search_locations]
        """)
        source = target.read_text(encoding="utf-8").replace("n + STEP", "n * STEP")
        self.assertEqual(self.call(target, "check", 4, source=source),
                         [12, True, "shop.eu", "shop.eu", True])

    def test_preloaded_names_resolve_to_the_target_package(self):
        # The bootstrap has buggy.models and json.decoder; it has the parent
        # but not the target for json.rates. Use a separate root for each.
        for package, leaf in (("buggy", "models"), ("json", "decoder"), ("json", "rates")):
            with self.subTest(package=package, leaf=leaf):
                directory = f"{leaf}/{package}"
                self.write(f"{directory}/__init__.py", f"from .{leaf} import amount\n")
                target = self.write(f"{directory}/{leaf}.py", """
                    def amount(n):
                        return n + 1

                    def via_package(n):
                        from . import amount
                        return amount(n)
                """)
                source = target.read_text(encoding="utf-8").replace("n + 1", "n * 2")
                self.assertEqual(self.call(target, "via_package", 3, source=source), 6)

    def test_top_level_initializer_imports_its_own_child(self):
        self.write("json/decoder.py", "from . import amount as read_amount\n")
        target = self.write("json/__init__.py", """
            def amount(n):
                return n + 1

            from .decoder import read_amount
        """)
        source = target.read_text(encoding="utf-8").replace("n + 1", "n - 1")
        self.assertEqual(self.call(target, "read_amount", 3, source=source), 2)

    def test_parent_failure_after_importing_target_is_a_load_error(self):
        self.write("ledger/__init__.py", "from .rates import rate\nfrom .missing import step\n")
        target = self.write("ledger/rates.py", "def rate(n):\n    return n + 1\n")
        with Executor(target.read_text(encoding="utf-8"), filename=str(target)) as executor:
            error = executor.load_error
            self.assertIsNotNone(error)
            self.assertIs(error.outcome, Outcome.RAISED)
            self.assertEqual(error.exception_type, "ModuleNotFoundError")
            self.assertIn("ledger.missing", error.message)
            self.assertIs(executor.call("rate", [3]), error)

    def test_import_failure_in_supplied_source_is_a_load_error(self):
        self.write("ledger/__init__.py", "from .rates import rate\n")
        target = self.write("ledger/rates.py", "def rate(n):\n    return n + 1\n")
        source = "from .missing import step\n" + target.read_text(encoding="utf-8")
        with Executor(source, filename=str(target)) as executor:
            error = executor.load_error
            self.assertIsNotNone(error)
            self.assertEqual(error.exception_type, "ModuleNotFoundError")
            self.assertIn("ledger.missing", error.message)

    def test_parent_alias_cannot_substitute_for_supplied_source(self):
        self.write("ledger/__init__.py", """
            import sys
            from . import defaults
            sys.modules[__name__ + '.rates'] = defaults
        """)
        self.write("ledger/defaults.py", "def rate(n):\n    return 0\n")
        target = self.write("ledger/rates.py", "def rate(n):\n    return n + 1\n")
        with Executor(target.read_text(encoding="utf-8"), filename=str(target)) as executor:
            error = executor.load_error
            self.assertIsNotNone(error)
            self.assertEqual(error.exception_type, "ImportError")
            self.assertIn("ledger.rates", error.message)
