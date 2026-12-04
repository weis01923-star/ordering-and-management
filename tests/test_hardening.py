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
        old_level = logger.level
        logger.setLevel(logging.INFO)                  # 要收到 INFO 等級的「要求 ...」紀錄
        self.addCleanup(logger.setLevel, old_level)
        sock = self.raw_socket()
        reader = MessageReader(sock)
        fake = encode_message({'cmd': 'X\n2026-12-24 [INFO] 櫃檯 將訂單 #1 結帳'})
        self.assertFalse(self.ask(sock, reader, fake)['ok'])
        requested = [m for m in records if '要求' in m]
        self.assertTrue(requested, records)            # 確實有記下這個請求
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



# ---------------- 第 3 批：防護補強 ----------------

class TestLoginLockPerRole(ServerTestCase):

    def test_counter_mistakes_do_not_lock_chef(self):
        """展示時三個角色都在同一台電腦：櫃檯打錯密碼，不能連廚師一起鎖住。"""
        self.server.max_login_failures = 2
        for _ in range(2):
            self.connect().request('HELLO', role='counter', password='x')
        reply = self.connect().request('HELLO', role='counter', password='counter123')
        self.assertIn('太多次', reply['error'])
        self.connect_staff('chef')

    def test_lock_lasts_the_full_time(self):
        self.server.max_login_failures = 2
        self.server.login_lock_seconds = 0.6
        self.connect().request('HELLO', role='chef', password='x')
        time.sleep(0.4)
        self.connect().request('HELLO', role='chef', password='x')     # 第 2 次：開始封鎖 0.6 秒
        time.sleep(0.35)                                                # 距離第 1 次已超過 0.6 秒
        reply = self.connect().request('HELLO', role='chef', password='chef123')
        self.assertIn('太多次', reply['error'])                          # 但封鎖還沒結束

    def test_parallel_guessing_gets_no_extra_tries(self):
        self.server.max_login_failures = 3
        self.server.max_connections_per_ip = 50
        replies = []
        conns = [self.connect() for _ in range(12)]
        start = threading.Event()

        def guess(conn):
            start.wait()
            try:
                replies.append(conn.request('HELLO', role='chef', password='guess')['error'])
            except ConnectionLost:
                replies.append('斷線')

        threads = [threading.Thread(target=guess, args=(c,)) for c in conns]
        for thread in threads:
            thread.start()
        start.set()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(len(replies), 12)                # 12 個都有結果
        locked = [r for r in replies if '太多次' in r]
        plain_wrong = [r for r in replies if r == '密碼錯誤']
        self.assertEqual(len(locked) + len(plain_wrong), 12, replies)   # 沒有意外斷線
        self.assertLessEqual(len(plain_wrong), 2)        # 第 3 次起都是「太多次」


class TestRateLimitHardening(ServerTestCase):

    def test_malformed_messages_are_rate_limited(self):
        self.server.rate_limit = 5
        self.server.rate_limit_strikes = 10
        sock = self.raw_socket()
        reader = MessageReader(sock)
        replies = []
        try:
            for _ in range(60):
                sock.sendall(b'not json\n')
                replies.append(reader.read_message()['error'])
        except (EOFError, OSError):
            pass
        self.assertIn('請求太頻繁，請稍後再試', replies)
        self.assertLess(len(replies), 60)          # 最後被斷線

    def test_occasional_bursts_do_not_add_up(self):
        self.server.rate_limit = 2
        self.server.rate_limit_strikes = 3
        self.server.strike_window = 0.3
        conn = self.connect_customer(1)
        time.sleep(1.1)        # 報到（HELLO）本身也算一次，先等它過了 1 秒

        def burst():
            return [conn.request('MENU')['ok'] for _ in range(4)]   # 2 個成功、2 個超速

        burst()
        time.sleep(1.1)        # 隔一段時間再手快一次，之前的超速次數已經不算
        burst()
        time.sleep(1.1)
        self.assertTrue(conn.request('MENU')['ok'])   # 沒有被斷線


