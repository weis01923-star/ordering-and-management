"""
產生展示用的測試訂單：模擬三桌顧客各點一張單（都是「待製作」）。

用法（伺服器要先開著）：
    python tools/seed_demo.py 127.0.0.1
    python tools/seed_demo.py 127.0.0.1 -p 1060

想從空白開始展示：先關掉伺服器，把 data/orders.json 改名備份（或刪除），再重開伺服器。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import zen_utils  # noqa: E402
from client_base import ConnectionLost, ServerConnection  # noqa: E402
from protocol import describe_items  # noqa: E402

# (桌號, [(菜品編號, 數量), ...])
DEMO_ORDERS = [
    (1, [(1, 1), (5, 1)]),      # 牛肉麵 1、紅茶 1
    (2, [(2, 2)]),              # 炒飯 2
    (6, [(3, 1), (4, 1)]),      # 水餃 1、酸辣湯 1
]


def main():
    address = zen_utils.parse_command_line('產生展示用的測試訂單')
    try:
        for table, items in DEMO_ORDERS:
            conn = ServerConnection(address, connect=False)    # hello() 報到時才連線
            try:
                reply = conn.hello(role='customer', table=table)
                if reply.get('ok'):
                    reply = conn.request('ORDER', items=[{'id': i, 'qty': q} for i, q in items])
            finally:
                conn.close()
            if reply.get('ok'):
                order = reply['order']
                print('{} 號桌下單 #{}：{}，共 {} 元'.format(
                    table, order['id'], describe_items(order['items']), order['total']))
            else:
                print('{} 號桌下單失敗：{}'.format(table, reply.get('error')))
    except ConnectionLost as e:          # 包含連不上伺服器（訊息裡有該檢查的項目）
        print(e)


if __name__ == '__main__':
    main()
