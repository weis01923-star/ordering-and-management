"""
各步驟測試共用的工具：開一台測試用伺服器、執行客戶端程式。
"""

import contextlib
import io
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import zen_utils  # noqa: E402
from client_base import ServerConnection  # noqa: E402
from server import OrderServer  # noqa: E402


class ServerTestCase(unittest.TestCase):
    """每個測試都開一台全新的伺服器（用暫存資料夾，不會動到真正的資料）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        shutil.copy(os.path.join(ROOT, 'data', 'menu.json'), self.tmp)
        self.server = OrderServer(data_dir=self.tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            # 埠號 0 = 讓作業系統挑一個沒人用的埠
            self.listener = zen_utils.create_srv_socket(('127.0.0.1', 0))
        self.address = self.listener.getsockname()
        # 測試時每 0.05 秒檢查一次要不要關閉，測試才不會每次都等 1 秒
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       args=(self.listener, 0.05), daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.stop()
        self.thread.join(timeout=3)
        self.listener.close()
        shutil.rmtree(self.tmp)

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

    def run_client(self, script, keyboard_input):
        """實際執行客戶端程式，把 keyboard_input 當成使用者打的字，回傳畫面輸出。"""
        env = dict(os.environ, PYTHONIOENCODING='utf-8')
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, script),
             '127.0.0.1', '-p', str(self.address[1])],
            input=keyboard_input.encode('utf-8'),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=15)
        return result.stdout.decode('utf-8') + result.stderr.decode('utf-8')
