"""
步驟 3、4 自動測試：廚師端、櫃檯端（登入、看訂單、完成、結帳、作廢、刪除）。

執行方式（在專案資料夾）：
    python -m unittest discover -s tests -v
"""

import unittest

from helpers import ServerTestCase

from client_base import CheckedOut
from protocol import DONE, PAID, PENDING, VOID
from server import OrderServer


class TestStaffLogin(ServerTestCase):

    def test_correct_passwords(self):
        self.connect_staff('chef')
        self.connect_staff('counter')

    def test_wrong_password(self):
        reply = self.connect().request('HELLO', role='chef', password='guess')
        self.assertFalse(reply['ok'])
        self.assertIn('密碼錯誤', reply['error'])

    def test_chef_password_does_not_work_for_counter(self):
        reply = self.connect().request('HELLO', role='counter', password='chef123')
        self.assertFalse(reply['ok'])

    def test_missing_password(self):
        self.assertFalse(self.connect().request('HELLO', role='chef')['ok'])

    def test_roles_cannot_use_each_others_commands(self):
        order_id = self.place_order()
        customer = self.connect_customer(3)
        chef = self.connect_staff('chef')
        counter = self.connect_staff('counter')
        self.assertFalse(customer.request('LIST_ORDERS')['ok'])
        self.assertFalse(customer.request('MARK_DONE', id=order_id)['ok'])
        self.assertFalse(chef.request('PAY', id=order_id)['ok'])
        self.assertFalse(chef.request('VOID', id=order_id)['ok'])
        self.assertFalse(chef.request('ORDER', items=[{'id': 1, 'qty': 1}])['ok'])
        self.assertFalse(counter.request('MARK_DONE', id=order_id)['ok'])


class TestOrderFlow(ServerTestCase):

    def test_full_flow(self):
        """顧客點餐 → 廚師完成 → 櫃檯結帳。結帳前三方都看得到最新狀態；
        結帳後這桌全部結清，顧客被登出（結帳後就不能再用）。"""
        customer = self.connect_customer(3)
        order_id = customer.request('ORDER', items=[{'id': 1, 'qty': 2}])['order']['id']
        chef = self.connect_staff('chef')
        counter = self.connect_staff('counter')

        self.assertEqual(chef.request('LIST_ORDERS')['orders'][0]['status'], PENDING)
        self.assertEqual(chef.request('MARK_DONE', id=order_id)['order']['status'], DONE)
        self.assertEqual(customer.request('MY_ORDERS')['orders'][0]['status'], DONE)

        reply = counter.request('PAY', id=order_id)
        self.assertEqual(reply['order']['status'], PAID)
        self.assertTrue(reply['table_settled'])
        self.assertEqual(counter.request('LIST_ORDERS')['paid_total'], 240)
        self.assertEqual(counter.request('LIST_ORDERS')['orders'][0]['status'], PAID)
        with self.assertRaises(CheckedOut):
            customer.request('MY_ORDERS')

    def test_cannot_skip_steps(self):
        order_id = self.place_order()
        chef = self.connect_staff('chef')
        counter = self.connect_staff('counter')
        self.assertFalse(counter.request('PAY', id=order_id)['ok'])        # 還沒做好不能結帳
        chef.request('MARK_DONE', id=order_id)
        self.assertFalse(chef.request('MARK_DONE', id=order_id)['ok'])     # 不能完成兩次
        counter.request('PAY', id=order_id)
        self.assertFalse(counter.request('PAY', id=order_id)['ok'])        # 不能結帳兩次
        self.assertFalse(counter.request('VOID', id=order_id)['ok'])       # 結帳後不能作廢

    def test_void_pending_and_done_orders(self):
        first = self.place_order()
        second = self.place_order()
        self.connect_staff('chef').request('MARK_DONE', id=second)
        counter = self.connect_staff('counter')
        self.assertEqual(counter.request('VOID', id=first)['order']['status'], VOID)
        self.assertEqual(counter.request('VOID', id=second)['order']['status'], VOID)
        # 作廢的訂單廚師不能再完成
        self.assertFalse(self.connect_staff('chef').request('MARK_DONE', id=first)['ok'])

    def test_unknown_order_id(self):
        chef = self.connect_staff('chef')
        for bad in (999, 'abc', None):
            self.assertFalse(chef.request('MARK_DONE', id=bad)['ok'])


