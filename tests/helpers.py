"""
各步驟測試共用的工具：開一台測試用伺服器、執行客戶端程式。

測試用的菜單和密碼放在 tests/fixtures/，跟展示用的 data/ 分開：
展示時新增菜品、改密碼，都不會影響測試結果。
"""

import contextlib
import io
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, 'tests', 'fixtures')
sys.path.insert(0, ROOT)

import zen_utils  # noqa: E402
from client_base import ServerConnection  # noqa: E402
from server import OrderServer  # noqa: E402

# 測試時不要把伺服器的 log 印到畫面上（測試會故意製造錯誤，印出來會讓人以為壞了）
logging.getLogger('server').addHandler(logging.NullHandler())
logging.getLogger('server').propagate = False

PASSWORDS = {'chef': 'chef123', 'counter': 'counter123'}


def copy_fixtures(target_dir):
    """把測試用的菜單和密碼複製到 target_dir。"""
    for name in ('menu.json', 'accounts.json'):
        shutil.copy(os.path.join(FIXTURES, name), target_dir)


class ServerTestCase(unittest.TestCase):
    """每個測試都開一台全新的伺服器（用暫存資料夾，不會動到真正的資料）。

    背景執行緒如果發生沒被處理的錯誤，測試會判定失敗（不會被藏起來）。
    """

    def setUp(self):
        # 用 addCleanup 登記收尾動作：就算 setUp 做到一半失敗，已經做的也會被收拾。
        # 收尾的執行順序和登記順序相反：測試裡開的連線 → 關伺服器 → 檢查背景錯誤
        # → 刪暫存資料夾 → 還原錯誤處理器。
        self.thread_errors = []
        if hasattr(threading, 'excepthook'):        # Python 3.8 以上才有
            old_hook = threading.excepthook
            threading.excepthook = self._record_thread_error
            self.addCleanup(setattr, threading, 'excepthook', old_hook)
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(self._check_thread_errors)
        copy_fixtures(self.tmp)
        self.server = OrderServer(data_dir=self.tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            # 埠號 0 = 讓作業系統挑一個沒人用的埠
            self.listener = zen_utils.create_srv_socket(('127.0.0.1', 0))
        self.address = self.listener.getsockname()
        # 測試時每 0.05 秒檢查一次要不要關閉，測試才不會每次都等 1 秒
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       args=(self.listener, 0.05), daemon=True)
        self.thread.start()
        self._stopped = False
        self.addCleanup(self.stop_server)

    def _record_thread_error(self, args):
        self.thread_errors.append('{}: {}'.format(args.exc_type.__name__, args.exc_value))

    def _check_thread_errors(self):
        if self.thread_errors:
            self.fail('背景執行緒發生未處理的錯誤：' + '；'.join(self.thread_errors))

    def stop_server(self):
        """照正確順序關掉測試伺服器（可以重複呼叫）：停止接受連線 → 關 listener → 等所有連線結束。"""
        if self._stopped:
            return
        self._stopped = True
        self.server.stop()
        self.thread.join(timeout=3)
        self.listener.close()
        if self.thread.is_alive():
            self.fail('測試結束時，接受連線的執行緒沒有結束')
        if not self.server.shutdown(timeout=3):
            self.fail('測試結束時，伺服器還有處理中的操作沒有完成')
        deadline = time.monotonic() + 3
        while self.server.alive_workers() and time.monotonic() < deadline:
            time.sleep(0.02)
        if self.server.alive_workers():
            self.fail('測試結束時，伺服器還有服務客戶端的執行緒沒有結束')

    def raw_socket(self):
        sock = socket.create_connection(self.address, timeout=5)
        self.addCleanup(sock.close)
        return sock

    def connect(self):
        conn = ServerConnection(self.address, timeout=5)
        self.addCleanup(conn.close)
        return conn

    def connect_customer(self, table):
        """連線並以顧客身分報到。"""
        conn = self.connect()
        reply = conn.request('HELLO', role='customer', table=table)
        self.assertTrue(reply['ok'], reply)
        return conn

    def connect_staff(self, role):
        """連線並以廚師或櫃檯身分登入。"""
        conn = self.connect()
        reply = conn.request('HELLO', role=role, password=PASSWORDS[role])
        self.assertTrue(reply['ok'], reply)
        return conn

    def place_order(self, table=3, items=None):
        """以顧客身分點一張單，回傳訂單編號。"""
        conn = self.connect_customer(table)
        reply = conn.request('ORDER', items=items or [{'id': 1, 'qty': 1}])
        self.assertTrue(reply['ok'], reply)
        return reply['order']['id']

    def wait_until(self, condition, timeout=3):
        """等到 condition() 成立為止（伺服器在另一條執行緒處理，需要一點時間）。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.02)
        self.fail('等了 {} 秒條件還是沒有成立'.format(timeout))

    def run_client(self, script, keyboard_input, expect_code=0):
        """實際執行客戶端程式，把 keyboard_input 當成使用者打的字，回傳畫面輸出。

        也會檢查程式的結束碼，以及畫面上沒有出現 Traceback（程式當掉的錯誤訊息）。
        """
        env = dict(os.environ, PYTHONIOENCODING='utf-8')
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, script),
             '127.0.0.1', '-p', str(self.address[1])],
            input=keyboard_input.encode('utf-8'),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=15)
        output = result.stdout.decode('utf-8') + result.stderr.decode('utf-8')
        self.assertEqual(result.returncode, expect_code, output)
        self.assertNotIn('Traceback', output)
        return output