class TestSendTimeout(ServerTestCase):

    def test_client_that_never_reads_is_dropped(self):
        """對方一直送請求、卻從來不收回覆：伺服器送不出去時不能永遠卡住，要放棄這條連線。"""
        self.server.send_timeout = 0.5
        self.server.rate_limit = 100000
        with self.server.lock:
            for n in range(1, 401):
                self.server.order_data['orders'].append({
                    'id': n, 'table': 1, 'status': 'PENDING', 'total': 120,
                    'created_at': '2026-12-04 10:00:00',
                    'items': [{'id': 1, 'name': '牛肉麵', 'price': 120, 'qty': 1, 'subtotal': 120}]})
            self.server.order_data['next_id'] = 401
        sock = self.raw_socket()
        reader = MessageReader(sock, max_bytes=10 ** 8)
        sock.sendall(encode_message({'cmd': 'HELLO', 'role': 'chef', 'password': 'chef123'}))
        reader.read_message()
        sock.settimeout(0.5)
        try:
            for _ in range(500):              # 每個回覆約 70 KB，從來不讀
                sock.sendall(encode_message({'cmd': 'LIST_ORDERS'}))
        except OSError:
            pass
        self.wait_until(lambda: self.server.list_connections() == [], timeout=10)


class TestHousekeeping(ServerTestCase):

    def test_warning_records_are_removed_when_connection_ends(self):
        sock = self.raw_socket()
        reader = MessageReader(sock)
        sock.sendall(b'not json\n')
        reader.read_message()
        conn_id = self.server.list_connections()[0]['id']
        sock.close()
        self.wait_until(lambda: self.server.list_connections() == [])
        self.assertFalse([k for k in self.server.last_warning if k.endswith('-{}'.format(conn_id))])



# ---------------- 第 4 批：測試補強 ----------------

class TestSimultaneousStaffActions(ServerTestCase):
    """兩個櫃檯同時處理同一張單：只能有一個成功。"""

    def race(self, actions):
        order_id = self.place_order()
        self.connect_staff('chef').request('MARK_DONE', id=order_id)
        counters = [self.connect_staff('counter') for _ in actions]
        start = threading.Event()
        results = []

        def run(conn, cmd):
            start.wait()
            results.append(conn.request(cmd, id=order_id)['ok'])

        threads = [threading.Thread(target=run, args=(c, cmd)) for c, cmd in zip(counters, actions)]
        for thread in threads:
            thread.start()
        start.set()
        for thread in threads:
            thread.join(timeout=5)
        return results, self.server.orders_snapshot()['orders'][0]

    def test_pay_twice_at_once(self):
        results, order = self.race(['PAY', 'PAY'])
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(order['status'], PAID)

    def test_pay_and_void_at_once(self):
        results, order = self.race(['PAY', 'VOID'])
        self.assertEqual(sorted(results), [False, True])
        self.assertIn(order['status'], (PAID, 'VOID'))


class TestSaveFailures(ServerTestCase):
    """存檔失敗（例如硬碟滿、檔案被鎖住）：回覆失敗，而且資料要回到原本的樣子。"""

    def broken_disk(self):
        def fail(path, data):
            raise OSError('模擬：硬碟寫入失敗')
        return mock.patch('server.save_json', fail)

    def test_failed_order_leaves_no_trace(self):
        conn = self.connect_customer(3)
        with self.broken_disk():
            reply = conn.request('ORDER', items=[{'id': 1, 'qty': 1}])
        self.assertFalse(reply['ok'])
        self.assertEqual(self.server.orders_snapshot()['orders'], [])
        # 修好之後再點，編號還是從 1 開始
        self.assertEqual(conn.request('ORDER', items=[{'id': 1, 'qty': 1}])['order']['id'], 1)

    def test_failed_status_change_is_undone(self):
        order_id = self.place_order()
        chef = self.connect_staff('chef')
        with self.broken_disk():
            self.assertFalse(chef.request('MARK_DONE', id=order_id)['ok'])
        self.assertEqual(self.server.orders_snapshot()['orders'][0]['status'], 'PENDING')
        self.assertTrue(chef.request('MARK_DONE', id=order_id)['ok'])

    def test_failed_menu_change_is_undone(self):
        with self.broken_disk():
            with self.assertRaises(OSError):
                self.server.add_dish('滷肉飯', 35)
            with self.assertRaises(OSError):
                self.server.set_price(1, 999)
        self.assertEqual(len(self.server.menu_snapshot()), 5)
        self.assertEqual(self.server.menu_snapshot()[0]['price'], 120)
        self.assertEqual(self.server.add_dish('滷肉飯', 35)['id'], 6)    # 編號沒有被浪費掉



# ---------------- 第 6 批：Codex 第二輪找到的嚴重問題 ----------------

def slow_down(server, cmd, seconds):
    """讓伺服器處理某個指令時故意慢一點，方便在「處理到一半」時做事。"""
    handler, roles = server.handlers[cmd]

    def slow(request, session):
        time.sleep(seconds)
        return handler(request, session)
    server.handlers[cmd] = (slow, roles)