class TestHide(ServerTestCase):

    def test_chef_cannot_hide_pending(self):
        order_id = self.place_order()
        reply = self.connect_staff('chef').request('HIDE', id=order_id)
        self.assertFalse(reply['ok'])
        self.assertIn('還沒處理完', reply['error'])

    def test_counter_cannot_hide_until_paid_or_void(self):
        order_id = self.place_order()
        counter = self.connect_staff('counter')
        self.assertFalse(counter.request('HIDE', id=order_id)['ok'])   # 待製作
        self.connect_staff('chef').request('MARK_DONE', id=order_id)
        self.assertFalse(counter.request('HIDE', id=order_id)['ok'])   # 已完成但還沒結帳
        counter.request('PAY', id=order_id)
        self.assertTrue(counter.request('HIDE', id=order_id)['ok'])    # 已結帳才可以

    def test_hide_only_affects_that_role(self):
        order_id = self.place_order()
        chef = self.connect_staff('chef')
        counter = self.connect_staff('counter')
        chef.request('MARK_DONE', id=order_id)
        self.assertTrue(chef.request('HIDE', id=order_id)['ok'])

        self.assertEqual(chef.request('LIST_ORDERS')['orders'], [])           # 廚師看不到了
        self.assertEqual(len(counter.request('LIST_ORDERS')['orders']), 1)    # 櫃檯還看得到
        self.assertEqual(len(self.connect_customer(3).request('MY_ORDERS')['orders']), 1)
        # 伺服器的紀錄還在
        self.assertEqual(len(self.server.orders_snapshot()['orders']), 1)

    def test_hidden_stays_hidden_after_reconnect_and_restart(self):
        order_id = self.place_order()
        chef = self.connect_staff('chef')
        chef.request('MARK_DONE', id=order_id)
        chef.request('HIDE', id=order_id)
        self.assertEqual(self.connect_staff('chef').request('LIST_ORDERS')['orders'], [])
        restarted = OrderServer(data_dir=self.tmp)
        self.assertIn(order_id, restarted.order_data['hidden']['chef'])

    def test_cannot_hide_twice(self):
        order_id = self.place_order()
        chef = self.connect_staff('chef')
        chef.request('MARK_DONE', id=order_id)
        chef.request('HIDE', id=order_id)
        self.assertFalse(chef.request('HIDE', id=order_id)['ok'])

    def test_paid_total_counts_hidden_orders(self):
        order_id = self.place_order()
        self.connect_staff('chef').request('MARK_DONE', id=order_id)
        counter = self.connect_staff('counter')
        counter.request('PAY', id=order_id)
        counter.request('HIDE', id=order_id)
        self.assertEqual(counter.request('LIST_ORDERS')['paid_total'], 120)


class TestStaffPrograms(ServerTestCase):
    """實際執行廚師端、櫃檯端程式，模擬使用者打字。"""

    def test_chef_program(self):
        order_id = self.place_order(table=7, items=[{'id': 2, 'qty': 1}])
        keys = '\n'.join([
            'wrong',          # 密碼打錯
            'chef123',        # 再打對
            '1',              # 看訂單
            '3', str(order_id),   # 試著刪除還沒做的 → 應該被拒絕
            '2', str(order_id),   # 標記完成
            '3', str(order_id),   # 刪除
            '0',
        ]) + '\n'
        output = self.run_client('chef_client.py', keys)
        self.assertIn('登入失敗：密碼錯誤', output)
        self.assertIn('登入成功', output)
        self.assertIn('待製作 1 張', output)
        self.assertIn('炒飯 x1', output)
        self.assertIn('還沒處理完不能刪除', output)
        self.assertIn('已標記完成', output)
        self.assertIn('已從你的畫面刪除訂單 #{}'.format(order_id), output)
        self.assertIn('待製作 0 張', output)

    def test_counter_program(self):
        paid_id = self.place_order(table=2, items=[{'id': 1, 'qty': 2}])
        void_id = self.place_order(table=4, items=[{'id': 5, 'qty': 1}])
        self.connect_staff('chef').request('MARK_DONE', id=paid_id)
        keys = '\n'.join([
            'counter123',
            '1',                      # 看訂單
            '2', str(paid_id), 'y',   # 結帳
            '3', str(void_id), 'y',   # 作廢
            '4', str(paid_id),        # 刪除已結帳的
            '0',
        ]) + '\n'
        output = self.run_client('counter_client.py', keys)
        self.assertIn('登入成功', output)
        self.assertIn('共 240 元', output)
        self.assertIn('已結帳，收款 240 元', output)
        self.assertIn('已作廢', output)
        self.assertIn('已從你的畫面刪除訂單 #{}'.format(paid_id), output)
        self.assertIn('今日已收 240 元', output)

    def test_customer_sees_status_changes(self):
        order_id = self.place_order(table=3)
        self.connect_staff('chef').request('MARK_DONE', id=order_id)
        output = self.run_client('customer_client.py', '3\n3\n0\n')
        self.assertIn('已完成', output)


if __name__ == '__main__':
    unittest.main()
