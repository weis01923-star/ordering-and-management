"""
點餐與管理系統 — 櫃檯端

用法：
    python counter_client.py 127.0.0.1          連到這台電腦上的伺服器
    python counter_client.py 192.168.x.x        連到其他電腦上的伺服器

功能：密碼登入、看所有訂單、結帳、作廢（顧客點錯時）、刪除（隱藏）自己畫面上的訂單、自動刷新。
只有「已結帳」或「已作廢」的訂單能刪除；刪除只影響自己的畫面，伺服器的紀錄會保留。
"""

import sys
import time

import zen_utils
from client_base import (CannotConnect, ConnectionLost, ServerConnection, ask_order_id,
                         ask_yes_no, change_request, fetch_orders, print_orders,
                         remind_ctrl_c, staff_login, watch)
from protocol import COUNTER, DONE, PENDING, describe_items

OPTIONS = """
============ 櫃檯 ============
  {summary}
------------------------------
  1. 看訂單
  2. 結帳
  3. 作廢（顧客點錯時）
  4. 刪除（從我的畫面移除）
  5. 自動刷新
  0. 離開
=============================="""


def summary(reply):
    orders = reply['orders']
    pending = sum(1 for o in orders if o['status'] == PENDING)
    done = sum(1 for o in orders if o['status'] == DONE)
    return '待製作 {} 張、已完成待結帳 {} 張；今日已收 {} 元'.format(
        pending, done, reply['paid_total'])


def show_result(reply, success_text):
    """印出結帳或作廢的結果；整桌結清時多提醒一行。"""
    if not reply.get('ok'):
        print('失敗：{}'.format(reply.get('error')))
        return
    print(success_text)
    if reply.get('table_settled'):
        print('{} 號桌這一輪已全部結清（顧客端下一次操作時會自動登出）'.format(
            reply['order']['table']))


class CounterScreen:

    def __init__(self, conn):
        self.conn = conn
        self.last_snapshot = None

    def show_orders(self):
        reply = fetch_orders(self.conn)
        if reply is None:
            return
        print()
        if reply['orders']:
            print_orders(reply['orders'], show_total=True)
        else:
            print('目前沒有訂單')

    def find(self, order_id):
        """從目前的訂單清單找這張單，用來在確認時顯示內容。"""
        reply = fetch_orders(self.conn)
        if reply is None:
            return None
        for order in reply['orders']:
            if order['id'] == order_id:
                return order
        return None

    def pay(self):
        order_id = ask_order_id('要結帳的訂單編號（0 = 取消）> ')
        if order_id == 0:
            return
        order = self.find(order_id)
        if order is None:
            print('找不到訂單 #{}（可能不存在、已從畫面刪除，或剛才查詢失敗），沒有結帳'.format(order_id))
            return
        print('訂單 #{}（{} 號桌）：{}，共 {} 元'.format(
            order_id, order['table'], describe_items(order['items']), order['total']))
        if not ask_yes_no('確定收款結帳？(y/n)> '):
            print('已取消')
            return
        change_request(self.conn, 'PAY', lambda reply: show_result(
            reply, '訂單 #{} 已結帳，收款 {} 元'.format(
                order_id, reply['order']['total']) if reply.get('ok') else ''), id=order_id)

    def void(self):
        order_id = ask_order_id('要作廢的訂單編號（0 = 取消）> ')
        if order_id == 0:
            return
        order = self.find(order_id)
        if order is None:
            print('找不到訂單 #{}（可能不存在、已從畫面刪除，或剛才查詢失敗），沒有作廢'.format(order_id))
            return
        print('訂單 #{}（{} 號桌）：{}，共 {} 元'.format(
            order_id, order['table'], describe_items(order['items']), order['total']))
        print('注意：作廢後不能復原（伺服器會保留紀錄）。')
        if not ask_yes_no('確定作廢？(y/n)> '):
            print('已取消')
            return
        change_request(self.conn, 'VOID', lambda reply: show_result(
            reply, '訂單 #{} 已作廢'.format(order_id)), id=order_id)

    def hide(self):
        order_id = ask_order_id('要從畫面刪除的訂單編號（0 = 取消）> ')
        if order_id == 0:
            return
        change_request(self.conn, 'HIDE', lambda reply: print(
            '已從你的畫面刪除訂單 #{}（伺服器紀錄仍保留）'.format(order_id)
            if reply.get('ok') else '失敗：{}'.format(reply.get('error'))), id=order_id)

    def refresh(self):
        """自動刷新的每一輪：畫面有變化才重新印。"""
        reply = fetch_orders(self.conn)
        if reply is None:
            return
        # 今日營收也一起比對：過了午夜歸零時，畫面也要跟著更新
        snapshot = ([(o['id'], o['status']) for o in reply['orders']], reply['paid_total'])
        if snapshot == self.last_snapshot:
            return
        self.last_snapshot = snapshot
        print('\n[{}] {}'.format(time.strftime('%H:%M:%S'), summary(reply)))
        if reply['orders']:
            print_orders(reply['orders'], show_total=True)

    def run(self):
        while True:
            try:
                reply = fetch_orders(self.conn)
                print(OPTIONS.format(summary=summary(reply) if reply else '（無法取得訂單）'))
                choice = input('請選擇> ').strip()
                if choice == '1':
                    self.show_orders()
                elif choice == '2':
                    self.pay()
                elif choice == '3':
                    self.void()
                elif choice == '4':
                    self.hide()
                elif choice == '5':
                    self.last_snapshot = None
                    watch(self.refresh)
                elif choice == '0':
                    return
                else:
                    print('沒有這個選項，請重新輸入')
                remind_ctrl_c(self.conn)
            except KeyboardInterrupt:
                # 在選單或操作途中按 Ctrl+C：取消目前的動作，不會直接關掉程式
                print('\n（已取消。要離開請選 0）')


def main():
    """執行櫃檯端。連不上伺服器時回傳 1（給作業系統的結束碼）。"""
    address = zen_utils.parse_command_line('點餐與管理系統 — 櫃檯端')
    conn = ServerConnection(address, connect=False)    # 打完密碼才連線（見 hello()）
    try:
        staff_login(conn, COUNTER)
        CounterScreen(conn).run()
    except CannotConnect as e:
        print(e)
        return 1
    except ConnectionLost as e:
        print(e)
    except (EOFError, KeyboardInterrupt):
        print()
    finally:
        conn.close()
        print('已離開')
    return 0


if __name__ == '__main__':
    sys.exit(main())
