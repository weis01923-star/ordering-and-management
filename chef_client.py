"""
點餐與管理系統 — 廚師端

用法：
    python chef_client.py 127.0.0.1          連到這台電腦上的伺服器
    python chef_client.py 192.168.x.x        連到其他電腦上的伺服器

功能：密碼登入、看訂單、做好後標記「完成」、刪除（隱藏）自己畫面上的訂單、自動刷新。
還沒做的訂單（待製作）不能刪除；刪除只影響自己的畫面，伺服器的紀錄會保留。
"""

import sys
import time

import zen_utils
from client_base import (CannotConnect, ConnectionLost, ServerConnection, ask_order_id,
                         change_request, fetch_orders, print_orders, remind_ctrl_c,
                         staff_login, watch)
from protocol import CHEF, DONE, PENDING, VOID

OPTIONS = """
============ 廚師 ============
  {summary}
------------------------------
  1. 看訂單
  2. 標記完成
  3. 刪除（從我的畫面移除）
  4. 自動刷新（新訂單自動出現）
  0. 離開
=============================="""


class ChefScreen:

    def __init__(self, conn):
        self.conn = conn
        self.seen = set()          # 已經看過的待製作訂單
        self.last_snapshot = None  # 自動刷新時，上一次畫面的內容
        self.from_watch = False    # 是不是從自動刷新按 Ctrl+C 出來的
        self.waiting = set()       # 上一次自動刷新時，還在排隊（待製作）的訂單

    def summary(self, orders):
        pending = [o for o in orders if o['status'] == PENDING]
        new = [o for o in pending if o['id'] not in self.seen]
        text = '待製作 {} 張'.format(len(pending))
        if new:
            text += '（其中 {} 張是新的）'.format(len(new))
        return text

    def show_orders(self):
        reply = fetch_orders(self.conn)
        if reply is None:
            return
        orders = reply['orders']
        print()
        if not orders:
            print('目前沒有訂單')
            return
        new_ids = {o['id'] for o in orders if o['status'] == PENDING} - self.seen
        print_orders(orders, show_total=False, new_ids=new_ids)
        self.seen |= new_ids
        voided = [o for o in orders if o['status'] == VOID]
        if voided:
            print('提醒：已作廢的訂單不用做，確認後可以刪除。')

    def mark_done(self):
        """標記完成；成功回傳 True（取消或失敗回傳 False）。"""
        order_id = ask_order_id('做好的訂單編號（0 = 取消）> ')
        if order_id == 0:
            return False
        reply = change_request(self.conn, 'MARK_DONE', lambda reply: print(
            '訂單 #{}（{} 號桌）已標記完成'.format(order_id, reply['order']['table'])
            if reply.get('ok') else '失敗：{}'.format(reply.get('error'))), id=order_id)
        return bool(reply.get('ok'))

    def hide(self):
        """從自己的畫面刪除；成功回傳 True（取消或失敗回傳 False）。"""
        order_id = ask_order_id('要從畫面刪除的訂單編號（0 = 取消）> ')
        if order_id == 0:
            return False
        reply = change_request(self.conn, 'HIDE', lambda reply: print(
            '已從你的畫面刪除訂單 #{}（伺服器紀錄仍保留）'.format(order_id)
            if reply.get('ok') else '失敗：{}'.format(reply.get('error'))), id=order_id)
        return bool(reply.get('ok'))

    def start_watch(self):
        """開始自動刷新。自動刷新只有按 Ctrl+C 才會停，所以停下來就代表
        廚師是「從自動刷新出來做事」，做完要自動回去。"""
        self.last_snapshot = None
        watch(self.refresh)
        self.from_watch = True

    def refresh(self):
        """自動刷新的每一輪：畫面有變化才重新印。

        只列出待製作的訂單，最早點的排最上面（像排隊一樣），訂單再多也看得到先做哪張；
        其他狀態只顯示張數（選 1 看訂單可以看全部）。
        """
        reply = fetch_orders(self.conn)
        if reply is None:
            return
        orders = reply['orders']
        snapshot = [(o['id'], o['status']) for o in orders]
        if snapshot == self.last_snapshot:
            return
        self.last_snapshot = snapshot
        queue = sorted((o for o in orders if o['status'] == PENDING), key=lambda o: o['id'])
        new_ids = {o['id'] for o in queue} - self.seen
        status_of = {o['id']: o['status'] for o in orders}
        print('\n[{}] {}'.format(time.strftime('%H:%M:%S'), self.summary(orders)))
        # 排隊中的訂單被櫃檯作廢了：清單上不會只是默默消失，特別提醒廚師
        for order_id in sorted(self.waiting):
            if status_of.get(order_id) == VOID:
                print('  >>> 訂單 #{} 已作廢，不用做了'.format(order_id))
        for order in queue:
            if order['id'] in new_ids:
                print('  >>> 新訂單 #{}（{} 號桌）'.format(order['id'], order['table']))
        if queue:
            print('待製作（最上面的最早點，先做）：')
            print_orders(queue, show_total=False, new_ids=new_ids)
        else:
            print('目前沒有待製作的訂單')
        done = sum(1 for o in orders if o['status'] == DONE)
        if done:
            print('另外已完成 {} 張（選 1 看全部訂單）'.format(done))
        self.seen |= new_ids
        self.waiting = {o['id'] for o in queue}

    def run(self):
        while True:
            try:
                reply = fetch_orders(self.conn)
                summary = self.summary(reply['orders']) if reply else '（無法取得訂單）'
                print(OPTIONS.format(summary=summary))
                choice = input('請選擇> ').strip()
                done = False
                if choice == '1':
                    self.show_orders()
                elif choice == '2':
                    done = self.mark_done()
                elif choice == '3':
                    done = self.hide()
                elif choice == '4':
                    self.start_watch()
                elif choice == '0':
                    return
                else:
                    print('沒有這個選項，請重新輸入')
                # 送出途中按了 Ctrl+C：照使用者的意思留在選單，之後也不再自動回去
                if self.conn.ctrl_c_pending:
                    self.from_watch = False
                remind_ctrl_c(self.conn)
                if done and self.from_watch:
                    # 從自動刷新出來標記完成或刪除，成功了就自動回去，不用再按 4
                    print('\n（回到自動刷新）')
                    self.start_watch()
            except KeyboardInterrupt:
                # 在選單或操作途中按 Ctrl+C：取消目前的動作，不會直接關掉程式；
                # 也代表想留在選單，之後做完事不會自動跳回自動刷新
                self.from_watch = False
                print('\n（已取消。要離開請選 0）')


def main():
    """執行廚師端。連不上伺服器時回傳 1（給作業系統的結束碼）。"""
    address = zen_utils.parse_command_line('點餐與管理系統 — 廚師端')
    conn = ServerConnection(address, connect=False)    # 打完密碼才連線（見 hello()）
    try:
        staff_login(conn, CHEF)
        ChefScreen(conn).run()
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
