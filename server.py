"""
點餐與管理系統 — 伺服器

用法：
    python server.py 127.0.0.1          只讓這台電腦自己連（單機測試用）
    python server.py 0.0.0.0            讓同一個網路的其他電腦也能連
    python server.py 0.0.0.0 -p 1060    指定埠號（預設 1060）

按 Ctrl+C 關閉伺服器。

目前完成：步驟 1（查看菜單）、步驟 2（顧客報桌號、點餐、查訂單）。
"""

import copy
import json
import logging
import os
import socket
import threading
import time

import zen_utils
from protocol import (MAX_ITEMS_PER_ORDER, MAX_QTY, MAX_TABLE, MIN_QTY, MIN_TABLE,
                      PENDING, STATUS_LABELS, MessageReader, MessageTooLong,
                      ProtocolError, describe_items, send_message)
from storage import load_json, save_json

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, 'data')
LOG_FILE = os.path.join(BASE_DIR, 'server.log')

log = logging.getLogger('server')


def error_reply(message):
    return {'ok': False, 'error': message}


def is_int(value):
    """是不是整數（排除 True/False，因為 Python 把它們也當成整數）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def load_menu(path):
    """讀取菜單檔，並檢查格式是否正確。"""
    with open(path, encoding='utf-8') as f:
        menu = json.load(f)
    if not isinstance(menu, list):
        raise ValueError('{} 的內容必須是清單 [...]'.format(path))
    for item in menu:
        if not (isinstance(item, dict)
                and is_int(item.get('id'))
                and isinstance(item.get('name'), str)
                and is_int(item.get('price'))
                and item['price'] >= 0):
            raise ValueError('{} 裡有格式錯誤的品項：{}'.format(path, item))
    return menu


def load_orders(path):
    """讀取訂單檔；第一次啟動還沒有檔案時，從空的開始。"""
    data = load_json(path, {'next_id': 1, 'orders': []})
    if not (isinstance(data, dict) and is_int(data.get('next_id'))
            and isinstance(data.get('orders'), list)):
        raise ValueError('{} 格式不正確，請檢查或先備份後刪除'.format(path))
    return data


class OrderServer:
    """伺服器本體：保存資料，並替每個連進來的客戶端開一條執行緒服務。"""

    def __init__(self, data_dir=DATA_DIR):
        self.data_dir = data_dir
        self.orders_file = os.path.join(data_dir, 'orders.json')
        # 多條執行緒會同時讀寫共用資料，用鎖（Lock）確保一次只有一條在改
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.menu = load_menu(os.path.join(data_dir, 'menu.json'))
        self.order_data = load_orders(self.orders_file)
        # 指令名稱 → (處理函式, 需要的角色；None 代表誰都能用)
        self.handlers = {
            'MENU': (self.cmd_menu, None),
            'HELLO': (self.cmd_hello, None),
            'ORDER': (self.cmd_order, 'customer'),
            'MY_ORDERS': (self.cmd_my_orders, 'customer'),
        }

    # ---------- 連線管理 ----------

    def serve_forever(self, listener, poll_interval=1.0):
        """不斷接受新連線，每個連線交給一條新的執行緒處理。

        課本的 accept_connections_forever() 一次只能服務一個人，
        第二個人會卡住；這裡改成每人一條執行緒，三台客戶端才能同時連線。
        """
        # 每 poll_interval 秒（預設 1 秒）醒來一次檢查是否要關閉；
        # 否則在 Windows 上 accept() 會一直卡住，按 Ctrl+C 也關不掉
        listener.settimeout(poll_interval)
        while not self.stopping.is_set():
            try:
                sock, address = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                if self.stopping.is_set():
                    break
                raise
            sock.settimeout(None)
            thread = threading.Thread(target=self.handle_conversation,
                                      args=(sock, address), daemon=True)
            thread.start()

    def stop(self):
        self.stopping.set()

    def handle_conversation(self, sock, address):
        """和一個客戶端一問一答，直到對方離線。"""
        # session：這條連線的身分，HELLO 之後才會填上
        session = {'address': address, 'role': None, 'table': None}
        log.info('連線進來：%s', who(session))
        reader = MessageReader(sock)
        try:
            while True:
                try:
                    request = reader.read_message()
                except MessageTooLong as e:
                    log.warning('%s 送來過長訊息，強制斷線（%s）', who(session), e)
                    send_message(sock, error_reply('訊息太長，連線已關閉'))
                    break
                except ProtocolError as e:
                    log.warning('%s 送來格式錯誤的訊息', who(session))
                    send_message(sock, error_reply(str(e)))
                    continue

                log.info('%s 要求 %s', who(session), request.get('cmd'))
                send_message(sock, self.dispatch(request, session))
        except EOFError:
            log.info('已離線：%s', who(session))
        except OSError as e:
            log.warning('%s 連線異常：%s', who(session), e)
        finally:
            sock.close()

    def dispatch(self, request, session):
        """依照 cmd 找到對應的處理函式，並檢查身分。"""
        cmd = request.get('cmd')
        if cmd not in self.handlers:
            return error_reply('未知的指令：{}'.format(cmd))
        handler, required_role = self.handlers[cmd]
        if required_role is not None and session['role'] != required_role:
            return error_reply('沒有權限：請先用 HELLO 報身分')
        try:
            return handler(request, session)
        except Exception:
            log.exception('處理指令 %s 時發生錯誤', cmd)
            return error_reply('伺服器內部錯誤')

    # ---------- 各指令 ----------

    def cmd_menu(self, request, session):
        """MENU：回傳整份菜單。"""
        with self.lock:
            items = [dict(item) for item in self.menu]
        return {'ok': True, 'menu': items}

    def cmd_hello(self, request, session):
        """HELLO：報身分。目前只有顧客（步驟 3、4 再加廚師和櫃檯）。"""
        role = request.get('role')
        if role != 'customer':
            return error_reply('不支援的角色：{}'.format(role))
        table = request.get('table')
        if not is_int(table) or not MIN_TABLE <= table <= MAX_TABLE:
            return error_reply('桌號必須是 {}–{} 的整數'.format(MIN_TABLE, MAX_TABLE))
        session['role'] = role
        session['table'] = table
        log.info('%s 報到', who(session))
        return {'ok': True, 'role': role, 'table': table}

    def cmd_order(self, request, session):
        """ORDER：顧客點餐。價格以伺服器當下的菜單為準，並記在訂單裡。"""
        items = request.get('items')
        if not isinstance(items, list) or not items:
            return error_reply('訂單至少要有一道菜')
        if len(items) > MAX_ITEMS_PER_ORDER:
            return error_reply('一張訂單最多 {} 道不同的菜'.format(MAX_ITEMS_PER_ORDER))

        with self.lock:
            menu_by_id = {dish['id']: dish for dish in self.menu}
            order_items = []
            seen = set()
            for entry in items:
                if not isinstance(entry, dict):
                    return error_reply('品項格式錯誤')
                dish_id, qty = entry.get('id'), entry.get('qty')
                if not is_int(dish_id) or dish_id not in menu_by_id:
                    return error_reply('菜單上沒有編號 {} 的菜'.format(dish_id))
                if dish_id in seen:
                    return error_reply('同一道菜請合併成一項')
                if not is_int(qty) or not MIN_QTY <= qty <= MAX_QTY:
                    return error_reply('數量必須是 {}–{} 的整數'.format(MIN_QTY, MAX_QTY))
                seen.add(dish_id)
                dish = menu_by_id[dish_id]
                order_items.append({'id': dish_id, 'name': dish['name'],
                                    'price': dish['price'], 'qty': qty,
                                    'subtotal': dish['price'] * qty})

            order = {
                'id': self.order_data['next_id'],
                'table': session['table'],
                'items': order_items,
                'total': sum(item['subtotal'] for item in order_items),
                'status': PENDING,
                'created_at': time.strftime('%Y-%m-%d %H:%M:%S'),
            }
            self.order_data['next_id'] += 1
            self.order_data['orders'].append(order)
            try:
                save_json(self.orders_file, self.order_data)
            except OSError:
                # 存檔失敗就撤回，避免「顧客看到失敗、伺服器卻有這筆訂單」
                self.order_data['orders'].pop()
                self.order_data['next_id'] -= 1
                raise
            result = copy.deepcopy(order)

        log.info('%s 下單 #%d：%s，共 %d 元（%s）', who(session), order['id'],
                 describe_items(order_items), order['total'], STATUS_LABELS[PENDING])
        return {'ok': True, 'order': result}

    def cmd_my_orders(self, request, session):
        """MY_ORDERS：只回傳自己這一桌的訂單。"""
        with self.lock:
            orders = [copy.deepcopy(order) for order in self.order_data['orders']
                      if order['table'] == session['table']]
        return {'ok': True, 'orders': orders}


def who(session):
    """在 log 裡標示是誰：例如「3 號桌顧客(127.0.0.1:50123)」。"""
    address = '{}:{}'.format(*session['address'][:2])
    if session['role'] == 'customer':
        return '{} 號桌顧客({})'.format(session['table'], address)
    return address


def setup_logging():
    """log 同時印在畫面上，也存到 server.log。"""
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(message)s',
        handlers=[logging.StreamHandler(),
                  logging.FileHandler(LOG_FILE, encoding='utf-8')],
    )


def main():
    address = zen_utils.parse_command_line('點餐與管理系統 — 伺服器')
    setup_logging()
    try:
        server = OrderServer()
    except (OSError, ValueError) as e:
        log.error('讀取資料失敗：%s', e)
        return
    listener = zen_utils.create_srv_socket(address)
    log.info('伺服器啟動，菜單共 %d 項、訂單共 %d 筆。按 Ctrl+C 關閉。',
             len(server.menu), len(server.order_data['orders']))
    try:
        server.serve_forever(listener)
    except KeyboardInterrupt:
        log.info('伺服器關閉（Ctrl+C）')
    finally:
        listener.close()


if __name__ == '__main__':
    main()
