"""
效能測試工具（tools/benchmark.py）的快速檢查：用很小的參數跑一次，確認工具本身能用。

執行方式（在專案資料夾）：
    python -m unittest discover -s tests -v
"""

import os
import sys
import unittest

from helpers import ROOT

sys.path.insert(0, os.path.join(ROOT, 'tools'))
import benchmark  # noqa: E402


class TestBenchmarkTool(unittest.TestCase):

    def test_tool_runs_without_errors(self):
        with benchmark.TestServer() as server:
            times = benchmark.test_response_time(server, count=8, rate=15)
            self.assertEqual(set(times), {'MENU', 'ORDER', 'MY_ORDERS'})

            rows = benchmark.test_concurrency(server, levels=(1, 5), requests_per_client=3, rate=10)
            self.assertEqual([row[2] for row in rows], [0, 0])          # 沒有失敗
            self.assertEqual([row[1] for row in rows], [3, 15])         # 每個請求都成功

            counts, samples, saved = benchmark.test_stability(server, minutes=0.05,
                                                              customers=2, rate=5)
            self.assertEqual(counts['errors'], [])
            self.assertEqual(saved, counts['orders'])
            self.assertTrue(samples)

    def test_does_not_touch_real_data(self):
        orders_file = os.path.join(ROOT, 'data', 'orders.json')
        before = os.path.getmtime(orders_file) if os.path.exists(orders_file) else None
        with benchmark.TestServer() as server:
            benchmark.test_response_time(server, count=4, rate=15)
        after = os.path.getmtime(orders_file) if os.path.exists(orders_file) else None
        self.assertEqual(before, after)


if __name__ == '__main__':
    unittest.main()
