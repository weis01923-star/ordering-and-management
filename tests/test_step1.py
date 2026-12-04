"""
步驟 1 自動測試：伺服器能啟動、客戶端連得上、能查菜單、遇到怪資料不會當掉。

執行方式（在專案資料夾）：
    python -m unittest discover -s tests -v
"""

import time
import unittest

from helpers import ServerTestCase

from client_base import display_width
from protocol import MessageReader, encode_message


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
        reply = self.connect().request('FLY_TO_MOON')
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
    """實際執行 customer_client.py，模擬使用者輸入桌號 3、1（看菜單）、0（離開）。"""

    def test_customer_sees_menu(self):
        output = self.run_client('customer_client.py', '3\n1\n0\n')
        self.assertIn('已連線到伺服器', output)
        self.assertIn('牛肉麵', output)
        self.assertIn('已離開', output)

    def test_customer_without_server(self):
        self.listener.close()   # 伺服器關掉
        self.server.stop()
        self.thread.join(timeout=3)
        output = self.run_client('customer_client.py', '')
        self.assertIn('連不上伺服器', output)


class TestDisplay(unittest.TestCase):

    def test_chinese_width(self):
        self.assertEqual(display_width('牛肉麵'), 6)
        self.assertEqual(display_width('Tea'), 3)


if __name__ == '__main__':
    unittest.main()
