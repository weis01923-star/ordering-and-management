"""
步驟 2 自動測試：顧客報桌號、點餐、查訂單、訂單存檔。

執行方式（在專案資料夾）：
    python -m unittest discover -s tests -v
"""

import json
import os
import threading
import unittest

from helpers import ServerTestCase

from protocol import PENDING
from server import OrderServer


class TestHello(ServerTestCase):

    def test_valid_table(self):
        reply = self.connect().request('HELLO', role='customer', table=3)
        self.assertEqual(reply, {'ok': True, 'role': 'customer', 'table': 3})

    def test_invalid_tables_are_rejected(self):
        conn = self.connect()
        for bad in (0, 21, -1, '3', 3.5, True, None):
            reply = conn.request('HELLO', role='customer', table=bad)
            self.assertFalse(reply['ok'], '桌號 {!r} 應該被拒絕'.format(bad))

    def test_unknown_role_is_rejected(self):
        reply = self.connect().request('HELLO', role='boss', table=3)
        self.assertFalse(reply['ok'])

    def test_must_hello_before_ordering(self):
        conn = self.connect()
        self.assertFalse(conn.request('ORDER', items=[{'id': 1, 'qty': 1}])['ok'])
        self.assertFalse(conn.request('MY_ORDERS')['ok'])