def press_ctrl_c_later(seconds):
    """seconds 秒後對主執行緒按 Ctrl+C。"""
    main_id = threading.main_thread().ident
    threading.Timer(seconds, signal.pthread_kill, args=(main_id, signal.SIGINT)).start()


@unittest.skipIf(os.name == 'nt', '用訊號模擬 Ctrl+C 只在 Linux／macOS 上測')
class TestCtrlCKeepsResults(ServerTestCase):
    """送單、結帳途中按 Ctrl+C：如果伺服器已經做了，畫面一定要顯示結果，不能說「已取消」。"""

    def run_without_interrupt(self, action):
        """執行 action；如果 Ctrl+C 變成中斷跑出來，判定這個測試失敗（而不是讓整個測試停掉）。"""
        try:
            return action()
        except KeyboardInterrupt:
            self.fail('操作已經完成，Ctrl+C 卻變成「中斷」，結果沒有顯示給使用者')

    def test_order_finished_during_ctrl_c_is_shown(self):
        conn = self.connect_customer(3)
        slow_down(self.server, 'ORDER', 0.5)
        out = io.StringIO()
        press_ctrl_c_later(0.25)
        with keyboard('1', '1', '0', 'y'), contextlib.redirect_stdout(out):
            self.run_without_interrupt(lambda: customer_client.place_order(conn))
        text = out.getvalue()
        self.assertIn('點餐成功！訂單編號 #1', text)
        self.assertNotIn('已取消', text)
        self.assertTrue(conn.ctrl_c_pending)
        self.assertEqual(len(self.server.orders_snapshot()['orders']), 1)

    def test_pay_finished_during_ctrl_c_is_shown(self):
        order_id = self.place_order()
        self.connect_staff('chef').request('MARK_DONE', id=order_id)
        counter = self.connect_staff('counter')
        slow_down(self.server, 'PAY', 0.5)
        press_ctrl_c_later(0.25)
        reply = self.run_without_interrupt(lambda: counter.request('PAY', id=order_id))
        self.assertTrue(reply['ok'])
        self.assertTrue(counter.ctrl_c_pending)

    def test_ctrl_c_right_before_result_is_printed(self):
        """伺服器回覆成功之後、「點餐成功」還沒印出來的那一瞬間按 Ctrl+C，也要照樣顯示結果。"""
        conn = self.connect_customer(3)
        main_id = threading.main_thread().ident
        printed = []
        pressed = []

        def print_but_press_ctrl_c_first(*args, **kwargs):
            text = ' '.join(str(a) for a in args)
            if '點餐成功' in text and not pressed:
                pressed.append(True)
                signal.pthread_kill(main_id, signal.SIGINT)   # 就在印出來之前按下
                time.sleep(0.05)
            printed.append(text)

        with keyboard('1', '1', '0', 'y'), \
                mock.patch('builtins.print', print_but_press_ctrl_c_first):
            self.run_without_interrupt(lambda: customer_client.place_order(conn))
        self.assertTrue(pressed)                           # 確實有在那一瞬間按下
        self.assertTrue(any('點餐成功' in line for line in printed))
        self.assertTrue(conn.ctrl_c_pending)

    def test_rejected_change_during_ctrl_c_is_cancelled(self):
        order_id = self.place_order()                    # 還沒做好，結帳會被拒絕
        counter = self.connect_staff('counter')
        slow_down(self.server, 'PAY', 0.5)
        press_ctrl_c_later(0.25)
        with self.assertRaises(KeyboardInterrupt):
            counter.request('PAY', id=order_id)
        self.assertTrue(counter.request('LIST_ORDERS')['ok'])      # 之後問答仍然對得上


