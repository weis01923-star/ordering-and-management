"""
結帳後登出、每組客人只看得到自己這一輪的訂單。

「一輪」= 一組客人從這桌第一次點餐開始，到全部結清為止。
全部結清 = 這一輪沒有待製作、待結帳的訂單，而且至少結帳過一張。

執行方式（在專案資料夾）：
    python -m unittest discover -s tests -v
"""

import json
import os
import subprocess
import sys
import time
import unittest

from helpers import ROOT, ServerTestCase

from client_base import CheckedOut  # noqa: E402
from protocol import MessageReader, encode_message  # noqa: E402
from server import OrderServer, load_orders  # noqa: E402


class CheckoutTestCase(ServerTestCase):

    def order(self, conn, dish_id=1, qty=1):
        reply = conn.request('ORDER', items=[{'id': dish_id, 'qty': qty}])
        self.assertTrue(reply['ok'], reply)
        return reply['order']['id']

    def finish(self, order_id):
        """廚師做好、櫃檯結帳，回傳結帳的回覆。"""
        self.assertTrue(self.connect_staff('chef').request('MARK_DONE', id=order_id)['ok'])
        reply = self.connect_staff('counter').request('PAY', id=order_id)
        self.assertTrue(reply['ok'], reply)
        return reply

    def my_order_ids(self, conn):
        reply = conn.request('MY_ORDERS')
        self.assertTrue(reply['ok'], reply)
        return [order['id'] for order in reply['orders']]

    def assert_checked_out(self, conn, cmd='MY_ORDERS', **fields):
        with self.assertRaises(CheckedOut) as caught:
            conn.request(cmd, **fields)
        self.assertIn('已經結帳', str(caught.exception))


class TestCheckout(CheckoutTestCase):

    def test_paying_last_order_logs_out_customer(self):
        guest = self.connect_customer(3)
        order_id = self.order(guest)
        self.assertTrue(self.finish(order_id)['table_settled'])
        self.assert_checked_out(guest)

    def test_menu_is_refused_after_checkout(self):
        guest = self.connect_customer(3)
        self.finish(self.order(guest))
        self.assert_checked_out(guest, 'MENU')

    def test_cannot_order_after_checkout(self):
        guest = self.connect_customer(3)
        self.finish(self.order(guest))
        before = len(self.server.orders_snapshot()['orders'])
        self.assert_checked_out(guest, 'ORDER', items=[{'id': 2, 'qty': 1}])
        self.assertEqual(len(self.server.orders_snapshot()['orders']), before)

    def test_server_closes_connection_after_checkout_reply(self):
        """用最原始的 socket 檢查：回覆「已結帳」之後，是伺服器主動關掉連線。"""
        sock = self.raw_socket()
        reader = MessageReader(sock)

        def ask(message):
            sock.sendall(encode_message(message))
            return reader.read_message()
        ask({'cmd': 'HELLO', 'role': 'customer', 'table': 3})
        self.finish(ask({'cmd': 'ORDER', 'items': [{'id': 1, 'qty': 1}]})['order']['id'])
        self.assertTrue(ask({'cmd': 'MY_ORDERS'})['checked_out'])
        sock.settimeout(3)
        self.assertEqual(sock.recv(100), b'')        # 伺服器那邊已經關閉

    def test_partial_payment_keeps_customer(self):
        guest = self.connect_customer(3)
        first, second = self.order(guest), self.order(guest, 2)
        self.assertFalse(self.finish(first)['table_settled'])
        self.assertEqual(self.my_order_ids(guest), [first, second])

    def test_pay_then_void_last_logs_out(self):
        guest = self.connect_customer(3)
        first, second = self.order(guest), self.order(guest, 2)
        self.finish(first)
        reply = self.connect_staff('counter').request('VOID', id=second)
        self.assertTrue(reply['ok'], reply)
        self.assertTrue(reply['table_settled'])
        self.assert_checked_out(guest)

    def test_void_only_keeps_customer_and_hides_voided(self):
        """只是點錯被作廢：不登出、可以重點；作廢的那張不再出現（下一組也看不到）。"""
        guest = self.connect_customer(3)
        wrong = self.order(guest)
        reply = self.connect_staff('counter').request('VOID', id=wrong)
        self.assertFalse(reply['table_settled'])
        self.assertEqual(self.my_order_ids(guest), [])
        again = self.order(guest, 2)
        self.assertEqual(self.my_order_ids(guest), [again])
        self.assertEqual(self.my_order_ids(self.connect_customer(3)), [again])

    def test_next_guest_sees_nothing_from_previous_guest(self):
        first_guest = self.connect_customer(3)
        old = self.order(first_guest)
        self.finish(old)
        next_guest = self.connect_customer(3)
        self.assertEqual(self.my_order_ids(next_guest), [])
        new = self.order(next_guest, 2)
        self.assertEqual(self.my_order_ids(next_guest), [new])

    def test_reopening_program_sees_own_unpaid_orders(self):
        guest = self.connect_customer(3)
        order_id = self.order(guest)
        guest.close()
        self.assertEqual(self.my_order_ids(self.connect_customer(3)), [order_id])

    def test_second_device_at_same_table_shares_round(self):
        phone_a, phone_b = self.connect_customer(3), self.connect_customer(3)
        order_id = self.order(phone_a)
        self.assertEqual(self.my_order_ids(phone_b), [order_id])
        self.finish(order_id)
        self.assert_checked_out(phone_a)
        self.assert_checked_out(phone_b)

    def test_idle_device_at_same_table_is_logged_out(self):
        """同桌另一台手機登入後都沒操作，這桌結帳後它也要被登出。"""
        idle, active = self.connect_customer(3), self.connect_customer(3)
        self.finish(self.order(active))
        self.assert_checked_out(idle, 'ORDER', items=[{'id': 2, 'qty': 1}])
        self.assertEqual(len(self.server.orders_snapshot()['orders']), 1)    # 沒有多出訂單

    def test_device_whose_round_was_voided_is_logged_out_after_payment(self):
        phone_a, phone_b = self.connect_customer(3), self.connect_customer(3)
        self.connect_staff('counter').request('VOID', id=self.order(phone_a))   # 只有作廢
        self.finish(self.order(phone_b))                                       # 之後結帳
        self.assert_checked_out(phone_a)

    def test_other_tables_are_not_affected(self):
        table3, table5 = self.connect_customer(3), self.connect_customer(5)
        mine = self.order(table5, 2)
        self.finish(self.order(table3))
        self.assertEqual(self.my_order_ids(table5), [mine])

    def test_staff_still_see_every_order(self):
        guest = self.connect_customer(3)
        order_id = self.order(guest)
        self.finish(order_id)
        self.order(self.connect_customer(3), 2)
        orders = self.connect_staff('counter').request('LIST_ORDERS')['orders']
        self.assertEqual(len(orders), 2)


