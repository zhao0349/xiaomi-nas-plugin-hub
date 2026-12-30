#!/usr/bin/env python3
"""Run the background rebuild and subsequent sync HTTP flows against synthetic cloud data."""
from pathlib import Path
import sys
import unittest

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    unittest.main(module="tests.test_micloudbackup_rebuild_production_flow", verbosity=2)