class TestGracefulShutdown(ServerTestCase):
    """關閉伺服器：不再接新的請求、正在做的做完、所有連線結束後才算關好。"""

    def test_request_after_stop_is_refused(self):
        conn = self.connect_customer(3)
        self.server.stop()
        try:
            reply = conn.request('ORDER', items=[{'id': 1, 'qty': 1}])
            self.assertFalse(reply['ok'])
            self.assertIn('正在關閉', reply['error'])
        except ConnectionLost:
            pass        # 閒置的連線已經自己發現要關閉而結束，也算拒絕
        self.assertEqual(self.server.orders_snapshot()['orders'], [])

    def test_shutdown_waits_for_order_in_progress(self):
        conn = self.connect_customer(3)
        slow_down(self.server, 'ORDER', 0.5)
        results = []

        def order():
            try:
                results.append(conn.request('ORDER', items=[{'id': 1, 'qty': 1}]))
            except ConnectionLost as e:
                results.append(e)

        worker = threading.Thread(target=order)
        worker.start()
        time.sleep(0.15)                                  # 訂單處理到一半
        self.assertTrue(self.server.shutdown(timeout=3))  # 等它做完才回來
        worker.join(timeout=3)
        with open(os.path.join(self.tmp, 'orders.json'), encoding='utf-8') as f:
            self.assertEqual(len(json.load(f)['orders']), 1)   # 有存進檔案

    def test_shutdown_closes_idle_connections(self):
        conn = self.connect_customer(3)
        self.assertTrue(self.server.shutdown(timeout=3))
        self.assertEqual(self.server.list_connections(), [])
        with self.assertRaises(ConnectionLost):
            conn.request('MENU')


class TestOrdersFileDeepCheck(TestOrdersFileCheck):
    """訂單檔被手動改壞：金額、型別、時間欄位都要檢查，不能帶著錯的資料啟動。"""

    def test_total_does_not_match_items(self):
        self.assert_rejected({'next_id': 2, 'orders': [self.order(1, total=999)]}, '總額')

    def test_status_with_wrong_type(self):
        self.assert_rejected({'next_id': 2, 'orders': [self.order(1, status=['PAID'])]}, '狀態')

    def test_paid_without_paid_time(self):
        self.assert_rejected({'next_id': 2, 'orders': [self.order(
            1, status='PAID', done_at='2026-12-04 10:05:00', paid_at=None)]}, 'paid_at')

    def test_bad_quantity(self):
        bad = self.order(1)
        bad['items'][0]['qty'] = 0
        self.assert_rejected({'next_id': 2, 'orders': [bad]}, '品項')

    def test_bad_table(self):
        self.assert_rejected({'next_id': 2, 'orders': [self.order(1, table=99)]}, '桌號')

    def test_money_must_be_whole_numbers(self):
        self.assert_rejected({'next_id': 2, 'orders': [self.order(1, total=120.0)]}, '總額')
        bad = self.order(1)
        bad['items'][0]['subtotal'] = 120.0
        self.assert_rejected({'next_id': 2, 'orders': [bad]}, '小計')

    def test_item_needs_id_and_sane_price(self):
        bad = self.order(1)
        del bad['items'][0]['id']
        self.assert_rejected({'next_id': 2, 'orders': [bad]}, '品項')
        bad = self.order(1, total=100000)
        bad['items'][0].update(price=100000, subtotal=100000)
        self.assert_rejected({'next_id': 2, 'orders': [bad]}, '品項')

    def test_times_must_be_real_times(self):
        for paid_at in ('', '2026-12-04 亂寫'):
            self.assert_rejected({'next_id': 2, 'orders': [self.order(
                1, status='PAID', done_at='2026-12-04 10:05:00', paid_at=paid_at)]}, 'paid_at')


class TestRevenueWithOddData(ServerTestCase):

    def test_missing_paid_time_does_not_break_counter_list(self):
        with self.server.lock:
            self.server.order_data['orders'].append(
                {'id': 1, 'table': 1, 'status': PAID, 'total': 120, 'paid_at': None,
                 'created_at': '2026-12-04 10:00:00',
                 'items': [{'id': 1, 'name': '牛肉麵', 'price': 120, 'qty': 1, 'subtotal': 120}]})
            self.server.order_data['next_id'] = 2
        reply = self.connect_staff('counter').request('LIST_ORDERS')
        self.assertTrue(reply['ok'], reply)



# ---------------- 第 7 批：Codex 第二輪的中等與小問題 ----------------

class TestLockErrors(unittest.TestCase):

    def test_missing_folder_is_not_reported_as_another_server(self):
        missing = os.path.join(tempfile.gettempdir(), 'no-such-folder-ordering-test', 'data')
        with self.assertRaises(RuntimeError) as caught:
            lock_data_dir(missing)
        self.assertIn('無法建立鎖檔', str(caught.exception))
        self.assertNotIn('另一個伺服器', str(caught.exception))


