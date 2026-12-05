"""
展示預演後補上的測試：組員在 Windows 上照展示腳本實際操作一遍，把發現的問題改好，
每一個都有對應的測試。

執行方式（在專案資料夾）：
    python -m unittest discover -s tests -v
"""

import contextlib
import getpass
import inspect
import io
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

from helpers import PASSWORDS, ROOT, ServerTestCase

import client_base  # noqa: E402
from client_base import ConnectionLost, ServerConnection  # noqa: E402
from server_console import ServerConsole  # noqa: E402


class TestConnectAfterTyping(ServerTestCase):
    """打完桌號或密碼才連線：人打字比較慢，伺服器也不會跳出「太久沒報到」的警告。"""

    def connection_count(self):
        with self.server.conn_lock:
            return len(self.server.connections)

    def test_customer_program_waits_for_table_before_connecting(self):
        self.server.login_timeout = 0.3
        env = dict(os.environ, PYTHONIOENCODING='utf-8')
        with self.assertLogs('server', 'INFO') as logs:
            proc = subprocess.Popen(
                [sys.executable, os.path.join(ROOT, 'customer_client.py'),
                 '127.0.0.1', '-p', str(self.address[1])],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
            self.addCleanup(proc.wait, 5)
            self.addCleanup(proc.kill)
            time.sleep(0.8)                       # 使用者還在想桌號，已經超過報到期限
            self.assertEqual(self.connection_count(), 0)
            out, _ = proc.communicate('3\n1\n0\n'.encode('utf-8'), timeout=15)
        output = out.decode('utf-8')
        self.assertEqual(proc.returncode, 0, output)
        self.assertNotIn('Traceback', output)
        self.assertIn('已連線到伺服器', output)
        self.assertIn('牛肉麵', output)
        self.assertFalse([line for line in logs.output if '沒有報到' in line], logs.output)

    def test_customer_program_without_server(self):
        self.stop_server()
        output = self.run_client('customer_client.py', '3\n', expect_code=1)
        self.assertIn('連不上伺服器', output)
        self.assertIn('請確認', output)

    def test_chef_program_without_server(self):
        self.stop_server()
        output = self.run_client('chef_client.py', 'chef123\n', expect_code=1)
        self.assertIn('連不上伺服器', output)

    def test_wrong_password_closes_connection_until_next_try(self):
        conn = ServerConnection(self.address, timeout=5, connect=False)
        self.addCleanup(conn.close)
        self.assertEqual(self.connection_count(), 0)
        self.assertFalse(conn.hello(role='chef', password='wrong')['ok'])
        # 打錯就先斷開，不會佔著連線等人重打密碼
        self.wait_until(lambda: self.connection_count() == 0)
        self.assertTrue(conn.hello(role='chef', password=PASSWORDS['chef'])['ok'])
        self.assertTrue(conn.request('LIST_ORDERS')['ok'])
        self.assertEqual(self.connection_count(), 1)

    def test_slow_retype_after_wrong_password_gives_no_warning(self):
        self.server.login_timeout = 0.3
        conn = ServerConnection(self.address, timeout=5, connect=False)
        self.addCleanup(conn.close)
        with self.assertLogs('server', 'INFO') as logs:
            conn.hello(role='chef', password='wrong')
            time.sleep(0.6)                       # 重打密碼比較慢
            self.assertTrue(conn.hello(role='chef', password=PASSWORDS['chef'])['ok'])
        self.assertFalse([line for line in logs.output if '沒有報到' in line], logs.output)

    def test_request_before_hello_is_connection_lost(self):
        conn = ServerConnection(self.address, timeout=5, connect=False)
        with self.assertRaises(ConnectionLost):
            conn.request('MENU')


class TestPasswordInput(unittest.TestCase):

    def ask(self, typed='pw'):
        fake_stdin = mock.Mock()
        fake_stdin.isatty.return_value = True
        with mock.patch.object(sys, 'stdin', fake_stdin), \
                mock.patch.object(getpass, 'getpass', return_value=typed) as fake_getpass:
            self.assertEqual(client_base.ask_password('密碼> '), typed)
        return fake_getpass

    def test_stars_when_python_supports_it(self):
        fake_getpass = self.ask()
        if sys.version_info >= (3, 14):
            fake_getpass.assert_called_once_with('密碼> ', echo_char='*')
        else:
            fake_getpass.assert_called_once_with('密碼> ')

    def test_version_check_matches_real_getpass(self):
        """Python 3.14 起 getpass 才有 echo_char；版本判斷要和實際功能一致。"""
        has_echo_char = 'echo_char' in inspect.signature(getpass.getpass).parameters
        self.assertEqual(has_echo_char, sys.version_info >= (3, 14))

    def login(self, first_error):
        conn = mock.Mock()
        conn.address = ('127.0.0.1', 1060)
        conn.hello.side_effect = [{'ok': False, 'error': first_error},
                                  {'ok': True, 'role': 'chef'}]
        out = io.StringIO()
        with mock.patch.object(client_base, 'ask_password', return_value='x'), \
                contextlib.redirect_stdout(out):
            client_base.staff_login(conn, 'chef')
        return out.getvalue()

    def test_wrong_password_shows_hint(self):
        output = self.login('密碼錯誤')
        self.assertIn('登入失敗：密碼錯誤', output)
        self.assertIn('輸入法', output)
        self.assertIn('Caps Lock', output)
        self.assertIn('登入成功', output)

    def test_no_hint_when_locked(self):
        output = self.login('廚師密碼錯誤太多次，請 60 秒後再試')
        self.assertNotIn('輸入法', output)


class TestOneLineOrder(ServerTestCase):
    """點餐時「菜品編號 數量」打在同一行也可以。"""

    def last_order(self):
        return self.server.order_data['orders'][-1]

    def test_id_and_qty_on_one_line(self):
        output = self.run_client('customer_client.py', '3\n2\n1 2\n2 1\n0\ny\n0\n')
        self.assertIn('已加入：牛肉麵 x2', output)
        self.assertIn('已加入：炒飯 x1', output)
        self.assertIn('點餐成功', output)
        self.assertEqual(self.last_order()['total'], 120 * 2 + 80)

    def test_one_line_mistakes_are_asked_again(self):
        keys = '\n'.join([
            '3', '2',
            '1 0',        # 數量 0 不行
            '1 abc',      # 數量不是數字
            '1 2 3',      # 太多個數字
            '1', '2',     # 分兩次打照樣可以
            '0', 'y', '0',
        ]) + '\n'
        output = self.run_client('customer_client.py', keys)
        self.assertIn('數量請輸入 1–20 之間的數字', output)
        self.assertIn('例如 1 2', output)
        self.assertIn('已加入：牛肉麵 x2', output)
        self.assertEqual(self.last_order()['total'], 240)


class TestRejectionsAreLogged(ServerTestCase):
    """被擋下的操作，server.log 要記下原因（不能只記「要求 PAY」）。"""

    def test_reason_is_logged(self):
        order_id = self.place_order()
        counter = self.connect_staff('counter')
        with self.assertLogs('server', 'INFO') as logs:
            reply = counter.request('PAY', id=order_id)
        self.assertFalse(reply['ok'])
        self.assertTrue([line for line in logs.output
                         if 'PAY 被拒絕' in line and reply['error'] in line], logs.output)

    def test_success_is_not_logged_as_rejected(self):
        order_id = self.place_order()
        chef = self.connect_staff('chef')
        with self.assertLogs('server', 'INFO') as logs:
            self.assertTrue(chef.request('MARK_DONE', id=order_id)['ok'])
        self.assertFalse([line for line in logs.output if '被拒絕' in line], logs.output)


class TestPlainDisconnectMessage(ServerTestCase):

    def test_kicked_customer_sees_plain_message(self):
        conn = self.connect_customer(3)
        with self.server.conn_lock:
            conn_id, = list(self.server.connections)
        self.assertTrue(self.server.kick(conn_id))
        with self.assertRaises(ConnectionLost) as caught:
            for _ in range(3):              # 有時第一次送出還來不及發現已經斷線
                conn.request('MENU')
        message = str(caught.exception)
        self.assertIn('連線中斷', message)
        self.assertIn('可能', message)
        self.assertNotIn('Errno', message)
        self.assertNotIn('WinError', message)


class TestKickUsage(ServerTestCase):

    def test_usage_has_example(self):
        lines = []
        ServerConsole(self.server, output=lines.append).execute('kick')
        self.assertTrue([line for line in lines if '例如 kick 6' in line], lines)


if __name__ == '__main__':
    unittest.main()
