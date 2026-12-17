"""
紀錄檔每天一個：logs/server-2026-12-24.log，過了半夜 12 點自動寫進新的一天的檔案。

執行方式（在專案資料夾）：
    python -m unittest discover -s tests -v
"""

import logging
import os
import shutil
import tempfile
import time
import unittest

from helpers import ROOT  # noqa: F401  （讓 import server 找得到專案資料夾）

from server import DailyFileHandler  # noqa: E402


def at(year, month, day, hour, minute, second):
    """某個本地時間的時間戳記。"""
    return time.mktime((year, month, day, hour, minute, second, 0, 0, -1))


class TestDailyFileHandler(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.folder = os.path.join(self.tmp, 'logs')

    def handler(self, max_bytes=100000):
        handler = DailyFileHandler(self.folder, max_bytes)
        handler.setFormatter(logging.Formatter('%(message)s'))
        self.addCleanup(handler.close)
        return handler

    def write(self, handler, message, created):
        record = logging.LogRecord('server', logging.INFO, __file__, 1, message, None, None)
        record.created = created
        handler.handle(record)

    def read(self, day):
        with open(os.path.join(self.folder, 'server-{}.log'.format(day)), encoding='utf-8') as f:
            return f.read()

    def test_new_file_after_midnight(self):
        handler = self.handler()
        self.write(handler, '晚上的紀錄', at(2026, 12, 24, 23, 59, 59))
        self.write(handler, '隔天的紀錄', at(2026, 12, 25, 0, 0, 1))
        self.assertIn('晚上的紀錄', self.read('2026-12-24'))
        self.assertNotIn('隔天的紀錄', self.read('2026-12-24'))
        self.assertIn('隔天的紀錄', self.read('2026-12-25'))

    def test_folder_is_created_and_file_opened_at_start(self):
        """啟動時就開好今天的檔案：開不了要馬上知道，不是等到第一筆紀錄才出錯。"""
        self.handler()
        today = time.strftime('%Y-%m-%d')
        self.assertTrue(os.path.exists(os.path.join(self.folder, 'server-{}.log'.format(today))))

    def test_restart_same_day_keeps_earlier_lines(self):
        os.makedirs(self.folder)
        with open(os.path.join(self.folder, 'server-2026-12-24.log'), 'w', encoding='utf-8') as f:
            f.write('重開前的紀錄\n')
        handler = self.handler()
        self.write(handler, '重開後的紀錄', at(2026, 12, 24, 15, 0, 0))
        text = self.read('2026-12-24')
        self.assertIn('重開前的紀錄', text)
        self.assertIn('重開後的紀錄', text)

    def test_daily_limit_stops_writing_until_next_day(self):
        """被攻擊時紀錄很多：當天超過上限就不再寫進檔案（畫面照常顯示），隔天恢復。"""
        handler = self.handler(max_bytes=300)
        for n in range(50):
            self.write(handler, '第 {} 筆紀錄'.format(n), at(2026, 12, 24, 12, 0, n))
        text = self.read('2026-12-24')
        self.assertLessEqual(len(text.encode('utf-8')), 300 + 300)   # 上限加一行說明
        self.assertEqual(text.count('上限'), 1)
        self.assertNotIn('第 49 筆紀錄', text)
        self.write(handler, '隔天照常記錄', at(2026, 12, 25, 8, 0, 0))
        self.assertIn('隔天照常記錄', self.read('2026-12-25'))

    def test_limit_counts_what_was_already_in_the_file(self):
        os.makedirs(self.folder)
        with open(os.path.join(self.folder, 'server-2026-12-24.log'), 'w', encoding='utf-8') as f:
            f.write('x' * 400 + '\n')
        handler = self.handler(max_bytes=300)
        self.write(handler, '這筆不該寫進去', at(2026, 12, 24, 15, 0, 0))
        self.assertNotIn('這筆不該寫進去', self.read('2026-12-24'))


if __name__ == '__main__':
    unittest.main()
