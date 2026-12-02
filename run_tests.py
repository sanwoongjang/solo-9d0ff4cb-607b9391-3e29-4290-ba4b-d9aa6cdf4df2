#!/usr/bin/env python3
"""隔离模式（-I）下的测试运行器：显式加入本地依赖目录后跑 unittest。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".pylibs"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import unittest

if __name__ == "__main__":
    loader = unittest.TestLoader()
    suite = loader.discover(os.path.join(os.path.dirname(__file__), "tests"))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
