"""
紀錄檔每天一個：logs/server-2026-12-24.log，過了半夜 12 點自動寫進新的一天的檔案。

執行方式（在專案資料夾）：
    python -m unittest discover -s tests -v
"""

import contextlib
import io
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

    def path(self, day):
        return os.path.join(self.folder, 'server-{}.log'.format(day))

    def test_daily_limit_stops_writing_until_next_day(self):
        """被攻擊時紀錄很多：當天超過上限就不再寫進檔案（畫面照常顯示），隔天恢復。"""
        handler = self.handler(max_bytes=300)
        screen = io.StringIO()
        logger = logging.getLogger('test_daily_log.limit')
        logger.propagate = False
        logger.addHandler(handler)
        logger.addHandler(logging.StreamHandler(screen))
        self.addCleanup(logger.handlers.clear)
        for n in range(50):
            record = logging.LogRecord('server', logging.INFO, __file__, 1,
                                       '第 {} 筆紀錄'.format(n), None, None)
            record.created = at(2026, 12, 24, 12, 0, n)
            logger.handle(record)
        text = self.read('2026-12-24')
        self.assertIn('第 0 筆紀錄', text)                     # 上限之前的照常寫入
        self.assertNotIn('第 49 筆紀錄', text)
        self.assertEqual(text.count('上限'), 1)
        note = len(text.splitlines()[-1].encode('utf-8')) + 1
        self.assertLessEqual(os.path.getsize(self.path('2026-12-24')), 300 + note)
        self.assertIn('第 49 筆紀錄', screen.getvalue())       # 畫面照常顯示
        self.write(handler, '隔天照常記錄', at(2026, 12, 25, 8, 0, 0))
        self.assertIn('隔天照常記錄', self.read('2026-12-25'))

    def test_counted_size_matches_file_on_every_platform(self):
        """Windows 會把換行寫成兩個位元組；檔案大小要跟程式算的一樣，上限才準。"""
        handler = self.handler()
        for n in range(20):
            self.write(handler, '第 {} 筆紀錄'.format(n), at(2026, 12, 24, 12, 0, n))
        self.assertEqual(handler.size, os.path.getsize(self.path('2026-12-24')))
        with open(self.path('2026-12-24'), 'rb') as f:
            self.assertNotIn(b'\r\n', f.read())

    def test_restart_after_limit_does_not_write_more(self):
        """超過上限後重開伺服器（同一天）：不會再多寫紀錄，也不會多一行說明。"""
        # 超過上限的那一筆比說明那一行還長：寫完說明後，檔案其實還沒到上限
        first = self.handler(max_bytes=400)
        for n in range(3):
            self.write(first, '很長的紀錄 ' + 'x' * 240, at(2026, 12, 24, 12, 0, n))
        self.assertLess(os.path.getsize(self.path('2026-12-24')), 400)
        first.close()
        second = self.handler(max_bytes=400)
        for n in range(10):
            self.write(second, '短紀錄{}'.format(n), at(2026, 12, 24, 13, 0, n))
        text = self.read('2026-12-24')
        self.assertEqual(text.count('上限'), 1)
        self.assertNotIn('短紀錄', text)

    def test_new_day_file_cannot_be_opened(self):
        """半夜換檔時開不了新檔：只提醒一次、之後只顯示在畫面上，不會每筆都印錯誤。"""
        handler = self.handler()
        os.makedirs(self.path('2026-12-25'))           # 故意讓隔天的檔名被資料夾佔住
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            for n in range(5):
                self.write(handler, '隔天的紀錄', at(2026, 12, 25, 0, 0, n))
        self.assertEqual(errors.getvalue().count('無法開啟'), 1)
        self.assertNotIn('Traceback', errors.getvalue())
        self.assertNotIn('Logging error', errors.getvalue())

    def test_folder_removed_while_running_is_created_again(self):
        handler = self.handler()
        self.write(handler, '今天的紀錄', at(2026, 12, 24, 12, 0, 0))
        handler.stream.close()
        shutil.move(self.folder, self.folder + '_moved')
        handler.stream = None
        handler.day = None
        self.write(handler, '資料夾不見之後', at(2026, 12, 25, 8, 0, 0))
        self.assertIn('資料夾不見之後', self.read('2026-12-25'))

    def test_record_after_close_is_ignored_quietly(self):
        handler = self.handler()
        handler.close()
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            self.write(handler, '關閉之後', time.time())      # 今天：不用換檔
        self.assertEqual(errors.getvalue(), '')

    def test_limit_counts_what_was_already_in_the_file(self):
        os.makedirs(self.folder)
        with open(os.path.join(self.folder, 'server-2026-12-24.log'), 'w', encoding='utf-8') as f:
            f.write('x' * 400 + '\n')
        handler = self.handler(max_bytes=300)
        self.write(handler, '這筆不該寫進去', at(2026, 12, 24, 15, 0, 0))
        self.assertNotIn('這筆不該寫進去', self.read('2026-12-24'))


if __name__ == '__main__':
    unittest.main()
