"""
步驟 1 自動測試：伺服器能啟動、客戶端連得上、能查菜單、遇到怪資料不會當掉。

執行方式（在專案資料夾）：
    python -m unittest discover -s tests -v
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
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import zen_utils  # noqa: E402
from client_base import ServerConnection, display_width  # noqa: E402
from protocol import MessageReader, encode_message  # noqa: E402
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
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       args=(self.listener,), daemon=True)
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


class TestMenu(ServerTestCase):

    def test_menu_returns_items(self):
        reply = self.connect().request('MENU')
        self.assertTrue(reply['ok'])
        self.assertEqual(len(reply['menu']), 5)
        self.assertEqual(reply['menu'][0], {'id': 1, 'name': '牛肉麵', 'price': 120})

    def test_same_connection_can_ask_many_times(self):
        conn = self.connect()
        for _ in range(3):
            self.assertTrue(conn.request('MENU')['ok'])

    def test_unknown_command(self):
        reply = self.connect().request('HELLO')
        self.assertFalse(reply['ok'])
        self.assertIn('未知的指令', reply['error'])


class TestRobustness(ServerTestCase):
    """怪資料、斷線、多人同時連線，伺服器都不能當掉。"""

    def test_bad_json_gets_error_and_connection_still_works(self):
        sock = self.raw_socket()
        reader = MessageReader(sock)
        sock.sendall(b'this is not json\n')
        self.assertFalse(reader.read_message()['ok'])
        sock.sendall(encode_message({'cmd': 'MENU'}))
        self.assertTrue(reader.read_message()['ok'])

    def test_message_split_into_two_packets(self):
        sock = self.raw_socket()
        sock.sendall(b'{"cmd": ')
        time.sleep(0.2)
        sock.sendall(b'"MENU"}\n')
        self.assertTrue(MessageReader(sock).read_message()['ok'])

    def test_two_messages_in_one_packet(self):
        sock = self.raw_socket()
        reader = MessageReader(sock)
        sock.sendall(encode_message({'cmd': 'MENU'}) + encode_message({'cmd': 'MENU'}))
        self.assertTrue(reader.read_message()['ok'])
        self.assertTrue(reader.read_message()['ok'])

    def test_too_long_message_is_rejected(self):
        sock = self.raw_socket()
        try:
            sock.sendall(b'x' * (100 * 1024))   # 100 KB、沒有換行
        except OSError:
            pass   # 伺服器可能已經先斷線，也算通過
        reader = MessageReader(sock)
        try:
            reply = reader.read_message()
            self.assertFalse(reply['ok'])
            self.assertIn('太長', reply['error'])
            # 回完錯誤訊息後，伺服器要把這條連線關掉
            with self.assertRaises((EOFError, OSError)):
                reader.read_message()
        except (ConnectionResetError, ConnectionAbortedError):
            # Windows 上連線被強制關閉時，可能連錯誤訊息都收不到，一樣算伺服器有擋下來
            pass
        # 伺服器本身沒事，新的連線照樣能用
        self.assertTrue(self.connect().request('MENU')['ok'])

    def test_server_survives_client_disconnect(self):
        self.raw_socket().close()
        self.assertTrue(self.connect().request('MENU')['ok'])

    def test_two_clients_at_the_same_time(self):
        first = self.connect()
        second = self.connect()   # 第一個還連著，第二個也要能用
        self.assertTrue(second.request('MENU')['ok'])
        self.assertTrue(first.request('MENU')['ok'])


class TestCustomerProgram(ServerTestCase):
    """實際執行 customer_client.py，模擬使用者輸入 1（看菜單）再輸入 0（離開）。"""

    def test_customer_sees_menu(self):
        env = dict(os.environ, PYTHONIOENCODING='utf-8')
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, 'customer_client.py'),
             '127.0.0.1', '-p', str(self.address[1])],
            input=b'1\n0\n', stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, timeout=10)
        output = result.stdout.decode('utf-8')
        self.assertIn('已連線到伺服器', output)
        self.assertIn('牛肉麵', output)
        self.assertIn('已離開', output)

    def test_customer_without_server(self):
        env = dict(os.environ, PYTHONIOENCODING='utf-8')
        self.listener.close()   # 伺服器關掉
        self.server.stop()
        self.thread.join(timeout=3)
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, 'customer_client.py'),
             '127.0.0.1', '-p', str(self.address[1])],
            input=b'', stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, timeout=10)
        self.assertIn('連不上伺服器', result.stdout.decode('utf-8'))


class TestDisplay(unittest.TestCase):

    def test_chinese_width(self):
        self.assertEqual(display_width('牛肉麵'), 6)
        self.assertEqual(display_width('Tea'), 3)


if __name__ == '__main__':
    unittest.main()