class TestRoundsAreSaved(CheckoutTestCase):

    def session(self):
        return {'id': 99, 'address': ('127.0.0.1', 50000), 'role': None, 'table': None,
                'round': None, 'kicked': False}

    def test_unpaid_round_survives_restart(self):
        order_id = self.order(self.connect_customer(3))
        restarted = OrderServer(data_dir=self.tmp)
        session = self.session()
        self.assertTrue(restarted.dispatch({'cmd': 'HELLO', 'role': 'customer', 'table': 3},
                                           session)['ok'])
        reply = restarted.dispatch({'cmd': 'MY_ORDERS'}, session)
        self.assertEqual([order['id'] for order in reply['orders']], [order_id])

    def test_closed_round_stays_closed_after_restart(self):
        self.finish(self.order(self.connect_customer(3)))
        restarted = OrderServer(data_dir=self.tmp)
        session = self.session()
        restarted.dispatch({'cmd': 'HELLO', 'role': 'customer', 'table': 3}, session)
        self.assertEqual(restarted.dispatch({'cmd': 'MY_ORDERS'}, session)['orders'], [])


class TestOrderFile(unittest.TestCase):
    """orders.json 多了輪次的欄位：舊檔案要能讀，寫錯的要擋下來。"""

    def setUp(self):
        import tempfile
        import shutil
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, 'orders.json')

    def write(self, data):
        with open(self.path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)

    def order(self, order_id, status='PAID', **extra):
        order = {'id': order_id, 'table': 3, 'status': status, 'total': 120,
                 'items': [{'id': 1, 'name': '牛肉麵', 'price': 120, 'qty': 1}],
                 'created_at': '2026-12-04 10:00:00', 'done_at': '2026-12-04 10:10:00',
                 'paid_at': '2026-12-04 10:20:00'}
        order.update(extra)
        return order

    def test_old_file_without_rounds_loads(self):
        self.write({'next_id': 2, 'orders': [self.order(1)]})
        data = load_orders(self.path)
        self.assertEqual(data['table_rounds'], {})
        self.assertEqual(data['next_round'], 1)

    def test_next_round_defaults_after_existing_rounds(self):
        self.write({'next_id': 2, 'orders': [self.order(1, round=4)]})
        self.assertEqual(load_orders(self.path)['next_round'], 5)

    def test_finished_round_left_open_is_closed_on_load(self):
        """檔案被舊版程式改過時，「進行中」的輪次可能其實已經全部處理完：讀檔時當作已結束。"""
        self.write({'next_id': 3, 'next_round': 3, 'table_rounds': {'3': 1, '5': 2},
                    'orders': [self.order(1, round=1),
                               self.order(2, status='PENDING', round=2, table=5)]})
        self.assertEqual(load_orders(self.path)['table_rounds'], {'5': 2})

    def test_old_version_edits_do_not_reopen_previous_round(self):
        """新版寫的檔案被舊版改過：上一組已經結帳，下一組在舊版點的單沒有輪次。
        讀檔時要先結束舊的一輪，再替新訂單開新的一輪，下一組才看不到上一組。"""
        self.write({'next_id': 3, 'next_round': 6, 'table_rounds': {'3': 5},
                    'orders': [self.order(1, status='PAID', round=5),
                               self.order(2, status='PENDING')]})
        data = load_orders(self.path)
        self.assertEqual(data['table_rounds'], {'3': 6})
        self.assertEqual([o.get('round') for o in data['orders']], [5, 6])

    def test_bad_round_values_are_rejected(self):
        bad_files = [
            {'next_id': 2, 'orders': [self.order(1, round='x')]},
            {'next_id': 2, 'orders': [self.order(1, round=0)]},
            {'next_id': 2, 'orders': [self.order(1, round=3)], 'next_round': 3},
            {'next_id': 1, 'orders': [], 'next_round': 'a'},
            {'next_id': 1, 'orders': [], 'table_rounds': []},
            {'next_id': 1, 'orders': [], 'next_round': 5, 'table_rounds': {'99': 1}},
            {'next_id': 1, 'orders': [], 'next_round': 5, 'table_rounds': {'3': 5}},
            {'next_id': 1, 'orders': [], 'next_round': 5, 'table_rounds': {'three': 1}},
        ]
        for data in bad_files:
            with self.subTest(data=data):
                self.write(data)
                with self.assertRaises(ValueError):
                    load_orders(self.path)

    def test_old_unpaid_orders_join_a_round(self):
        """升級前還沒結帳的舊訂單：讀檔時歸到這桌進行中的一輪，顧客重開程式看得到。"""
        self.write({'next_id': 3, 'orders': [self.order(1, status='DONE'),
                                              self.order(2, status='PENDING')]})
        data = load_orders(self.path)
        self.assertEqual([o['round'] for o in data['orders']], [1, 1])
        self.assertEqual(data['table_rounds'], {'3': 1})
        self.assertEqual(data['next_round'], 2)

    def test_old_unpaid_order_joins_existing_open_round(self):
        self.write({'next_id': 3, 'next_round': 5, 'table_rounds': {'3': 4},
                    'orders': [self.order(1, status='PENDING', round=4),
                               self.order(2, status='DONE')]})
        data = load_orders(self.path)
        self.assertEqual(data['orders'][1]['round'], 4)
        self.assertEqual(data['next_round'], 5)

    def test_old_paid_orders_are_not_shown_to_customers(self):
        """升級前已經結帳的舊訂單沒有輪次：顧客查不到（廚師、櫃檯照樣看得到）。"""
        self.write({'next_id': 2, 'orders': [self.order(1, status='PAID')]})
        for name in ('menu.json', 'accounts.json'):
            with open(os.path.join(ROOT, 'tests', 'fixtures', name), encoding='utf-8') as src, \
                    open(os.path.join(self.tmp, name), 'w', encoding='utf-8') as dst:
                dst.write(src.read())
        server = OrderServer(data_dir=self.tmp)
        session = {'id': 1, 'address': ('127.0.0.1', 1), 'role': None, 'table': None,
                   'round': None, 'kicked': False}
        server.dispatch({'cmd': 'HELLO', 'role': 'customer', 'table': 3}, session)
        self.assertEqual(server.dispatch({'cmd': 'MY_ORDERS'}, session)['orders'], [])
        staff = {'id': 2, 'address': ('127.0.0.1', 2), 'role': 'counter', 'table': None,
                 'round': None, 'kicked': False}
        self.assertEqual(len(server.dispatch({'cmd': 'LIST_ORDERS'}, staff)['orders']), 1)


