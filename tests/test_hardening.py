"""
審查後補強的測試：Codex 和獨立審查找到的問題，每一個都有對應的測試，確保修好之後不會再壞。

執行方式（在專案資料夾）：
    python -m unittest discover -s tests -v
"""

import contextlib
import io
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from helpers import ROOT, ServerTestCase, copy_fixtures

import counter_client
import customer_client
from client_base import ConnectionLost, ServerConnection
from protocol import DONE, PAID, MessageReader, encode_message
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



# ---------------- 第 2 批：金額與資料正確性、Ctrl+C ----------------

def keyboard(*answers, on_prompt=None):
    """假裝使用者依序打出 answers；on_prompt(提示文字) 可以在某個提示出現時做事。"""
    queue = list(answers)

    def fake_input(prompt=''):
        if on_prompt is not None:
            on_prompt(prompt)
        if not queue:
            raise EOFError
        return queue.pop(0)
    return mock.patch('builtins.input', fake_input)


class TestPriceConfirmation(ServerTestCase):
    """顧客確認時看到的價格，必須等於最後成立的訂單價格。"""

    def test_matching_price_is_accepted(self):
        reply = self.connect_customer(3).request(
            'ORDER', items=[{'id': 1, 'qty': 1, 'name': '牛肉麵', 'price': 120}])
        self.assertTrue(reply['ok'], reply)

    def test_price_changed_after_viewing(self):
        conn = self.connect_customer(3)
        self.server.set_price(1, 130)
        reply = conn.request('ORDER', items=[{'id': 1, 'qty': 1, 'name': '牛肉麵', 'price': 120}])
        self.assertFalse(reply['ok'])
        self.assertTrue(reply['menu_changed'])
        self.assertIn('130', reply['error'])
        self.assertEqual(self.server.orders_snapshot()['orders'], [])

    def test_dish_removed_after_viewing(self):
        conn = self.connect_customer(3)
        self.server.remove_dish(5)
        reply = conn.request('ORDER', items=[{'id': 5, 'qty': 1, 'name': '紅茶', 'price': 25}])
        self.assertTrue(reply['menu_changed'])

    def test_customer_is_asked_again_with_new_price(self):
        conn = self.connect_customer(3)
        state = {'changed': False}

        def change_price_once(prompt):
            if '確定送出' in prompt and not state['changed']:
                state['changed'] = True
                self.server.set_price(1, 130)          # 顧客看明細的時候，老闆改價

        out = io.StringIO()
        with keyboard('1', '1', '0', 'y', 'y', on_prompt=change_price_once), \
                contextlib.redirect_stdout(out):
            customer_client.place_order(conn)
        text = out.getvalue()
        self.assertIn('菜單已更新', text)
        self.assertIn('總金額：130 元', text)
        self.assertIn('點餐成功', text)
        self.assertEqual(self.server.orders_snapshot()['orders'][0]['total'], 130)


class TestDishIds(ServerTestCase):

    def test_ids_are_never_reused(self):
        self.server.remove_dish(5)
        self.assertEqual(self.server.add_dish('綠茶', 25)['id'], 6)
        restarted = OrderServer(data_dir=self.tmp)        # 重開伺服器也一樣
        restarted.remove_dish(6)
        self.assertEqual(restarted.add_dish('奶茶', 30)['id'], 7)

    def test_menu_file_keeps_next_id(self):
        self.server.add_dish('滷肉飯', 35)
        with open(os.path.join(self.tmp, 'menu.json'), encoding='utf-8') as f:
            data = json.load(f)
        self.assertEqual(data['next_id'], 7)
        self.assertEqual(data['dishes'][-1]['name'], '滷肉飯')

    def test_duplicate_dish_ids_are_rejected(self):
        with open(os.path.join(self.tmp, 'menu.json'), 'w', encoding='utf-8') as f:
            json.dump([{'id': 1, 'name': 'A', 'price': 1}, {'id': 1, 'name': 'B', 'price': 2}], f)
        with self.assertRaises(ValueError):
            OrderServer(data_dir=self.tmp)


class TestLargeReplies(ServerTestCase):

    def test_many_orders_still_listed(self):
        with self.server.lock:
            for n in range(1, 401):
                self.server.order_data['orders'].append({
                    'id': n, 'table': 1, 'status': 'PENDING', 'total': 120,
                    'created_at': '2026-12-04 10:00:00',
                    'items': [{'id': 1, 'name': '牛肉麵', 'price': 120, 'qty': 1, 'subtotal': 120}]})
            self.server.order_data['next_id'] = 401
        reply = self.connect_staff('chef').request('LIST_ORDERS')
        self.assertEqual(len(reply['orders']), 400)
        self.assertGreater(len(encode_message(reply)), 64 * 1024)   # 確實超過舊的 64 KB 上限


class TestTodayRevenue(ServerTestCase):

    def test_only_today_is_counted(self):
        with self.server.lock:
            self.server.order_data['orders'].append({
                'id': 99, 'table': 1, 'status': PAID, 'total': 130,
                'created_at': '2020-01-01 12:00:00', 'paid_at': '2020-01-01 12:30:00',
                'items': [{'id': 2, 'name': '炒飯', 'price': 130, 'qty': 1, 'subtotal': 130}]})
            self.server.order_data['next_id'] = 100
        order_id = self.place_order()
        self.connect_staff('chef').request('MARK_DONE', id=order_id)
        counter = self.connect_staff('counter')
        counter.request('PAY', id=order_id)
        self.assertEqual(counter.request('LIST_ORDERS')['paid_total'], 120)


