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

import chef_client  # noqa: E402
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


class FakeConnection:
    """假的伺服器連線：看訂單永遠回空清單；標記完成、刪除依序回傳 replies 裡的結果。"""

    def __init__(self, replies, ctrl_c_during_change=False):
        self.replies = list(replies)
        # True：每次都在送出途中按 Ctrl+C；也可以給一組「第幾次送出」（從 0 算）
        self.ctrl_c_during_change = ctrl_c_during_change
        self.changes = 0
        self.ctrl_c_pending = False

    def request(self, cmd, **fields):
        if cmd == 'LIST_ORDERS':
            return {'ok': True, 'orders': []}
        reply = self.replies.pop(0)
        pressed = (self.ctrl_c_during_change is True
                   or self.changes in (self.ctrl_c_during_change or ()))
        self.changes += 1
        if pressed and reply.get('ok'):
            self.ctrl_c_pending = True          # 送出途中按了 Ctrl+C，伺服器已經做完
        return reply


class TestChefReturnsToAutoRefresh(unittest.TestCase):
    """廚師從自動刷新按 Ctrl+C 出來、標記完成或刪除成功後，自動回到自動刷新。"""

    DONE = {'ok': True, 'order': {'id': 7, 'table': 3}}
    HIDDEN = {'ok': True, 'id': 7}
    FAILED = {'ok': False, 'error': '找不到訂單 #7'}

    def run_chef(self, keys, replies, ctrl_c_during_change=False):
        """模擬廚師依序輸入 keys，回傳自動刷新被開啟了幾次。"""
        conn = FakeConnection(replies, ctrl_c_during_change)
        started = []
        # 真的自動刷新要按 Ctrl+C 才會結束；這裡換成「記一筆就結束」，等於開了又按 Ctrl+C
        with mock.patch.object(chef_client, 'watch', side_effect=lambda refresh: started.append(1)), \
                mock.patch('builtins.input', side_effect=keys), \
                contextlib.redirect_stdout(io.StringIO()):
            chef_client.ChefScreen(conn).run()
        return len(started)

    def test_mark_done_from_auto_refresh_goes_back(self):
        self.assertEqual(self.run_chef(['4', '2', '7', '0'], [self.DONE]), 2)

    def test_hide_from_auto_refresh_goes_back(self):
        self.assertEqual(self.run_chef(['4', '3', '7', '0'], [self.HIDDEN]), 2)

    def test_failure_stays_at_menu(self):
        self.assertEqual(self.run_chef(['4', '2', '7', '0'], [self.FAILED]), 1)

    def test_retry_after_failure_still_goes_back(self):
        """編號打錯留在選單，馬上重打對的，成功後一樣回到自動刷新。"""
        self.assertEqual(self.run_chef(['4', '2', '9', '2', '7', '0'],
                                       [self.FAILED, self.DONE]), 2)

    def test_cancel_stays_at_menu(self):
        self.assertEqual(self.run_chef(['4', '2', '0', '0'], []), 1)

    def test_not_from_auto_refresh_stays_at_menu(self):
        self.assertEqual(self.run_chef(['2', '7', '0'], [self.DONE]), 0)

    def test_ctrl_c_during_change_stays_at_menu(self):
        self.assertEqual(self.run_chef(['4', '2', '7', '0'], [self.DONE],
                                       ctrl_c_during_change=True), 1)

    def test_choosing_to_stay_is_remembered(self):
        """送出途中按 Ctrl+C 選擇留在選單之後，下一次做完也不會突然跳回自動刷新。"""
        self.assertEqual(self.run_chef(['4', '2', '7', '1', '2', '8', '0'],
                                       [self.DONE, self.DONE], ctrl_c_during_change={0}), 1)

    def test_extra_ctrl_c_at_menu_keeps_auto_return(self):
        """離開自動刷新時多按了一次 Ctrl+C（落在選單上）：做完事照樣回到自動刷新。"""
        self.assertEqual(self.run_chef(['4', KeyboardInterrupt(), '2', '7', '0'], [self.DONE]), 2)

def make_order(order_id, status, table=3):
    return {'id': order_id, 'table': table, 'status': status, 'total': 120,
            'created_at': '2026-12-10 12:{:02d}:00'.format(order_id),
            'items': [{'id': 1, 'name': '牛肉麵', 'price': 120, 'qty': 1}]}


class SnapshotConnection:
    """假的伺服器連線：每次看訂單，依序回傳 snapshots 裡的一份訂單清單。"""

    def __init__(self, snapshots):
        self.snapshots = list(snapshots)
        self.ctrl_c_pending = False

    def request(self, cmd, **fields):
        return {'ok': True, 'orders': self.snapshots.pop(0)}


class TestChefQueue(unittest.TestCase):
    """廚師的自動刷新只列出待製作的訂單，最早點的排最上面（像排隊一樣）。"""

    def refresh(self, *snapshots):
        screen = chef_client.ChefScreen(SnapshotConnection(snapshots))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for _ in snapshots:
                screen.refresh()
        return out.getvalue()

    @staticmethod
    def listed_ids(output):
        return [line.split()[0] for line in output.splitlines() if line.startswith('#')]

    def test_only_pending_oldest_first(self):
        output = self.refresh([make_order(5, 'PAID'), make_order(3, 'PENDING'),
                               make_order(1, 'DONE'), make_order(2, 'PENDING'),
                               make_order(4, 'VOID')])
        self.assertEqual(self.listed_ids(output), ['#2', '#3'])
        self.assertIn('已完成 1 張', output)

    def test_nothing_to_cook(self):
        output = self.refresh([make_order(1, 'DONE')])
        self.assertEqual(self.listed_ids(output), [])
        self.assertIn('目前沒有待製作的訂單', output)

    def test_voided_order_is_announced(self):
        """正在做的訂單被櫃檯作廢：清單上不會只是默默消失，要提醒廚師。"""
        output = self.refresh([make_order(2, 'PENDING'), make_order(3, 'PENDING')],
                              [make_order(2, 'VOID'), make_order(3, 'PENDING')])
        self.assertIn('訂單 #2 已作廢，不用做了', output)

    def test_done_order_is_not_announced_as_voided(self):
        output = self.refresh([make_order(2, 'PENDING')], [make_order(2, 'DONE')])
        self.assertNotIn('已作廢', output)

    def test_view_orders_still_lists_everything(self):
        screen = chef_client.ChefScreen(SnapshotConnection(
            [[make_order(1, 'DONE'), make_order(2, 'PENDING'), make_order(3, 'VOID')]]))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            screen.show_orders()
        self.assertEqual(self.listed_ids(out.getvalue()), ['#1', '#2', '#3'])


if __name__ == '__main__':
    unittest.main()