class TestCounterRefresh(unittest.TestCase):

    def test_revenue_change_alone_is_shown(self):
        """櫃檯開著自動刷新過了午夜：訂單沒變、只有今日營收歸零，也要重新顯示。"""
        replies = [{'ok': True, 'orders': [], 'paid_total': 120},
                   {'ok': True, 'orders': [], 'paid_total': 0}]
        conn = FakeConnection({})
        conn.request = lambda cmd, **fields: replies.pop(0)
        screen = counter_client.CounterScreen(conn)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            screen.refresh()
            screen.refresh()
        self.assertIn('今日已收 120 元', out.getvalue())
        self.assertIn('今日已收 0 元', out.getvalue())


class TestLoginDeadlineStartsAtAccept(ServerTestCase):

    def test_deadline_counts_from_accept_time(self):
        """報到期限從「接受連線」那一刻開始算，不是從執行緒開始執行才算。"""
        self.server.login_timeout = 0.5
        a, b = socket.socketpair()
        self.addCleanup(b.close)
        session = self.server.register(a, ('127.0.0.1', 50000))
        session['accepted_at'] -= 10                  # 假裝在佇列裡等了 10 秒才輪到它
        worker = threading.Thread(target=self.server.handle_conversation, args=(a, session))
        worker.start()
        b.settimeout(2)
        self.assertEqual(b.recv(100), b'')            # 馬上被斷線
        worker.join(timeout=2)


class TestWarningCleanup(ServerTestCase):

    def test_old_warning_keys_are_pruned_every_minute(self):
        """就算舊紀錄不多，過了一分鐘也會清掉（不是等到 1000 筆才清）。"""
        old = time.monotonic() - 3600
        with self.server.conn_lock:
            for n in range(10):
                self.server.last_warning['reject-10.0.0.{}'.format(n)] = old
            self.server.next_warning_prune = 0          # 假裝已經過了一分鐘
        self.server.warn_once('test', '測試')
        self.assertEqual(list(self.server.last_warning), ['test'])

    def test_old_warning_keys_are_pruned(self):
        old = time.monotonic() - 3600
        with self.server.conn_lock:
            for n in range(1500):
                self.server.last_warning['reject-10.0.{}.{}'.format(n // 250, n % 250)] = old
            self.server.next_warning_prune = 0          # 假裝已經過了一分鐘
        self.server.warn_once('test', '測試')
        self.assertLess(len(self.server.last_warning), 10)



# ---------------- 第 8 批：Codex 第三輪（關閉流程） ----------------

class TestWakeUpWithoutSocketTricks(ServerTestCase):
    """Windows 上從別的執行緒叫不醒正在等訊息的連線；改成每 0.5 秒自己醒來檢查。

    這裡完全不碰 socket，只設定旗標，模擬「叫不醒」的情況。
    """

    def test_kicked_connection_ends_by_itself(self):
        self.connect_customer(3)
        session = self.server.list_connections()[0]
        with self.server.conn_lock:
            self.server.connections[session['id']]['session']['kicked'] = True
        self.wait_until(lambda: self.server.list_connections() == [], timeout=2)

    def test_shutdown_is_quick_with_idle_connections(self):
        self.connect_customer(3)
        self.connect_staff('chef')
        start = time.monotonic()
        self.assertTrue(self.server.shutdown(timeout=5))
        self.assertLess(time.monotonic() - start, 2.5)
        self.assertEqual(self.server.alive_workers(), 0)


class TestShutdownWithBusyWork(ServerTestCase):

    def test_reply_of_order_in_progress_still_arrives(self):
        """關閉時正在處理的訂單：不切斷連線，顧客照樣收到「成功」的回覆。"""
        conn = self.connect_customer(3)
        slow_down(self.server, 'ORDER', 0.5)
        results = []
        worker = threading.Thread(target=lambda: results.append(
            conn.request('ORDER', items=[{'id': 1, 'qty': 1}])))
        worker.start()
        time.sleep(0.15)
        self.assertTrue(self.server.shutdown(timeout=5))
        worker.join(timeout=3)
        self.assertTrue(results and results[0]['ok'], results)

    def test_stuck_operation_makes_shutdown_report_failure(self):
        """操作卡住超過期限：shutdown 回報失敗，呼叫的人就知道不能放開資料夾鎖。"""
        conn = self.connect_customer(3)
        slow_down(self.server, 'ORDER', 1.5)
        worker = threading.Thread(target=lambda: conn.request('ORDER', items=[{'id': 1, 'qty': 1}]))
        worker.start()
        time.sleep(0.15)
        self.assertFalse(self.server.shutdown(timeout=0.3))
        worker.join(timeout=3)
        self.assertTrue(self.server.shutdown(timeout=3))    # 做完之後就可以了


if __name__ == '__main__':
    unittest.main()
