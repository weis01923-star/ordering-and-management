"""
步驟 6 自動測試：應用層防護。

測試時把各種上限改小（例如逾時改成 0.5 秒），才不用真的等很久。

執行方式（在專案資料夾）：
    python -m unittest discover -s tests -v
"""

import socket
import time
import unittest

from helpers import ServerTestCase

from client_base import ConnectionLost

from protocol import MessageReader, encode_message


class TestConnectionLimits(ServerTestCase):

    def test_too_many_connections_from_same_ip(self):
        self.server.max_connections_per_ip = 3
        socks = [self.raw_socket() for _ in range(3)]
        self.wait_until(lambda: len(self.server.list_connections()) == 3)
        extra = self.raw_socket()
        reply = MessageReader(extra).read_message()
        self.assertFalse(reply['ok'])
        self.assertIn('同一台電腦的連線太多', reply['error'])
        # 有人離開後就可以再連
        socks[0].close()
        self.wait_until(lambda: len(self.server.list_connections()) == 2)
        self.connect_customer(1)

    def test_total_connection_limit(self):
        self.server.max_connections = 2
        self.raw_socket()
        self.raw_socket()
        self.wait_until(lambda: len(self.server.list_connections()) == 2)
        reply = MessageReader(self.raw_socket()).read_message()
        self.assertIn('連線數已滿', reply['error'])


class TestTimeouts(ServerTestCase):

    def test_must_hello_in_time(self):
        """連上來卻一直不報到（像 SYN flood 握手握一半），時間到就被斷線，釋放位子。"""
        self.server.login_timeout = 0.5
        sock = self.raw_socket()
        start = time.monotonic()
        self.assertEqual(sock.recv(100), b'')       # 伺服器主動關閉
        self.assertLess(time.monotonic() - start, 3)
        self.wait_until(lambda: self.server.list_connections() == [])

    def test_requests_without_hello_do_not_extend_time(self):
        self.server.login_timeout = 0.5
        conn = self.connect()
        conn.request('MENU')            # 一直查菜單但不報到，一樣會被斷線
        time.sleep(0.7)
        with self.assertRaises(ConnectionLost):
            conn.request('MENU')

    def test_after_hello_no_time_limit(self):
        self.server.login_timeout = 0.3
        conn = self.connect_customer(3)
        time.sleep(0.6)
        self.assertTrue(conn.request('MENU')['ok'])

    def test_slow_message_is_cut(self):
        """故意一個字一個字慢慢傳（Slowloris 攻擊），超過時間就被斷線。"""
        self.server.message_timeout = 0.5
        conn = self.connect_customer(3)
        sock = conn.sock
        start = time.monotonic()
        closed = False
        try:
            for ch in b'{"cmd": "MENU"':          # 永遠不送最後的換行
                sock.sendall(bytes([ch]))
                time.sleep(0.1)
                if time.monotonic() - start > 3:
                    break
            sock.settimeout(3)
            closed = sock.recv(100) == b''
        except OSError:
            closed = True
        self.assertTrue(closed)
        self.assertLess(time.monotonic() - start, 3)

    def test_customer_client_reconnects_if_slow_to_type(self):
        """舊連線放太久被伺服器關掉也沒關係：hello() 報到時一定會開一條新的連線。"""
        self.server.login_timeout = 0.3
        conn = self.connect()
        time.sleep(0.6)                           # 想太久
        self.assertTrue(conn.hello(role='customer', table=3)['ok'])


class TestRateLimit(ServerTestCase):

    def test_flood_is_rejected_then_disconnected(self):
        self.server.rate_limit = 5
        self.server.rate_limit_strikes = 10
        sock = self.raw_socket()
        reader = MessageReader(sock)
        sock.sendall(encode_message({'cmd': 'HELLO', 'role': 'customer', 'table': 1}))
        reader.read_message()
        ok = rejected = 0
        closed = False
        try:
            for _ in range(40):
                sock.sendall(encode_message({'cmd': 'MENU'}))
                reply = reader.read_message()
                if reply['ok']:
                    ok += 1
                else:
                    rejected += 1
        except (EOFError, OSError):
            closed = True
        self.assertLessEqual(ok, 5)            # 1 秒內最多 5 個成功
        self.assertGreater(rejected, 0)
        self.assertTrue(closed)                # 一直超速最後被斷線

    def test_normal_speed_is_fine(self):
        self.server.rate_limit = 5
        conn = self.connect_customer(1)
        for _ in range(8):
            self.assertTrue(conn.request('MENU')['ok'])
            time.sleep(0.3)      # 每秒約 3 個，遠低於上限 5 個（留足夠餘裕，避免電腦忙時誤判）


class TestLoginLock(ServerTestCase):

    def test_too_many_wrong_passwords(self):
        self.server.max_login_failures = 3
        conn = self.connect()
        for _ in range(2):
            self.assertEqual(conn.request('HELLO', role='chef', password='x')['error'], '密碼錯誤')
        reply = conn.request('HELLO', role='chef', password='x')
        self.assertIn('太多次', reply['error'])
        # 換一條新連線，就算密碼對了也暫時不能登入
        reply = self.connect().request('HELLO', role='chef', password='chef123')
        self.assertIn('太多次', reply['error'])
        # 顧客不需要密碼，不受影響
        self.connect_customer(2)

    def test_lock_expires(self):
        self.server.max_login_failures = 2
        self.server.login_lock_seconds = 0.5
        for _ in range(2):
            self.connect().request('HELLO', role='counter', password='x')
        time.sleep(0.6)
        self.connect_staff('counter')

    def test_success_resets_counter(self):
        self.server.max_login_failures = 3
        conn = self.connect()
        conn.request('HELLO', role='chef', password='x')
        conn.request('HELLO', role='chef', password='x')
        self.connect_staff('chef')        # 成功一次，計數歸零
        conn = self.connect()
        conn.request('HELLO', role='chef', password='x')
        conn.request('HELLO', role='chef', password='x')
        self.connect_staff('chef')


class TestServerStillWorks(ServerTestCase):

    def test_attacks_do_not_hurt_normal_users(self):
        """各種攻擊進行中，正常的顧客照樣能點餐。"""
        self.server.max_connections_per_ip = 50
        self.server.rate_limit = 5
        attackers = [self.raw_socket() for _ in range(20)]     # 佔線
        try:
            attackers[0].sendall(b'x' * (100 * 1024))           # 超長訊息
        except OSError:
            pass   # 伺服器可能在還沒傳完時就把它斷線了
        attackers[1].sendall(b'{"cmd": "ME')                    # 傳一半
        normal = self.connect_customer(9)
        self.assertTrue(normal.request('ORDER', items=[{'id': 1, 'qty': 1}])['ok'])

    def test_kicked_or_closed_connections_free_their_slot(self):
        self.server.max_connections_per_ip = 2
        a = self.raw_socket()
        self.raw_socket()
        self.wait_until(lambda: len(self.server.list_connections()) == 2)
        a.shutdown(socket.SHUT_RDWR)
        a.close()
        self.wait_until(lambda: len(self.server.list_connections()) == 1)
        self.connect_customer(1)


if __name__ == '__main__':
    unittest.main()
