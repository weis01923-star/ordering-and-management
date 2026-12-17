"""
點餐與管理系統 — 伺服器

用法：
    python server.py 127.0.0.1          只讓這台電腦自己連（單機測試用）
    python server.py 0.0.0.0            讓同一個網路的其他電腦也能連
    python server.py 0.0.0.0 -p 1060    指定埠號（預設 1060）

啟動後可以直接在伺服器視窗打管理指令（輸入 help 看說明）。
輸入 quit 或按 Ctrl+C 關閉伺服器。
"""

import collections
import copy
import hmac
import json
import logging
import logging.handlers
import os
import queue
import signal
import socket
import sys
import threading
import time

import zen_utils
from protocol import (CHEF, COUNTER, CUSTOMER, DONE, HIDEABLE, MAX_ITEMS_PER_ORDER,
                      MAX_QTY, MAX_TABLE, MIN_QTY, MIN_TABLE, PAID, PENDING, ROLE_LABELS,
                      STATUS_LABELS, VOID, MessageReader, MessageTooLong, NothingYet,
                      ProtocolError, ReadTimeout, describe_items, send_message)
from storage import load_json, lock_data_dir, save_json

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, 'data')
LOG_DIR = os.path.join(BASE_DIR, 'logs')      # 紀錄檔每天一個：logs/server-2026-12-24.log

# ---------- 防護設定（應用層） ----------
MAX_CONNECTIONS = 100          # 整台伺服器最多同時幾條連線
MAX_CONNECTIONS_PER_IP = 10    # 同一個 IP 最多同時幾條連線
LOGIN_TIMEOUT = 15             # 連上後幾秒內沒報到（HELLO）就斷線，避免佔著位子不做事
MESSAGE_TIMEOUT = 10           # 一則訊息開始傳之後，幾秒內要傳完（防止故意慢慢傳）
RATE_LIMIT = 20                # 每條連線每秒最多幾個訊息（格式錯誤的也算）
RATE_LIMIT_STRIKES = 50        # 最近 STRIKE_WINDOW 秒內超速這麼多次就斷線
STRIKE_WINDOW = 10             # 超速次數只算最近幾秒內的，偶爾手快不會累積
SEND_TIMEOUT = 10              # 回覆對方時最多等幾秒（對方一直不收就放棄這條連線）
MAX_LOGIN_FAILURES = 5         # 同一台電腦、同一個角色，密碼連續錯幾次就封鎖
LOGIN_LOCK_SECONDS = 60        # 封鎖幾秒
LOG_MAX_BYTES_PER_DAY = 10 * 1024 * 1024   # 每天的紀錄檔最多 10 MB，被攻擊時才不會塞爆硬碟
LOG_QUEUE_SIZE = 10000   # 畫面或檔案暫時寫不出去時，最多先排隊幾筆紀錄
IDLE_POLL = 0.5                # 等訊息的連線每幾秒醒來一次，看看要不要關閉、有沒有被踢
MAX_PRICE = 99999              # 菜品價格上限
TIME_FORMAT = '%Y-%m-%d %H:%M:%S'   # 訂單裡的時間格式
SHUTDOWN_TIMEOUT = 30          # 關閉時最多等正在處理的操作幾秒

# 只是查詢、不會改資料的指令；廚師和櫃檯自動刷新時會一直送，不寫進 log 避免洗版
QUIET_COMMANDS = {'MENU', 'MY_ORDERS', 'LIST_ORDERS'}

log = logging.getLogger('server')


class RateLimiter:
    """每條連線一個：每秒最多 limit 個訊息，超速的會被拒絕；短時間內一直超速就斷線。"""

    def __init__(self, limit, max_strikes, window):
        self.recent = collections.deque(maxlen=limit)   # 最近幾個訊息的時間
        self.strikes = collections.deque()              # 最近幾次超速的時間
        self.max_strikes = max_strikes
        self.window = window

    def allow(self):
        now = time.monotonic()
        if len(self.recent) == self.recent.maxlen and now - self.recent[0] < 1.0:
            self.strikes.append(now)
            while self.strikes and now - self.strikes[0] > self.window:
                self.strikes.popleft()
            return False
        self.recent.append(now)
        return True

    def too_many_strikes(self):
        return len(self.strikes) >= self.max_strikes


class CloseConnection(Exception):
    """處理到一半發現要把這條連線關掉。reply 是關掉前回給對方的最後一則訊息。"""

    def __init__(self, reply):
        super().__init__(reply['error'])
        self.reply = reply


def error_reply(message):
    return {'ok': False, 'error': message}


