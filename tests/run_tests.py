"""Unified test runner for pre-commit hook and GitHub Actions."""

import os
import sys
import time
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)


def main():
    start = time.time()
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    suite.addTests(loader.loadTestsFromName("test_static"))
    suite.addTests(loader.loadTestsFromName("test_e2e"))

    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    elapsed = time.time() - start

    print(f"\nResumen: {result.testsRun} tests en {elapsed:.2f}s — "
          f"{'OK' if result.wasSuccessful() else 'FALLO'}")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