class FakeConnection:
    """記錄送出了哪些指令的假連線。"""

    def __init__(self, replies):
        self.replies = replies
        self.sent = []

    def request(self, cmd, **fields):
        self.sent.append(cmd)
        reply = self.replies[cmd]
        if isinstance(reply, Exception):
            raise reply
        return reply


class TestCounterNeverPaysWithoutConfirming(unittest.TestCase):

    def test_lookup_failure_does_not_pay(self):
        conn = FakeConnection({'LIST_ORDERS': {'ok': False, 'error': '暫時失敗'},
                               'PAY': {'ok': True, 'order': {'total': 1}}})
        with keyboard('1'), contextlib.redirect_stdout(io.StringIO()):
            counter_client.CounterScreen(conn).pay()
        self.assertNotIn('PAY', conn.sent)

    def test_unknown_order_does_not_pay(self):
        conn = FakeConnection({'LIST_ORDERS': {'ok': True, 'orders': [], 'paid_total': 0},
                               'PAY': {'ok': True, 'order': {'total': 1}}})
        out = io.StringIO()
        with keyboard('7'), contextlib.redirect_stdout(out):
            counter_client.CounterScreen(conn).pay()
        self.assertNotIn('PAY', conn.sent)
        self.assertIn('找不到訂單 #7', out.getvalue())


class TestOrderReplyLost(unittest.TestCase):

    def test_customer_is_told_to_check_before_ordering_again(self):
        menu = [{'id': 1, 'name': '牛肉麵', 'price': 120}]
        conn = FakeConnection({'MENU': {'ok': True, 'menu': menu},
                               'ORDER': ConnectionLost('和伺服器的連線中斷了')})
        with keyboard('1', '1', '0', 'y'), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(ConnectionLost) as caught:
                customer_client.place_order(conn)
        self.assertIn('查我的訂單', str(caught.exception))


class TestOrdersFileCheck(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        copy_fixtures(self.tmp)

    def write_orders(self, data):
        with open(os.path.join(self.tmp, 'orders.json'), 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)

    def order(self, order_id, **changes):
        order = {'id': order_id, 'table': 1, 'status': 'PENDING', 'total': 120,
                 'created_at': '2026-12-04 10:00:00',
                 'items': [{'id': 1, 'name': '牛肉麵', 'price': 120, 'qty': 1, 'subtotal': 120}]}
        order.update(changes)
        return order

    def assert_rejected(self, data, words):
        self.write_orders(data)
        with self.assertRaises(ValueError) as caught:
            OrderServer(data_dir=self.tmp)
        self.assertIn(words, str(caught.exception))

    def test_duplicate_order_ids(self):
        self.assert_rejected({'next_id': 3, 'orders': [self.order(1), self.order(1)]}, '重複')

    def test_next_id_behind(self):
        self.assert_rejected({'next_id': 2, 'orders': [self.order(1), self.order(5)]}, 'next_id')

    def test_bad_status(self):
        self.assert_rejected({'next_id': 2, 'orders': [self.order(1, status='DELIVERED')]}, '狀態')

    def test_bad_hidden(self):
        self.assert_rejected({'next_id': 2, 'orders': [self.order(1)], 'hidden': {'chef': 'all'}},
                             'hidden')

    def test_old_file_without_hidden_still_loads(self):
        self.write_orders({'next_id': 2, 'orders': [self.order(1)]})
        server = OrderServer(data_dir=self.tmp)
        self.assertEqual(server.order_data['hidden'], {'chef': [], 'counter': []})


@unittest.skipIf(os.name == 'nt', '用訊號模擬 Ctrl+C 只在 Linux／macOS 上測')
class TestCtrlC(ServerTestCase):

    def start_client(self, script):
        env = dict(os.environ, PYTHONIOENCODING='utf-8')
        proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, script), '127.0.0.1', '-p', str(self.address[1])],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        return proc

    def test_ctrl_c_at_menu_does_not_quit(self):
        proc = self.start_client('chef_client.py')
        proc.stdin.write(b'chef123\n')
        proc.stdin.flush()
        time.sleep(1)
        proc.send_signal(signal.SIGINT)            # 在選單畫面按 Ctrl+C
        time.sleep(0.5)
        proc.stdin.write(b'1\n0\n')
        proc.stdin.flush()
        output = proc.communicate(timeout=10)[0].decode('utf-8')
        self.assertIn('要離開請選 0', output)
        self.assertIn('目前沒有訂單', output)       # 之後還能正常操作
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn('Traceback', output)

    def test_ctrl_c_during_request_keeps_conversation_in_sync(self):
        """一問一答進行到一半按 Ctrl+C：要等回覆收完才中斷，之後的問答不會錯位。"""
        conn = self.connect_customer(3)
        original = self.server.cmd_menu

        def slow_menu(request, session):
            time.sleep(0.4)
            return original(request, session)
        self.server.handlers['MENU'] = (slow_menu, None)
        # 直接把 Ctrl+C 送給主執行緒，讓它在「等回覆」的時候被打斷
        main_id = threading.main_thread().ident
        threading.Timer(0.1, signal.pthread_kill, args=(main_id, signal.SIGINT)).start()
        with self.assertRaises(KeyboardInterrupt):
            conn.request('MENU')                    # Ctrl+C 會等這次的回覆收完才發生
        self.server.handlers['MENU'] = (original, None)
        self.assertEqual(conn.request('MY_ORDERS'), {'ok': True, 'orders': []})


if __name__ == '__main__':
    unittest.main()