def is_int(value):
    """是不是整數（排除 True/False，因為 Python 把它們也當成整數）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def now_text():
    return time.strftime(TIME_FORMAT)


# ---------- 讀取資料檔 ----------

def load_menu(path):
    """讀取菜單檔，回傳 (菜品清單, 下一個菜品編號)。

    格式：{"next_id": 6, "dishes": [{"id": 1, "name": "牛肉麵", "price": 120}, ...]}
    next_id 記住「下一道新菜要用的編號」，移除的菜編號不會被重用。
    也看得懂舊格式（只有清單），這時 next_id 回傳 None，由伺服器自己算。
    """
    with open(path, encoding='utf-8') as f:
        data = json.load(f)
    if isinstance(data, list):
        dishes, next_id = data, None
    elif isinstance(data, dict) and isinstance(data.get('dishes'), list) and is_int(data.get('next_id')):
        dishes, next_id = data['dishes'], data['next_id']
    else:
        raise ValueError('{} 格式不正確：應該是 {{"next_id": 數字, "dishes": [...]}}'.format(path))
    ids = set()
    for item in dishes:
        if not (isinstance(item, dict)
                and is_int(item.get('id'))
                and isinstance(item.get('name'), str)
                and is_int(item.get('price'))
                and item['price'] >= 0):
            raise ValueError('{} 裡有格式錯誤的品項：{}'.format(path, item))
        if item['id'] in ids:
            raise ValueError('{} 裡菜品編號 {} 重複'.format(path, item['id']))
        ids.add(item['id'])
    if next_id is not None and ids and next_id <= max(ids):
        raise ValueError('{} 的 next_id（{}）必須大於目前最大的菜品編號 {}'.format(path, next_id, max(ids)))
    return dishes, next_id


def load_orders(path):
    """讀取訂單檔並逐筆檢查；第一次啟動還沒有檔案時，從空的開始。

    檔案內容有問題時丟出 ValueError、說明是哪裡錯，讓伺服器停下來，
    而不是帶著錯誤的資料繼續跑（例如編號重複，會操作到錯的訂單）。
    """
    data = load_json(path, {'next_id': 1, 'orders': []})

    def bad(message):
        return ValueError('{} 格式不正確：{}（請檢查，或先備份後刪除這個檔案）'.format(path, message))

    if not (isinstance(data, dict) and is_int(data.get('next_id'))
            and isinstance(data.get('orders'), list)):
        raise bad('最外層要有 next_id（數字）和 orders（清單）')
    ids = set()
    for number, order in enumerate(data['orders'], 1):
        if not isinstance(order, dict) or not is_int(order.get('id')):
            raise bad('第 {} 筆訂單沒有正確的 id'.format(number))
        check_order_record(order, bad)
        if order['id'] in ids:
            raise bad('訂單編號 #{} 重複'.format(order['id']))
        ids.add(order['id'])
    if ids and data['next_id'] <= max(ids):
        raise bad('next_id（{}）必須大於目前最大的訂單編號 #{}'.format(data['next_id'], max(ids)))

    # hidden：廚師、櫃檯各自「刪除（隱藏）」了哪些訂單。訂單本身永遠不刪。
    # 舊的檔案沒有 hidden，自動補上空的。
    hidden = data.setdefault('hidden', {})
    if not isinstance(hidden, dict):
        raise bad('hidden 必須是 {"chef": [...], "counter": [...]}')
    for role in HIDEABLE:
        hidden.setdefault(role, [])
        if not (isinstance(hidden[role], list) and all(is_int(i) for i in hidden[role])):
            raise bad('hidden 裡 {} 的內容必須是訂單編號的清單'.format(role))

    # 輪次：一組客人從這桌第一次點餐開始，到全部結清為止，算「一輪」。
    # next_round 是下一個輪次編號；table_rounds 記每一桌目前進行中的輪次，例如 {"3": 7}。
    # 舊的檔案沒有這兩個欄位，自動補上。
    rounds = [order['round'] for order in data['orders'] if 'round' in order]
    data.setdefault('next_round', max(rounds, default=0) + 1)
    if not is_int(data['next_round']) or data['next_round'] < 1:
        raise bad('next_round 必須是正整數')
    if rounds and data['next_round'] <= max(rounds):
        raise bad('next_round（{}）必須大於訂單裡最大的輪次 {}'.format(
            data['next_round'], max(rounds)))
    table_rounds = data.setdefault('table_rounds', {})
    if not isinstance(table_rounds, dict):
        raise bad('table_rounds 必須是 {"桌號": 輪次} 的格式')
    for table, number in table_rounds.items():
        if table not in [str(n) for n in range(MIN_TABLE, MAX_TABLE + 1)]:
            raise bad('table_rounds 裡的桌號「{}」不正確'.format(safe_text(table)))
        if not is_int(number) or not 1 <= number < data['next_round']:
            raise bad('table_rounds 裡 {} 號桌的輪次必須是 1–{}'.format(
                table, data['next_round'] - 1))
    # 1. 進行中的輪次一定還有沒處理完的訂單；如果沒有（例如檔案曾被舊版程式改過），
    #    就當作這一輪已經結束，免得下一組客人看到上一組的訂單
    for table, number in list(table_rounds.items()):
        if not any(order['table'] == int(table) and order.get('round') == number
                   and order['status'] in (PENDING, DONE) for order in data['orders']):
            del table_rounds[table]
    # 2. 升級前（或舊版程式）寫的訂單沒有輪次。還沒處理完的，歸到這桌進行中的一輪（沒有就開新的），
    #    顧客重開程式時才看得到自己還沒結帳的訂單；已經結帳、作廢的舊訂單不分輪次，顧客查不到。
    #    一定要在第 1 步之後：不然會被歸到上一組已經結清的那一輪，下一組就看得到上一組的訂單。
    for order in data['orders']:
        if 'round' not in order and order['status'] in (PENDING, DONE):
            key = str(order['table'])
            if key not in table_rounds:
                table_rounds[key] = data['next_round']
                data['next_round'] += 1
            order['round'] = table_rounds[key]
    return data


def is_time_text(value):
    """是不是伺服器寫的時間格式，例如 2026-12-04 10:57:12。"""
    if not isinstance(value, str):
        return False
    try:
        time.strptime(value, TIME_FORMAT)
        return True
    except ValueError:
        return False


# 各狀態一定要有的時間欄位（伺服器每次改狀態都會寫上）
REQUIRED_TIMES = {PENDING: ('created_at',),
                  DONE: ('created_at', 'done_at'),
                  PAID: ('created_at', 'done_at', 'paid_at'),
                  VOID: ('created_at', 'voided_at')}


def check_order_record(order, bad):
    """檢查一筆訂單的每個欄位：型別、範圍、金額加總、時間欄位。有錯就丟出 bad(...)。"""
    where = '訂單 #{}'.format(order['id'])
    status = order.get('status')
    if not isinstance(status, str) or status not in STATUS_LABELS:
        raise bad('{} 的狀態「{}」不認得'.format(where, safe_text(status)))
    table = order.get('table')
    if not is_int(table) or not MIN_TABLE <= table <= MAX_TABLE:
        raise bad('{} 的桌號必須是 {}–{}'.format(where, MIN_TABLE, MAX_TABLE))
    items = order.get('items')
    if not isinstance(items, list) or not items:
        raise bad('{} 沒有品項'.format(where))
    total = 0
    for item in items:
        if not (isinstance(item, dict) and is_int(item.get('id'))
                and isinstance(item.get('name'), str)
                and is_int(item.get('price')) and 0 <= item['price'] <= MAX_PRICE
                and is_int(item.get('qty')) and MIN_QTY <= item['qty'] <= MAX_QTY):
            raise bad('{} 的品項格式錯誤（編號、品名、價格、數量）'.format(where))
        subtotal = item['price'] * item['qty']
        if 'subtotal' in item and (not is_int(item['subtotal']) or item['subtotal'] != subtotal):
            raise bad('{} 的「{}」小計應該是 {}'.format(where, item['name'], subtotal))
        total += subtotal
    if not is_int(order.get('total')) or order['total'] != total:
        raise bad('{} 的總額是 {}，但品項加起來是 {}'.format(where, safe_text(order.get('total')), total))
    if 'round' in order and (not is_int(order['round']) or order['round'] < 1):
        raise bad('{} 的輪次必須是正整數'.format(where))
    for field in REQUIRED_TIMES[status]:
        if field not in order:
            raise bad('{} 是「{}」，缺少 {}'.format(where, STATUS_LABELS[status], field))
    for field in ('created_at', 'done_at', 'paid_at', 'voided_at'):
        if field in order and not is_time_text(order[field]):
            raise bad('{} 的 {} 不是正確的時間格式（例如 2026-12-04 10:57:12）'.format(where, field))


def load_accounts(path):
    """讀取廚師和櫃檯的密碼。"""
    accounts = load_json(path, None)
    if not isinstance(accounts, dict):
        raise ValueError('找不到或看不懂 {}（廚師和櫃檯的密碼檔）'.format(path))
    for role in (CHEF, COUNTER):
        if not isinstance(accounts.get(role), str) or not accounts[role]:
            raise ValueError('{} 裡缺少「{}」的密碼'.format(path, role))
    return accounts


class OrderServer:
    """伺服器本體：保存資料，並替每個連進來的客戶端開一條執行緒服務。"""

    def __init__(self, data_dir=DATA_DIR):
        self.data_dir = data_dir
        self.menu_file = os.path.join(data_dir, 'menu.json')
        self.orders_file = os.path.join(data_dir, 'orders.json')
        # 多條執行緒會同時讀寫共用資料，用鎖（Lock）確保一次只有一條在改
        self.lock = threading.Lock()           # 保護菜單和訂單
        self.conn_lock = threading.Lock()      # 保護連線清單和防護用的計數
        self.stopping = threading.Event()
        self.menu, self.next_dish_id = load_menu(self.menu_file)
        self.order_data = load_orders(self.orders_file)
        if self.next_dish_id is None:
            # 舊格式的菜單檔：從菜單和所有訂單裡出現過的菜品編號，找出下一個沒用過的
            used = [d['id'] for d in self.menu]
            used += [item['id'] for o in self.order_data['orders'] for item in o['items']
                     if is_int(item.get('id'))]
            self.next_dish_id = max(used + [0]) + 1
        self.accounts = load_accounts(os.path.join(data_dir, 'accounts.json'))

        # 防護設定放在物件上，測試時可以改小
        self.max_connections = MAX_CONNECTIONS
        self.max_connections_per_ip = MAX_CONNECTIONS_PER_IP
        self.login_timeout = LOGIN_TIMEOUT
        self.message_timeout = MESSAGE_TIMEOUT
        self.rate_limit = RATE_LIMIT
        self.rate_limit_strikes = RATE_LIMIT_STRIKES
        self.strike_window = STRIKE_WINDOW
        self.send_timeout = SEND_TIMEOUT
        self.max_login_failures = MAX_LOGIN_FAILURES
        self.login_lock_seconds = LOGIN_LOCK_SECONDS

        self.connections = {}                      # 連線編號 → {'sock', 'session'}
        self.workers = set()                       # 正在服務客戶端的執行緒（關閉時要等它們結束）
        self.busy = 0                              # 正在處理中的請求數（關閉時要等它歸零）
        self.conn_changed = threading.Condition(self.conn_lock)
        self.idle_poll = IDLE_POLL
        self.ip_counts = collections.Counter()     # IP → 目前幾條連線
        self.next_conn_id = 1
        self.login_failures = {}                   # (IP, 角色) → {count, last, locked_until}
        # 每一桌「結帳結束」過幾次。顧客報到時記下當時的次數，之後次數變了，
        # 就代表這桌在他登入後結帳了，下一次操作時要登出（同桌一直沒操作的手機也一樣）。
        # 只記在記憶體：伺服器重開後連線都斷了，不需要保存。
        self.checkouts = collections.Counter()
        self.last_warning = {}                     # 避免被攻擊時同樣的警告洗版
        self.next_warning_prune = time.monotonic() + 60

        # 指令名稱 → (處理函式, 可以使用的角色；None 代表誰都能用)
        self.handlers = {
            'MENU': (self.cmd_menu, None),
            'HELLO': (self.cmd_hello, None),
            'ORDER': (self.cmd_order, (CUSTOMER,)),
            'MY_ORDERS': (self.cmd_my_orders, (CUSTOMER,)),
            'LIST_ORDERS': (self.cmd_list_orders, (CHEF, COUNTER)),
            'MARK_DONE': (self.cmd_mark_done, (CHEF,)),
            'PAY': (self.cmd_pay, (COUNTER,)),
            'VOID': (self.cmd_void, (COUNTER,)),
            'HIDE': (self.cmd_hide, (CHEF, COUNTER)),
        }

    # ================= 連線管理 =================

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
            except OSError as e:
                # listener 已經被關掉（Windows 是 WinError 10038），或伺服器正在關閉：安靜結束
                if self.stopping.is_set() or listener.fileno() == -1:
                    break
                # 其他偶發錯誤（例如對方在 accept 前就斷線）：記下來，繼續服務其他人
                self.warn_once('accept', '接受連線時發生錯誤（已略過）：%s', e)
                time.sleep(0.05)
                continue
            accepted_at = time.monotonic()      # 報到期限從這一刻開始算
            sock.settimeout(None)
            session = self.register(sock, address, accepted_at)
            if session is not None:
                self.start_worker(sock, session)

    def start_worker(self, sock, session):
        """替一條連線開工作執行緒。先啟動再登記（同一把鎖裡），關閉流程看到的都是已經在跑的。"""
        thread = threading.Thread(target=self.handle_conversation,
                                  args=(sock, session), daemon=True)
        try:
            with self.conn_lock:
                thread.start()
                self.workers.add(thread)
        except RuntimeError as e:          # 例如系統資源不足，開不了新的執行緒
            self.warn_once('thread', '無法替新連線開執行緒（已關閉這條連線）：%s', e)
            sock.close()
            self.unregister(session)

    def stop(self):
        """不再接受新連線，也不再處理新的請求（正在處理的會做完）。"""
        self.stopping.set()

    def shutdown(self, timeout=SHUTDOWN_TIMEOUT):
        """好好地關閉伺服器：停止接新請求 → 等正在處理的操作做完 → 等連線都結束。

        - 正在處理的請求不會被切斷，結果會照常送回客戶端
        - 等訊息的連線最多 idle_poll 秒內會自己發現要關閉而結束
        回傳 True：正在處理的操作都做完了，可以放心放開資料夾鎖。
        回傳 False：超過 timeout 秒還有操作沒做完（這時不可以放開資料夾鎖）。
        """
        self.stop()
        deadline = time.monotonic() + timeout
        next_report = time.monotonic() + 5
        with self.conn_lock:
            while self.busy:
                now = time.monotonic()
                if now >= deadline:
                    log.error('還有 %d 個操作超過 %s 秒沒有完成', self.busy, timeout)
                    return False
                if now >= next_report:
                    log.warning('還有 %d 個操作正在處理，等它們完成…', self.busy)
                    next_report = now + 5
                self.conn_changed.wait(min(1.0, deadline - now))
            workers = list(self.workers)
        # 沒有正在處理的操作了；閒置的連線很快會自己結束，稍微等一下讓 log 完整
        wait_until = time.monotonic() + self.idle_poll * 4 + 0.5
        for worker in workers:
            worker.join(max(0, wait_until - time.monotonic()))
        return True

    def alive_workers(self):
        """還在執行的工作執行緒數量（測試用）。"""
        with self.conn_lock:
            return sum(1 for worker in self.workers if worker.is_alive())

    def register(self, sock, address, accepted_at=None):
        """登記新連線。超過連線上限就回覆原因並關掉，回傳 None。"""
        if accepted_at is None:
            accepted_at = time.monotonic()
        ip = address[0]
        with self.conn_lock:
            if len(self.connections) >= self.max_connections:
                reason = '伺服器連線數已滿（上限 {} 條），請稍後再試'.format(self.max_connections)
            elif self.ip_counts[ip] >= self.max_connections_per_ip:
                reason = '同一台電腦的連線太多（上限 {} 條）'.format(self.max_connections_per_ip)
            else:
                reason = None
                session = {'id': self.next_conn_id, 'address': address,
                           'role': None, 'table': None,
                           # 顧客：目前這一輪、報到時這桌結帳結束過幾次、是否已結帳登出
                           'round': None, 'checkouts': 0, 'checked_out': False,
                           'since': time.strftime('%H:%M:%S'), 'kicked': False,
                           'accepted_at': accepted_at}   # 報到期限從接受連線那一刻開始算
                self.next_conn_id += 1
                self.connections[session['id']] = {'sock': sock, 'session': session}
                self.ip_counts[ip] += 1
        if reason is None:
            log.info('連線進來：%s', who(session))
            return session

        self.warn_once('reject-' + ip, '拒絕 %s 的新連線：%s', ip, reason)
        try:
            sock.settimeout(1.0)
            send_message(sock, error_reply(reason))
        except OSError:
            pass
        sock.close()
        return None

    def unregister(self, session):
        ip = session['address'][0]
        suffix = '-{}'.format(session['id'])
        with self.conn_lock:
            self.connections.pop(session['id'], None)
            self.ip_counts[ip] -= 1
            if self.ip_counts[ip] <= 0:
                del self.ip_counts[ip]
            # 這條連線專屬的「避免洗版」紀錄也一起清掉，跑久了才不會越積越多
            for key in [k for k in self.last_warning if k.endswith(suffix)]:
                del self.last_warning[key]

    def send(self, sock, message):
        """回覆對方。對方一直不收、送不出去時，最多等 send_timeout 秒就放棄（斷線）。"""
        sock.settimeout(self.send_timeout)
        send_message(sock, message)

    def warn_once(self, key, message, *args):
        """同一種警告 5 秒內只記一次，避免被攻擊時 log 檔被灌爆。"""
        now = time.monotonic()
        with self.conn_lock:
            if now - self.last_warning.get(key, float('-inf')) < 5:
                return
            self.last_warning[key] = now
            if now >= self.next_warning_prune:
                # 每分鐘清一次一分鐘以前的紀錄（被很多不同 IP 攻擊時才不會越積越多）
                for old_key, when in list(self.last_warning.items()):
                    if now - when > 60:
                        del self.last_warning[old_key]
                self.next_warning_prune = now + 60
        log.warning(message, *args)

    def handle_conversation(self, sock, session):
        """和一個客戶端一問一答，直到對方離線或被斷線。"""
        reader = MessageReader(sock, message_timeout=self.message_timeout)
        reader.poll_interval = self.idle_poll
        login_deadline = session['accepted_at'] + self.login_timeout
        limiter = RateLimiter(self.rate_limit, self.rate_limit_strikes, self.strike_window)
        try:
            while True:
                # 伺服器要關閉、或這條連線被踢了：結束（每 idle_poll 秒至少檢查一次）
                if self.stopping.is_set() or session['kicked']:
                    break
                # 還沒報到的連線有絕對期限；報到之後可以一直連著
                reader.deadline = login_deadline if session['role'] is None else None

                request, problem = None, None
                try:
                    request = reader.read_message()
                except NothingYet:
                    continue               # 還沒有新訊息，回到開頭檢查要不要關閉
                except MessageTooLong as e:
                    raise CloseConnection(error_reply('訊息太長，連線已關閉（{}）'.format(e)))
                except ProtocolError as e:
                    problem = str(e)

                # 報到期限是硬性的：就算訊息剛好在期限後才收完，也不處理
                if session['role'] is None and time.monotonic() > login_deadline:
                    raise ReadTimeout('超過報到期限')

                # 每秒請求上限：每個收到的訊息都算（格式錯誤的也算，不然可以用它繞過）
                if not limiter.allow():
                    self.warn_once('rate-{}'.format(session['id']),
                                   '%s 請求太頻繁（每秒超過 %d 個），已拒絕',
                                   who(session), self.rate_limit)
                    if limiter.too_many_strikes():
                        raise CloseConnection(error_reply('請求太頻繁，連線已關閉'))
                    self.send(sock, error_reply('請求太頻繁，請稍後再試'))
                    continue

                if problem is not None:
                    self.warn_once('bad-{}'.format(session['id']),
                                   '%s 送來格式錯誤的訊息', who(session))
                    self.send(sock, error_reply(problem))
                    continue

                # 「檢查要不要關閉」和「登記正在處理」放在同一把鎖裡：
                # 關閉流程不會在這兩件事之間誤以為已經沒有人在處理
                with self.conn_lock:
                    closing = self.stopping.is_set()
                    if not closing:
                        self.busy += 1
                if closing:
                    # 伺服器正在關閉：不再處理新的請求，告訴對方後結束這條連線
                    self.send(sock, error_reply('伺服器正在關閉，這次的操作沒有執行'))
                    break
                try:
                    cmd = request.get('cmd')
                    logged = not (isinstance(cmd, str) and cmd in QUIET_COMMANDS)
                    if logged:
                        log.info('%s 要求 %s', who(session), safe_text(cmd))
                    reply = self.dispatch(request, session)
                    if logged and not reply.get('ok'):
                        # 被擋下的操作也記下原因，事後查 log 才知道為什麼沒做
                        log.info('%s 的 %s 被拒絕：%s', who(session), safe_text(cmd),
                                 safe_text(reply.get('error'), limit=200))
                    self.send(sock, reply)
                finally:
                    with self.conn_lock:
                        self.busy -= 1
                        self.conn_changed.notify_all()
                if session.get('checked_out'):
                    log.info('%s 這桌已經結帳完成，連線結束', who(session))
                    break

            if session['kicked']:
                log.info('已被伺服器踢出：%s', who(session))
            elif self.stopping.is_set():
                log.info('伺服器關閉，已中斷：%s', who(session))

        except CloseConnection as e:
            log.warning('%s 被強制斷線：%s', who(session), e)
            try:
                self.send(sock, e.reply)
            except OSError:
                pass
        except ReadTimeout as e:
            # 這種情況是伺服器主動斷線，對方沒有在等回覆，所以不送訊息，直接關
            if session['role'] is None and not reader.buffer:
                log.warning('%s 超過 %s 秒沒有報到，已斷線', who(session), self.login_timeout)
            else:
                log.warning('%s 已斷線：%s', who(session), e)
        except EOFError:
            if session['kicked']:
                log.info('已被伺服器踢出：%s', who(session))
            else:
                log.info('已離線：%s', who(session))
        except OSError as e:
            if session['kicked']:
                log.info('已被伺服器踢出：%s', who(session))
            else:
                log.warning('%s 連線異常：%s', who(session), e)
        except Exception:
            # 最後一道防線：任何沒想到的錯誤都記進 log，只關掉這條連線，伺服器照常服務
            log.exception('%s 發生未預期的錯誤，已關閉這條連線', who(session))
        finally:
            sock.close()
            self.unregister(session)
            with self.conn_lock:
                self.workers.discard(threading.current_thread())

    def dispatch(self, request, session):
        """依照 cmd 找到對應的處理函式，並檢查身分。"""
        cmd = request.get('cmd')
        if not isinstance(cmd, str):
            return error_reply('格式錯誤：cmd 必須是文字')
        if cmd not in self.handlers:
            return error_reply('未知的指令：{}'.format(safe_text(cmd)))
        handler, roles = self.handlers[cmd]
        if roles is not None and session['role'] not in roles:
            if session['role'] is None:
                return error_reply('沒有權限：請先用 HELLO 報身分')
            return error_reply('沒有權限：{}不能使用 {}'.format(ROLE_LABELS[session['role']], cmd))
        if session['role'] == CUSTOMER and cmd != 'HELLO':
            # 結帳後就不能再用（連菜單都不能看）
            with self.lock:
                still_open = self.round_still_open(session)
            if not still_open:
                return self.check_out(session)
        try:
            return handler(request, session)
        except CloseConnection:
            raise
        except Exception:
            log.exception('處理指令 %s 時發生錯誤', safe_text(cmd))
            return error_reply('伺服器內部錯誤')

    # ================= 客戶端指令 =================

    def cmd_menu(self, request, session):
        """MENU：回傳整份菜單。"""
        with self.lock:
            items = [dict(item) for item in self.menu]
        return {'ok': True, 'menu': items}

    def cmd_hello(self, request, session):
        """HELLO：報身分。顧客報桌號；廚師、櫃檯要密碼。"""
        role = request.get('role')
        if role == CUSTOMER:
            table = request.get('table')
            if not is_int(table) or not MIN_TABLE <= table <= MAX_TABLE:
                return error_reply('桌號必須是 {}–{} 的整數'.format(MIN_TABLE, MAX_TABLE))
            with self.lock:
                # 這桌還沒結清：加入同一輪（例如程式重開、同桌第二台手機）；
                # 已經結清或還沒人點過：先不分輪次，第一次點餐時才開新的一輪
                session['round'] = self.order_data['table_rounds'].get(str(table))
                session['checkouts'] = self.checkouts[table]
            session['role'], session['table'] = CUSTOMER, table
        elif role in (CHEF, COUNTER):
            if not self.check_password(session, role, request.get('password')):
                return error_reply('密碼錯誤')
            session['role'], session['table'] = role, None
        else:
            return error_reply('不支援的角色：{}'.format(role))
        log.info('%s 報到', who(session))
        return {'ok': True, 'role': role, 'table': session['table']}

    def check_password(self, session, role, password):
        """檢查廚師／櫃檯的密碼，並處理「連續錯太多次就封鎖」。

        - 以「同一台電腦＋同一個角色」為單位：櫃檯打錯，不會連廚師一起鎖住
        - 連續錯 max_login_failures 次，從最後一次算起完整封鎖 login_lock_seconds 秒
        - 檢查和記錄在同一把鎖裡完成：同時開很多條連線猜密碼，也不會多猜幾次
        密碼正確回傳 True、錯誤回傳 False；被封鎖時丟出 CloseConnection。
        """
        key = (session['address'][0], role)
        label = ROLE_LABELS[role]
        with self.conn_lock:
            now = time.monotonic()      # 在鎖裡面取時間，等鎖的時間才不會吃掉封鎖期
            self.forget_old_login_failures(now)
            record = self.login_failures.get(key)
            if record is not None and record['locked_until'] > now:
                seconds = int(record['locked_until'] - now) + 1
                raise CloseConnection(error_reply(
                    '{}密碼錯誤太多次，請 {} 秒後再試'.format(label, seconds)))
            correct = self.accounts[role]
            if isinstance(password, str) and hmac.compare_digest(
                    password.encode('utf-8'), correct.encode('utf-8')):
                self.login_failures.pop(key, None)
                return True
            if record is None:
                record = self.login_failures[key] = {'count': 0, 'last': now, 'locked_until': 0}
            record['count'] += 1
            record['last'] = now
            locked = record['count'] >= self.max_login_failures
            if locked:
                record['count'] = 0
                record['locked_until'] = now + self.login_lock_seconds
        log.warning('%s 以%s身分登入失敗（密碼錯誤）', who(session), label)
        if locked:
            raise CloseConnection(error_reply(
                '{}密碼錯誤太多次，請 {} 秒後再試'.format(label, round(self.login_lock_seconds))))
        return False

    def forget_old_login_failures(self, now):
        """清掉已經過期的密碼錯誤紀錄（呼叫的人要先拿到 self.conn_lock）。"""
        for key, record in list(self.login_failures.items()):
            if record['locked_until'] <= now and now - record['last'] > self.login_lock_seconds:
                del self.login_failures[key]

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
            changes = []      # 顧客確認時看到的內容，和現在的菜單有哪裡不一樣
            for entry in items:
                if not isinstance(entry, dict):
                    return error_reply('品項格式錯誤')
                dish_id, qty = entry.get('id'), entry.get('qty')
                if not is_int(dish_id) or dish_id not in menu_by_id:
                    if 'name' in entry or 'price' in entry:
                        changes.append('「{}」已經下架'.format(safe_text(entry.get('name', dish_id))))
                        continue
                    return error_reply('菜單上沒有編號 {} 的菜'.format(safe_text(dish_id)))
                if dish_id in seen:
                    return error_reply('同一道菜請合併成一項')
                if not is_int(qty) or not MIN_QTY <= qty <= MAX_QTY:
                    return error_reply('數量必須是 {}–{} 的整數'.format(MIN_QTY, MAX_QTY))
                seen.add(dish_id)
                dish = menu_by_id[dish_id]
                # 客戶端會附上確認時看到的品名和價格；跟現在不一樣就不能成立
                if 'name' in entry and entry['name'] != dish['name']:
                    changes.append('編號 {} 現在是「{}」'.format(dish_id, dish['name']))
                elif 'price' in entry and entry['price'] != dish['price']:
                    changes.append('{} {} → {} 元'.format(
                        dish['name'], safe_text(entry['price']), dish['price']))
                order_items.append({'id': dish_id, 'name': dish['name'],
                                    'price': dish['price'], 'qty': qty,
                                    'subtotal': dish['price'] * qty})

            if changes:
                return {'ok': False, 'menu_changed': True,
                        'error': '菜單已更新（{}），請重新確認'.format('、'.join(changes))}
            # 檢查和下單在同一把鎖裡：不會在「剛好結帳完」的瞬間把訂單加進已經結束的一輪
            if not self.round_still_open(session):
                return self.check_out(session)

            backup = copy.deepcopy(self.order_data)
            if session['round'] is None:
                # 這組客人的第一張訂單：開始新的一輪
                session['round'] = self.order_data['next_round']
                self.order_data['next_round'] += 1
                self.order_data['table_rounds'][str(session['table'])] = session['round']
            order = {
                'id': self.order_data['next_id'],
                'table': session['table'],
                'round': session['round'],
                'items': order_items,
                'total': sum(item['subtotal'] for item in order_items),
                'status': PENDING,
                'created_at': now_text(),
            }
            self.order_data['next_id'] += 1
            self.order_data['orders'].append(order)
            self.save_orders(backup)
            result = copy.deepcopy(order)

        log.info('%s 下單 #%d：%s，共 %d 元', who(session), result['id'],
                 describe_items(order_items), result['total'])
        return {'ok': True, 'order': result}

    def cmd_my_orders(self, request, session):
        """MY_ORDERS：只回傳這一桌「這一輪」的訂單，看不到上一組客人的。"""
        with self.lock:
            orders = [copy.deepcopy(order) for order in self.order_data['orders']
                      if order['table'] == session['table'] and session['round'] is not None
                      and order.get('round') == session['round']]
        return {'ok': True, 'orders': orders}

    def round_still_open(self, session):
        """這位顧客還能繼續點餐嗎？（呼叫的人要先拿到 self.lock）

        - 他報到之後，這桌結帳結束過 → 回傳 False（要登出）。不管他有沒有點過餐、
          有沒有操作過，同桌的每一台都一樣
        - 否則跟上這桌目前的輪次（例如上一輪只是因為作廢而清空），回傳 True
        """
        table = session['table']
        if self.checkouts[table] != session['checkouts']:
            return False
        session['round'] = self.order_data['table_rounds'].get(str(table))
        return True

    def check_out(self, session):
        """回覆「這桌已經結帳」，並標記這條連線在回覆後關閉。"""
        session['checked_out'] = True
        return {'ok': False, 'checked_out': True,
                'error': '這桌已經結帳完成，這次的點餐已結束。下一組客人請重新開啟程式。'}

    def close_round_if_settled(self, order):
        """結帳或作廢之後，檢查這桌這一輪是不是全部處理完了（呼叫的人要先拿到 self.lock）。

        這一輪沒有待製作、待結帳的訂單 → 這一輪結束；有結帳過的話回傳 True（全部結清）。
        還沒處理完、或只是作廢清空 → 回傳 False。
        """
        key = str(order['table'])
        current = self.order_data['table_rounds'].get(key)
        if current is None or order.get('round') != current:
            return False
        same_round = [o for o in self.order_data['orders']
                      if o['table'] == order['table'] and o.get('round') == current]
        if any(o['status'] in (PENDING, DONE) for o in same_round):
            return False
        del self.order_data['table_rounds'][key]
        return any(o['status'] == PAID for o in same_round)

    def cmd_list_orders(self, request, session):
        """LIST_ORDERS：廚師、櫃檯看訂單（自己刪除過的不會出現）。"""
        role = session['role']
        with self.lock:
            hidden = set(self.order_data['hidden'][role])
            orders = [copy.deepcopy(order) for order in self.order_data['orders']
                      if order['id'] not in hidden]
            reply = {'ok': True, 'orders': orders}
            if role == COUNTER:
                # 今天結帳的總金額（包含櫃檯已經刪除的，因為錢確實收了）
                today = time.strftime('%Y-%m-%d')
                reply['paid_total'] = sum(
                    order['total'] for order in self.order_data['orders']
                    if order['status'] == PAID and isinstance(order.get('paid_at'), str)
                    and order['paid_at'].startswith(today))
        return reply

    def cmd_mark_done(self, request, session):
        """MARK_DONE：廚師做好了。待製作 → 已完成。"""
        return self.change_status(session, request.get('id'), (PENDING,), DONE,
                                  'done_at', '標記完成')

    def cmd_pay(self, request, session):
        """PAY：櫃檯結帳。已完成 → 已結帳。"""
        return self.change_status(session, request.get('id'), (DONE,), PAID,
                                  'paid_at', '結帳')

    def cmd_void(self, request, session):
        """VOID：櫃檯作廢（例如顧客點錯）。待製作、已完成 → 已作廢。紀錄保留。"""
        return self.change_status(session, request.get('id'), (PENDING, DONE), VOID,
                                  'voided_at', '作廢')

    def change_status(self, session, order_id, allowed_from, new_status, time_field, verb):
        """改訂單狀態的共用流程：找訂單 → 檢查目前狀態 → 修改 → 存檔。"""
        if not is_int(order_id):
            return error_reply('請提供訂單編號')
        with self.lock:
            order = self.find_order(order_id)
            if order is None:
                return error_reply('找不到訂單 #{}'.format(order_id))
            if order['status'] not in allowed_from:
                return error_reply('訂單 #{} 目前是「{}」，不能{}'.format(
                    order_id, STATUS_LABELS[order['status']], verb))
            backup = copy.deepcopy(self.order_data)
            order['status'] = new_status
            order[time_field] = now_text()
            paid = False
            if new_status in (PAID, VOID):
                paid = self.close_round_if_settled(order)
            self.save_orders(backup)
            if paid:
                # 存檔成功才算數：這桌還連著的顧客下一次操作時會被登出
                self.checkouts[order['table']] += 1
            result = copy.deepcopy(order)
        log.info('%s 將訂單 #%d（%d 號桌，%d 元）%s', who(session), order_id,
                 result['table'], result['total'], verb)
        if paid:
            log.info('%d 號桌這一輪已全部結清，顧客下一次操作時會被登出', result['table'])
        return {'ok': True, 'order': result, 'table_settled': paid}

    def cmd_hide(self, request, session):
        """HIDE：廚師、櫃檯把訂單從自己的畫面刪除。伺服器的紀錄不會刪。"""
        order_id = request.get('id')
        role = session['role']
        if not is_int(order_id):
            return error_reply('請提供訂單編號')
        with self.lock:
            order = self.find_order(order_id)
            hidden = self.order_data['hidden'][role]
            if order is None:
                return error_reply('找不到訂單 #{}'.format(order_id))
            if order_id in hidden:
                return error_reply('訂單 #{} 已經刪除過了'.format(order_id))
            if order['status'] not in HIDEABLE[role]:
                return error_reply('訂單 #{} 目前是「{}」，還沒處理完不能刪除'.format(
                    order_id, STATUS_LABELS[order['status']]))
            backup = copy.deepcopy(self.order_data)
            hidden.append(order_id)
            self.save_orders(backup)
        log.info('%s 從自己的畫面刪除訂單 #%d（伺服器紀錄保留）', who(session), order_id)
        return {'ok': True, 'id': order_id}

    def find_order(self, order_id):
        """找訂單（呼叫的人要先拿到 self.lock）。"""
        for order in self.order_data['orders']:
            if order['id'] == order_id:
                return order
        return None

    def save_orders(self, backup):
        """存訂單檔；失敗就把資料還原成 backup（呼叫的人要先拿到 self.lock）。

        這樣不會出現「回覆對方失敗、伺服器裡卻改了」的情況。
        """
        try:
            save_json(self.orders_file, self.order_data)
        except OSError:
            self.order_data = backup
            raise

    # ================= 伺服器主控台用的功能 =================

    def add_dish(self, name, price):
        name = check_dish_name(name)
        check_price(price)
        with self.lock:
            if any(dish['name'] == name for dish in self.menu):
                raise ValueError('菜單上已經有「{}」了'.format(name))
            backup = copy.deepcopy(self.menu)
            dish = {'id': self.next_dish_id, 'name': name, 'price': price}
            self.menu.append(dish)
            self.next_dish_id += 1
            self.save_menu(backup)
        log.info('伺服器新增菜品 #%d %s %d 元', dish['id'], name, price)
        return dish

    def set_price(self, dish_id, price):
        check_price(price)
        with self.lock:
            dish = self.find_dish(dish_id)
            backup = copy.deepcopy(self.menu)
            old_price = dish['price']
            dish['price'] = price
            self.save_menu(backup)
        log.info('伺服器修改菜品 #%d %s 價格：%d → %d 元', dish_id, dish['name'], old_price, price)
        return dish

    def remove_dish(self, dish_id):
        with self.lock:
            dish = self.find_dish(dish_id)
            if len(self.menu) == 1:
                raise ValueError('菜單至少要留一道菜')
            backup = copy.deepcopy(self.menu)
            self.menu.remove(dish)
            self.save_menu(backup)
        log.info('伺服器移除菜品 #%d %s（舊訂單不受影響）', dish_id, dish['name'])
        return dish

    def find_dish(self, dish_id):
        for dish in self.menu:
            if dish['id'] == dish_id:
                return dish
        raise ValueError('菜單上沒有編號 {} 的菜'.format(dish_id))

    def save_menu(self, backup):
        """存菜單檔；失敗就還原（呼叫的人要先拿到 self.lock）。"""
        try:
            save_json(self.menu_file, {'next_id': self.next_dish_id, 'dishes': self.menu})
        except OSError:
            # 新增菜品時 next_dish_id 已經加 1，失敗時一起還原
            if len(backup) < len(self.menu):
                self.next_dish_id -= 1
            self.menu = backup
            raise

    def menu_snapshot(self):
        with self.lock:
            return copy.deepcopy(self.menu)

    def orders_snapshot(self):
        with self.lock:
            return copy.deepcopy(self.order_data)

    def list_connections(self):
        with self.conn_lock:
            return [dict(entry['session']) for entry in self.connections.values()]

    def kick(self, conn_id):
        """踢掉一條連線。回傳是否找到這條連線。"""
        with self.conn_lock:
            entry = self.connections.get(conn_id)
            if entry is None:
                return False
            entry['session']['kicked'] = True
            sock = entry['sock']
        try:
            sock.shutdown(socket.SHUT_RDWR)   # 讓那條連線的 recv() 馬上結束
        except OSError:
            pass
        return True


def safe_text(value, limit=30):
    """把對方送來的內容變成「可以安全放進 log 和回覆」的短文字。

    一般的指令名稱原樣顯示；含換行、控制字元或怪字元的，改用跳脫後的寫法，
    避免有人在指令名稱裡塞換行，偽造出一行假的 log。
    """
    if isinstance(value, str) and value.isprintable() and len(value) <= limit:
        try:
            value.encode('utf-8')
            return value
        except UnicodeEncodeError:
            pass
    return ascii(value)[:limit + 10]


def create_listener(address):
    """建立伺服器 socket（課本 zen_utils.create_srv_socket 的改良版）。

    課本用 SO_REUSEADDR；在 Windows 上它允許「兩個伺服器同時佔用同一個埠號」，
    客戶端會被分到不同伺服器、訂單互相覆蓋。所以 Windows 改用 SO_EXCLUSIVEADDRUSE
    （同一個埠號只能有一個），其他系統沿用課本的設定。
    """
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.bind(address)
        listener.listen(64)
    except OSError:
        listener.close()
        raise
    print('Listening at {}'.format(listener.getsockname()), flush=True)
    return listener


def check_dish_name(name):
    name = name.strip()
    if not 1 <= len(name) <= 20:
        raise ValueError('品名要 1–20 個字')
    return name


def check_price(price):
    if not is_int(price) or not 0 <= price <= MAX_PRICE:
        raise ValueError('價格必須是 0–{} 的整數'.format(MAX_PRICE))


def who(session):
    """在 log 裡標示是誰：例如「3 號桌顧客(127.0.0.1:50123)」「廚師(127.0.0.1:50124)」。"""
    address = '{}:{}'.format(*session['address'][:2])
    role = session['role']
    if role == CUSTOMER:
        return '{} 號桌顧客({})'.format(session['table'], address)
    if role in (CHEF, COUNTER):
        return '{}({})'.format(ROLE_LABELS[role], address)
    return address


class ScreenSwitch(logging.Filter):
    """控制 log 要不要印在伺服器畫面上（pause / resume）。檔案永遠照寫。"""

    def __init__(self):
        super().__init__()
        self.enabled = True

    def filter(self, record):
        return self.enabled


class DailyFileHandler(logging.Handler):
    """把紀錄寫進每天一個的檔案：logs/server-2026-12-24.log。

    - 以每一筆紀錄發生的時間為準，過了半夜 12 點，下一筆就寫進新的一天的檔案
    - 同一天重開伺服器，接在原本的檔案後面寫，不會蓋掉
    - 每天最多寫 max_bytes：超過就在檔案裡留一行說明，當天後面的只顯示在畫面上，
      避免有人一直送請求、讓紀錄檔把硬碟塞爆（隔天恢復）
    - 半夜換檔時新檔案開不了（例如硬碟滿了）：提醒一次，當天的紀錄只顯示在畫面上
    - 舊的檔案全部保留，不會自動刪除
    logging 在呼叫 emit() 時已經幫忙上鎖，多條執行緒同時寫紀錄也不會互相干擾。
    """

    NOTE = '今天的紀錄已經超過'      # 說明那一行的開頭，重開時用來認出「今天已經滿了」

    def __init__(self, folder, max_bytes):
        super().__init__()
        self.folder = folder
        self.max_bytes = max_bytes
        self.stream = None
        self.day = None
        self.size = 0
        self.full = False
        self.closed = False
        # 啟動時就開好今天的檔案：開不了要馬上知道（丟出 OSError，main() 會顯示錯誤並停止）
        self._open(time.strftime('%Y-%m-%d'), at_startup=True)

    def path_for(self, day):
        return os.path.join(self.folder, 'server-{}.log'.format(day))

    def _open(self, day, at_startup=False):
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        self.day = day
        path = self.path_for(day)
        try:
            os.makedirs(self.folder, exist_ok=True)   # 資料夾被搬走、刪掉的話重新建立
            # newline='\n'：Windows 也只寫一個位元組的換行，算出來的大小才跟檔案一樣
            self.stream = open(path, 'a', encoding='utf-8', newline='\n')
            self.size = os.path.getsize(path)
        except OSError as e:
            if at_startup:
                raise
            self.full = True        # 當天只顯示在畫面上，不要每筆紀錄都重試、印錯誤
            sys.stderr.write('（無法開啟今天的紀錄檔 {}：{}；今天的紀錄只顯示在畫面上）\n'.format(path, e))
            return
        self.full = self.size >= self.max_bytes or self._ends_with_note(path)

    def _ends_with_note(self, path):
        """檔案最後一行是不是「已經超過上限」的說明（同一天重開時，不要再多寫）。"""
        with open(path, 'rb') as f:
            f.seek(max(0, self.size - 400))
            tail = f.read().decode('utf-8', errors='ignore').rstrip('\n')
        return tail.rsplit('\n', 1)[-1].startswith('（' + self.NOTE)

    def emit(self, record):
        if self.closed:
            return                  # 伺服器已經關閉紀錄檔：晚到的紀錄安靜略過
        try:
            day = time.strftime('%Y-%m-%d', time.localtime(record.created))
            if day != self.day:
                self._open(day)
            if self.full:
                return
            text = self.format(record) + '\n'
            size = len(text.encode('utf-8'))
            if self.size + size > self.max_bytes:
                text = '（{} {} MB 上限，之後的紀錄只顯示在畫面上；明天會開新的檔案）\n'.format(
                    self.NOTE, self.max_bytes // (1024 * 1024))
                size = len(text.encode('utf-8'))
                self.full = True
            self.stream.write(text)
            self.stream.flush()
            self.size += size
        except Exception:
            self.handleError(record)

    def close(self):
        self.acquire()
        try:
            self.closed = True
            if self.stream is not None:
                self.stream.close()
                self.stream = None
        finally:
            self.release()
        super().close()


class DroppingQueueHandler(logging.handlers.QueueHandler):
    """寫紀錄的執行緒只把紀錄放進排隊區就回去工作，不用等畫面或檔案真的寫完。

    為什麼：Windows 命令視窗被滑鼠點到時會進入「選取模式」，這時印到畫面上的東西會卡住。
    如果處理請求的執行緒直接印，就會卡在那裡，而且其他執行緒也要排隊等著印，整台伺服器就停了。
    排隊區滿了（畫面卡很久）就先略過，空出來之後補一行「略過了幾筆」，記憶體不會一直增加。
    """

    def __init__(self, log_queue):
        super().__init__(log_queue)
        self.dropped = 0

    def enqueue(self, record):
        # logging 呼叫這裡時已經上鎖；put_nowait 不會等，所以不會卡住
        try:
            if self.dropped:
                self.queue.put_nowait(logging.makeLogRecord({
                    'name': record.name, 'levelno': logging.WARNING, 'levelname': 'WARNING',
                    'msg': '（紀錄太多、來不及寫，略過了 {} 筆）'.format(self.dropped)}))
                self.dropped = 0
            self.queue.put_nowait(record)
        except queue.Full:
            self.dropped += 1


class LogWriter(threading.Thread):
    """專門把排隊區的紀錄寫到畫面（或檔案）的執行緒。畫面卡住時只有它在等，伺服器照常服務。"""

    def __init__(self, log_queue, handler):
        super().__init__(name='log-writer', daemon=True)
        self.log_queue = log_queue
        self.handler = handler

    def run(self):
        while True:
            record = self.log_queue.get()
            if record is None:              # stop() 放進來的結束記號
                return
            self.handler.handle(record)

    def stop(self, timeout, longest=30):
        """把排隊中的紀錄寫完再結束。回傳有沒有寫完。

        畫面還在慢慢印就繼續等；超過 timeout 秒都沒有進度（畫面卡住）才放棄，
        而且總共最多等 longest 秒。
        """
        give_up_at = time.monotonic() + longest
        try:
            self.log_queue.put(None, timeout=timeout)
        except queue.Full:
            return False
        left, last_progress = self.log_queue.qsize(), time.monotonic()
        while self.is_alive():
            self.join(0.1)
            now = time.monotonic()
            if self.log_queue.qsize() < left:
                left, last_progress = self.log_queue.qsize(), now
            if now - last_progress > timeout or now > give_up_at:
                break
        return not self.is_alive()


_log_pipes = []      # setup_logging() 建立的 (logger, 排隊處理器, 寫紀錄的執行緒)
_log_writers = []    # 所有啟動過的寫紀錄執行緒（結束程式前檢查有沒有卡住的）
_log_stuck = False   # 結束時有沒有紀錄卡住寫不完（例如畫面卡住）


def setup_logging(screen=None, log_dir=LOG_DIR, queue_size=LOG_QUEUE_SIZE, logger=None):
    """log 同時印在畫面上，也存到每天一個的紀錄檔（logs/ 資料夾）。回傳控制畫面輸出的開關。

    畫面和檔案各有自己的排隊區和寫紀錄的執行緒：畫面卡住時，檔案照常記錄，伺服器也照常服務。
    screen、log_dir、logger 是給測試用的（預設：印到 stderr、logs 資料夾、最上層的 logger）。
    """
    switch = ScreenSwitch()
    screen_handler = logging.StreamHandler(screen)
    screen_handler.addFilter(switch)
    file_handler = DailyFileHandler(log_dir, LOG_MAX_BYTES_PER_DAY)   # 開不了檔會在這裡丟出 OSError
    formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s')
    logger = logger if logger is not None else logging.getLogger()
    logger.setLevel(logging.INFO)
    for target in (screen_handler, file_handler):
        target.setFormatter(formatter)
        log_queue = queue.Queue(maxsize=queue_size)
        writer = LogWriter(log_queue, target)
        writer.start()
        _log_writers.append(writer)
        queue_handler = DroppingQueueHandler(log_queue)
        logger.addHandler(queue_handler)
        _log_pipes.append((logger, queue_handler, writer))
    return switch


def stop_logging(timeout=2):
    """把排隊中的紀錄寫完、關閉畫面和檔案（伺服器結束前呼叫）。畫面卡住的話最多等 timeout 秒。
    回傳是不是全部寫完。"""
    global _log_stuck
    all_done = True
    while _log_pipes:
        logger, queue_handler, writer = _log_pipes.pop()
        logger.removeHandler(queue_handler)
        if writer.stop(timeout):
            writer.handler.close()
        else:
            all_done = False        # 這個寫紀錄的執行緒卡在畫面上：不關它，結束時也不等它
    if not all_done:
        _log_stuck = True
    return all_done


ENABLE_MOUSE_INPUT = 0x0010        # 滑鼠動作交給程式（不關的話，滾輪會捲不動視窗）
ENABLE_QUICK_EDIT_MODE = 0x0040     # Windows 命令視窗的「快速編輯」：滑鼠一點就進入選取模式
ENABLE_EXTENDED_FLAGS = 0x0080      # 要一起設定這個，Windows 才會套用上面那個設定


def without_quick_edit(mode):
    """把命令視窗的設定值改成「關掉快速編輯和滑鼠輸入」，其他設定不變。
    兩個都關，滑鼠就只用來捲動視窗，不會選取文字，也不會把滑鼠動作送給伺服器。"""
    return (mode | ENABLE_EXTENDED_FLAGS) & ~(ENABLE_QUICK_EDIT_MODE | ENABLE_MOUSE_INPUT)


def disable_quick_edit():
    """Windows：關掉伺服器命令視窗的「快速編輯（選取）模式」，回傳 (還原用的函式, 有沒有改)。

    滑鼠點到命令視窗時，Windows 會進入選取模式（標題出現「選取」），畫面輸出會暫停。
    關掉之後就不會因為點到視窗而卡住畫面。不是 Windows、或不是一般的命令視窗
    （例如輸入被導向檔案）就什麼都不做。用 Python 內建的 ctypes 呼叫 Windows 的設定功能。
    """
    def nothing():
        pass
    if os.name != 'nt':
        return nothing, False
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        handle = kernel32.GetStdHandle(-10 & 0xFFFFFFFF)      # STD_INPUT_HANDLE（鍵盤輸入）
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return nothing, False
        original = mode.value
        if original & ENABLE_QUICK_EDIT_MODE == 0:
            return nothing, False                            # 本來就沒開
        if not kernel32.SetConsoleMode(handle, without_quick_edit(original)):
            return nothing, False
        return (lambda: kernel32.SetConsoleMode(handle, original)), True
    except Exception:            # 任何問題都不影響伺服器啟動
        return nothing, False


def main():
    """啟動伺服器。正常結束回傳 0，啟動失敗回傳 1（給作業系統的結束碼）。"""
    from server_console import ServerConsole

    address = zen_utils.parse_command_line('點餐與管理系統 — 伺服器')
    # 先鎖資料夾、再開 log 檔：第二個伺服器被拒絕時，不會去動第一個伺服器正在寫的 log
    try:
        data_lock = lock_data_dir(DATA_DIR)   # 同一份資料只能開一個伺服器
    except RuntimeError as e:
        print('錯誤：{}'.format(e), file=sys.stderr)
        return 1
    restore_console = None
    try:
        try:
            switch = setup_logging()
        except OSError as e:
            print('錯誤：無法開啟 log 檔（紀錄檔資料夾 {}）：{}'.format(LOG_DIR, e), file=sys.stderr)
            return 1
        restore_console, changed = disable_quick_edit()
        if changed:
            log.info('已關閉這個視窗的滑鼠選取功能，避免點到視窗時畫面卡住（伺服器關閉後會恢復）')
        try:
            server = OrderServer()
        except Exception as e:     # 資料檔格式錯誤（ValueError）、讀不到檔案（OSError）等
            log.error('讀取資料失敗：%s', e)
            return 1
        try:
            listener = create_listener(address)
        except OSError as e:
            log.error('無法在 %s:%s 開啟伺服器：%s（埠號可能已被占用，或已經有一個伺服器開著）',
                      address[0], address[1], e)
            return 1
        if not run_server(server, listener, switch, ServerConsole):
            # 還有操作卡住沒做完：為了保護資料，不放開資料夾鎖，直接結束程式。
            # 程式完全結束後作業系統才會釋放鎖，所以不會有另一個伺服器同時寫入；
            # 存檔是「先寫暫存檔再替換」，就算被中斷，訂單檔也不會只剩半份。
            log.error('為了保護資料，不放開資料夾鎖，直接結束程式')
            stop_logging()
            if restore_console is not None:
                restore_console()
            os._exit(1)
        return 0
    finally:
        # 每一步都包在 try/finally 裡：就算中途又按了 Ctrl+C，後面的步驟也照樣做
        try:
            stop_logging()         # 把排隊中的紀錄寫完再結束
        finally:
            try:
                if restore_console is not None:
                    restore_console()
            finally:
                data_lock.close()  # 最後才放開資料夾鎖


def run_server(server, listener, switch, console_class):
    """伺服器開著的期間：背景接受連線，前景讀主控台指令；結束時好好關閉。"""
    accept_thread = threading.Thread(target=server.serve_forever, args=(listener,), daemon=True)
    accept_thread.start()
    log.info('伺服器啟動，菜單 %d 項、訂單 %d 筆。輸入 help 看管理指令，輸入 quit 或按 Ctrl+C 關閉。',
             len(server.menu), len(server.order_data['orders']))
    try:
        if not console_class(server, switch).run():
            # 沒有鍵盤可以輸入（例如被放在背景執行），伺服器照常服務，直到按 Ctrl+C
            log.info('主控台沒有輸入，伺服器繼續運作；按 Ctrl+C 關閉。')
            while accept_thread.is_alive():
                accept_thread.join(0.5)
        log.info('伺服器關閉')
    except KeyboardInterrupt:
        log.info('伺服器關閉（Ctrl+C）')
    finally:
        if threading.current_thread() is threading.main_thread():
            # 關閉途中再按 Ctrl+C 不會跳過等待，只提醒正在關閉
            signal.signal(signal.SIGINT, lambda signum, frame: print('正在關閉，請稍候…'))
        server.stop()                      # 1. 不再接受新連線、新請求
        accept_thread.join(timeout=2)
        if accept_thread.is_alive():
            log.warning('接受連線的執行緒沒有在 2 秒內結束')
        listener.close()
        finished = server.shutdown()       # 2. 等正在處理的操作做完、連線都結束
    return finished


if __name__ == '__main__':
    exit_code = 1
    try:
        exit_code = main()
    finally:
        # 畫面卡住、還有紀錄印不出來（包括收尾時又被 Ctrl+C 打斷）：訂單和紀錄檔都已經存好了，
        # 直接結束，不然 Python 結束前會一直等畫面（就是「打 quit 卻關不掉」）
        if _log_stuck or any(writer.is_alive() for writer in _log_writers):
            os._exit(exit_code)
    sys.exit(exit_code)
