"""
審查後補強的測試：Codex 和獨立審查找到的問題，每一個都有對應的測試，確保修好之後不會再壞。

執行方式（在專案資料夾）：
    python -m unittest discover -s tests -v
"""

import logging
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest

from helpers import ServerTestCase, copy_fixtures

from client_base import ConnectionLost, ServerConnection
from protocol import MessageReader, encode_message
from server import OrderServer
from storage import lock_data_dir


# ---------------- 第 1 批：可能讓展示出事的問題 ----------------

class SilentServer(unittest.TestCase):
    """一個只接受連線、卻不好好回覆的假伺服器。"""

    def setUp(self):
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(5)
        self.address = self.listener.getsockname()
        self.accepted = []

        def accept_loop():
            try:
                while True:
                    self.accepted.append(self.listener.accept()[0])
            except OSError:
                pass

        threading.Thread(target=accept_loop, daemon=True).start()

    def tearDown(self):
        self.listener.close()
        for sock in self.accepted:
            sock.close()


class TestClientTimeouts(SilentServer):
    """伺服器不回覆或只回一半時，客戶端要顯示「連線中斷」，不能當掉。"""

    def test_no_reply(self):
        conn = ServerConnection(self.address, timeout=0.3)
        self.addCleanup(conn.close)
        with self.assertRaises(ConnectionLost):
            conn.request('MENU')

    def test_half_reply(self):
        conn = ServerConnection(self.address, timeout=0.3)
        self.addCleanup(conn.close)
        deadline = time.monotonic() + 2
        while not self.accepted and time.monotonic() < deadline:
            time.sleep(0.01)
        self.accepted[0].sendall(b'{"ok": tr')          # 只回一半就不動了
        with self.assertRaises(ConnectionLost):
            conn.request('MENU')


class TestOddMessages(ServerTestCase):
    """合法的 JSON、但內容很奇怪：伺服器要回錯誤，不能讓那條連線當掉。"""

    def ask(self, sock, reader, raw):
        sock.sendall(raw)
        return reader.read_message()

    def test_strange_command_types(self):
        sock = self.raw_socket()
        reader = MessageReader(sock)
        for raw in (b'{"cmd": ["MENU"]}\n', b'{"cmd": 123}\n', b'{"cmd": {"a": 1}}\n',
                    b'{"cmd": null}\n', b'{"cmd": "\\ud800"}\n'):
            reply = self.ask(sock, reader, raw)
            self.assertFalse(reply['ok'], raw)
        # 同一條連線還能正常使用
        self.assertTrue(self.ask(sock, reader, encode_message({'cmd': 'MENU'}))['ok'])

    def test_deeply_nested_json(self):
        sock = self.raw_socket()
        reader = MessageReader(sock)
        reply = self.ask(sock, reader, b'[' * 30000 + b'\n')
        self.assertFalse(reply['ok'])
        self.assertTrue(self.ask(sock, reader, encode_message({'cmd': 'MENU'}))['ok'])

    def test_command_name_cannot_fake_log_lines(self):
        records = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(record.getMessage())
        logger = logging.getLogger('server')
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        sock = self.raw_socket()
        reader = MessageReader(sock)
        fake = encode_message({'cmd': 'X\n2026-12-24 [INFO] 櫃檯 將訂單 #1 結帳'})
        self.assertFalse(self.ask(sock, reader, fake)['ok'])
        self.assertFalse(any('\n' in message for message in records), records)


class FlakyListener:
    """第一次 accept() 故意失敗（模擬 Windows 偶爾出現的 WSAECONNRESET）。"""

    def __init__(self, real):
        self.real = real
        self.failed = False

    def settimeout(self, value):
        self.real.settimeout(value)

    def fileno(self):
        return self.real.fileno()

    def accept(self):
        if not self.failed:
            self.failed = True
            raise ConnectionResetError(10054, '模擬連線在 accept 前被重置')
        return self.real.accept()


class TestAcceptLoop(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        copy_fixtures(self.tmp)
        self.server = OrderServer(data_dir=self.tmp)
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(5)
        self.addCleanup(self.listener.close)
        self.errors = []
        if hasattr(threading, 'excepthook'):
            old = threading.excepthook
            threading.excepthook = lambda args: self.errors.append(args.exc_value)
            self.addCleanup(setattr, threading, 'excepthook', old)

    def test_one_accept_error_does_not_stop_server(self):
        thread = threading.Thread(target=self.server.serve_forever,
                                  args=(FlakyListener(self.listener), 0.05), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.stop)
        conn = ServerConnection(self.listener.getsockname(), timeout=3)
        self.addCleanup(conn.close)
        self.assertTrue(conn.request('MENU')['ok'])
        self.assertEqual(self.errors, [])

    def test_closing_listener_ends_loop_quietly(self):
        """Windows 上先關 listener 會出現 WinError 10038；迴圈要安靜結束，不能留下背景錯誤。"""
        thread = threading.Thread(target=self.server.serve_forever,
                                  args=(self.listener, 0.05), daemon=True)
        thread.start()
        time.sleep(0.1)
        self.listener.close()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.errors, [])


class TestSingleServer(unittest.TestCase):
    """同一份資料只能有一個伺服器在用，避免訂單互相覆蓋。"""

    def test_data_folder_lock(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        first = lock_data_dir(tmp)
        with self.assertRaises(RuntimeError):
            lock_data_dir(tmp)
        first.close()
        lock_data_dir(tmp).close()     # 第一個關掉之後就可以再開


if __name__ == '__main__':
    unittest.main()