class TestOrder(ServerTestCase):

    def test_place_order(self):
        conn = self.connect_customer(3)
        reply = conn.request('ORDER', items=[{'id': 1, 'qty': 2}, {'id': 5, 'qty': 1}])
        self.assertTrue(reply['ok'], reply)
        order = reply['order']
        self.assertEqual(order['id'], 1)
        self.assertEqual(order['table'], 3)
        self.assertEqual(order['status'], PENDING)
        self.assertEqual(order['total'], 120 * 2 + 25)
        self.assertEqual([item['name'] for item in order['items']], ['牛肉麵', '紅茶'])

    def test_bad_orders_are_rejected(self):
        conn = self.connect_customer(3)
        bad_orders = [
            [],                                        # 空的
            'abc',                                     # 不是清單
            [{'id': 99, 'qty': 1}],                    # 沒有這道菜
            [{'id': 1, 'qty': 0}],                     # 數量太少
            [{'id': 1, 'qty': 21}],                    # 數量太多
            [{'id': 1, 'qty': '2'}],                   # 數量不是數字
            [{'id': 1, 'qty': True}],                  # 數量是 True
            [{'id': 1, 'qty': 1}, {'id': 1, 'qty': 1}],  # 同一道菜重複
            ['牛肉麵'],                                 # 品項格式錯誤
        ]
        for items in bad_orders:
            reply = conn.request('ORDER', items=items)
            self.assertFalse(reply['ok'], '{!r} 應該被拒絕'.format(items))
        # 被拒絕的訂單都不能留下紀錄
        self.assertEqual(conn.request('MY_ORDERS')['orders'], [])

    def test_order_ids_keep_increasing(self):
        a = self.connect_customer(1)
        b = self.connect_customer(2)
        ids = [a.request('ORDER', items=[{'id': 1, 'qty': 1}])['order']['id'],
               b.request('ORDER', items=[{'id': 2, 'qty': 1}])['order']['id'],
               a.request('ORDER', items=[{'id': 3, 'qty': 1}])['order']['id']]
        self.assertEqual(ids, [1, 2, 3])

    def test_price_is_fixed_when_ordering(self):
        conn = self.connect_customer(3)
        conn.request('ORDER', items=[{'id': 1, 'qty': 1}])
        with self.server.lock:
            self.server.menu[0]['price'] = 999   # 之後菜單漲價
        order = conn.request('MY_ORDERS')['orders'][0]
        self.assertEqual(order['total'], 120)   # 舊訂單金額不變

    def test_many_customers_order_at_the_same_time(self):
        results = []

        def customer(table):
            conn = self.connect_customer(table)
            results.append(conn.request('ORDER', items=[{'id': 1, 'qty': 1}]))

        threads = [threading.Thread(target=customer, args=(t,)) for t in range(1, 11)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        ids = sorted(reply['order']['id'] for reply in results)
        self.assertEqual(ids, list(range(1, 11)))   # 編號不重複、不跳號


class TestMyOrders(ServerTestCase):

    def test_only_see_own_table(self):
        a = self.connect_customer(1)
        b = self.connect_customer(2)
        a.request('ORDER', items=[{'id': 1, 'qty': 1}])
        b.request('ORDER', items=[{'id': 2, 'qty': 1}])
        a_orders = a.request('MY_ORDERS')['orders']
        self.assertEqual(len(a_orders), 1)
        self.assertEqual(a_orders[0]['table'], 1)

    def test_no_orders_yet(self):
        self.assertEqual(self.connect_customer(5).request('MY_ORDERS'),
                         {'ok': True, 'orders': []})


class TestPersistence(ServerTestCase):

    def test_orders_survive_server_restart(self):
        conn = self.connect_customer(3)
        conn.request('ORDER', items=[{'id': 1, 'qty': 2}])
        conn.request('ORDER', items=[{'id': 4, 'qty': 1}])

        restarted = OrderServer(data_dir=self.tmp)   # 模擬伺服器重開
        self.assertEqual(len(restarted.order_data['orders']), 2)
        self.assertEqual(restarted.order_data['next_id'], 3)   # 編號接著往下

    def test_orders_file_is_readable_json(self):
        self.connect_customer(3).request('ORDER', items=[{'id': 1, 'qty': 1}])
        with open(os.path.join(self.tmp, 'orders.json'), encoding='utf-8') as f:
            text = f.read()
        self.assertIn('牛肉麵', text)   # 中文直接看得懂，不是 羊 這種
        self.assertEqual(json.loads(text)['orders'][0]['table'], 3)

    def test_broken_orders_file_stops_server(self):
        with open(os.path.join(self.tmp, 'orders.json'), 'w', encoding='utf-8') as f:
            f.write('{壞掉的檔案')
        with self.assertRaises(ValueError):
            OrderServer(data_dir=self.tmp)


class TestCustomerProgram(ServerTestCase):
    """實際執行 customer_client.py，模擬使用者打字。"""

    def test_full_order_flow(self):
        keys = '\n'.join([
            '3',          # 桌號
            '2',          # 點餐
            '1', '2',     # 牛肉麵 2 份
            '5', '1',     # 紅茶 1 份
            '0',          # 結束選菜
            'y',          # 確定送出
            '3',          # 查我的訂單
            '0',          # 離開
        ]) + '\n'
        output = self.run_client('customer_client.py', keys)
        self.assertIn('總金額：265 元', output)
        self.assertIn('點餐成功！訂單編號 #1', output)
        self.assertIn('牛肉麵 x2、紅茶 x1', output)
        self.assertIn('待製作', output)

    def test_wrong_inputs_are_asked_again(self):
        keys = '\n'.join([
            'abc', '25', '3',     # 桌號：文字、超出範圍，第三次才對
            '2',
            '99',                 # 沒有這道菜
            '1', '0', '30', '1',  # 數量 0、30 都不行，第三次才對
            '0', 'y', '0',
        ]) + '\n'
        output = self.run_client('customer_client.py', keys)
        self.assertIn('請輸入數字', output)
        self.assertIn('請輸入 1–20 之間的數字', output)
        self.assertIn('菜單上沒有編號 99 的菜', output)
        self.assertIn('點餐成功', output)

    def test_answer_no_does_not_send(self):
        keys = '3\n2\n1\n1\n0\nn\n0\n'
        output = self.run_client('customer_client.py', keys)
        self.assertIn('已放棄這次點餐', output)
        self.assertEqual(self.server.order_data['orders'], [])


if __name__ == '__main__':
    unittest.main()