class TestPrograms(CheckoutTestCase):
    """實際執行客戶端程式。"""

    def test_customer_program_ends_after_checkout(self):
        env = dict(os.environ, PYTHONIOENCODING='utf-8')
        proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, 'customer_client.py'),
             '127.0.0.1', '-p', str(self.address[1])],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        self.addCleanup(proc.wait, 5)
        self.addCleanup(proc.kill)
        proc.stdin.write('3\n2\n1 1\n0\ny\n'.encode('utf-8'))       # 3 號桌點一碗牛肉麵
        proc.stdin.flush()
        self.wait_until(lambda: self.server.orders_snapshot()['orders'], timeout=10)
        self.finish(self.server.orders_snapshot()['orders'][0]['id'])
        out, _ = proc.communicate('3\n'.encode('utf-8'), timeout=15)   # 結帳後再查訂單
        output = out.decode('utf-8')
        self.assertEqual(proc.returncode, 0, output)
        self.assertNotIn('Traceback', output)
        self.assertIn('點餐成功', output)
        self.assertIn('這桌已經結帳完成', output)
        self.assertIn('已離開', output)

    def test_counter_program_says_table_is_settled(self):
        order_id = self.order(self.connect_customer(3))
        self.connect_staff('chef').request('MARK_DONE', id=order_id)
        output = self.run_client('counter_client.py',
                                 'counter123\n2\n{}\ny\n0\n'.format(order_id))
        self.assertIn('已結帳，收款 120 元', output)
        self.assertIn('3 號桌這一輪已全部結清', output)


if __name__ == '__main__':
    unittest.main()
