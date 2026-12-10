"""
三個客戶端（顧客、廚師、櫃檯）共用的程式：連線、送出請求、讀取輸入、印出表格。
"""

import contextlib
import getpass
import signal
import socket
import sys
import threading
import time
import unicodedata

from protocol import (ROLE_LABELS, STATUS_LABELS, MessageReader, ProtocolError,
                      ReadTimeout, describe_items, send_message)


# 客戶端可以收的回覆上限。伺服器的回覆是可信任的，訂單多的時候清單會很長，
# 所以比伺服器收訊息的 64 KB 上限大很多（約可容納數萬張訂單）。
CLIENT_MAX_REPLY_BYTES = 16 * 1024 * 1024


class ConnectionLost(Exception):
    """和伺服器的連線中斷了。"""


class CannotConnect(ConnectionLost):
    """連不上伺服器（伺服器沒開、IP 或埠號錯、被防火牆擋住）。"""


class CheckedOut(Exception):
    """這桌已經結帳完成，伺服器不再接受這位顧客的操作（連線也已經關閉）。"""


# 客戶端分不出斷線的原因（被踢、伺服器關閉、網路問題看起來都一樣），所以列出可能的原因，
# 不顯示作業系統的原始錯誤（例如 Windows 的 [WinError 10053]），使用者看不懂。
LOST_MESSAGE = '和伺服器的連線中斷了（可能是被伺服器中斷連線、伺服器已關閉，或網路斷線）'


# 只是查詢、不會改資料的指令：途中按 Ctrl+C 可以直接取消
READ_ONLY_COMMANDS = {'MENU', 'MY_ORDERS', 'LIST_ORDERS', 'HELLO'}


class CtrlCState:
    pressed = False
    previous = None


@contextlib.contextmanager
def capture_ctrl_c():
    """一問一答進行中按 Ctrl+C：先記下來，不要立刻中斷。

    如果在「送出問題、還沒收到答案」的瞬間直接中斷，伺服器的答案會留在連線裡，
    下一次提問就會收到上一題的答案（問答錯位）。收完答案之後怎麼處理，由 request() 決定。
    """
    state = CtrlCState()
    if threading.current_thread() is not threading.main_thread():
        yield state
        return

    def remember(signum, frame):
        state.pressed = True

    state.previous = signal.signal(signal.SIGINT, remember)
    try:
        yield state
    finally:
        signal.signal(signal.SIGINT, state.previous)


class ServerConnection:
    """一條連到伺服器的 TCP 連線，用 request() 一問一答。"""

    def __init__(self, address, timeout=10, connect=True):
        # timeout：伺服器超過 10 秒沒回應就當作連線有問題
        # connect=False：先不連線，等 hello() 報到時才連（三個客戶端程式都這樣用）
        self.address = address
        self.timeout = timeout
        # 修改類操作途中按了 Ctrl+C、但伺服器已經做完：先讓畫面顯示結果，回到選單時再提醒
        self.ctrl_c_pending = False
        self.sock = None
        if connect:
            self.open()

    def open(self):
        self.sock = socket.create_connection(self.address, timeout=self.timeout)
        self.reader = MessageReader(self.sock, max_bytes=CLIENT_MAX_REPLY_BYTES)

    def request(self, cmd, **fields):
        """送出一個指令，等伺服器回覆，回傳回覆的 dict。"""
        message = {'cmd': cmd}
        message.update(fields)
        with capture_ctrl_c() as ctrl_c:
            reply = self._exchange(message)
        if reply.get('checked_out'):
            # 結帳後伺服器會關掉這條連線；不管途中有沒有按 Ctrl+C，都直接結束點餐
            self.close()
            raise CheckedOut(reply.get('error', '這桌已經結帳完成'))
        if ctrl_c.pressed:
            self.handle_ctrl_c(cmd, reply, ctrl_c.previous)
        return reply

    def handle_ctrl_c(self, cmd, reply, previous):
        """問答途中按了 Ctrl+C，答案收完之後決定怎麼處理。"""
        if callable(previous) and previous is not signal.default_int_handler:
            previous(signal.SIGINT, None)      # 例如自動刷新模式：只是設定「該停了」
        elif previous == signal.SIG_IGN:
            pass
        elif cmd in READ_ONLY_COMMANDS or not reply.get('ok'):
            raise KeyboardInterrupt            # 沒有改到任何資料：直接取消
        else:
            # 伺服器已經改了資料（例如訂單成立、已結帳）：不能說「已取消」，
            # 讓畫面照常顯示結果，回到選單時再提醒
            self.ctrl_c_pending = True

    def _exchange(self, message):
        if self.sock is None:
            raise ConnectionLost('還沒有連上伺服器')
        try:
            send_message(self.sock, message)
            return self.reader.read_message()
        except ReadTimeout:
            raise ConnectionLost('伺服器超過 {} 秒沒有回應，連線已中斷'.format(self.timeout))
        except (EOFError, OSError, ProtocolError) as e:
            raise ConnectionLost(LOST_MESSAGE) from e

    def hello(self, **fields):
        """報身分（HELLO），每次都用一條新的連線。

        伺服器規定「連上後 15 秒內要報到」，所以客戶端等使用者打完桌號或密碼才連線；
        報到失敗（例如密碼打錯）就先斷開，等使用者重新輸入完再連。
        這樣不會佔著連線等人打字，伺服器也不會因為「太久沒報到」跳出警告。
        """
        self.close()
        try:
            self.open()
        except OSError as e:
            raise CannotConnect(
                '連不上伺服器 {}:{}（{}）\n'
                '請確認：1. 伺服器已經開啟  2. IP 和埠號正確  3. 防火牆沒有擋住'.format(
                    self.address[0], self.address[1], e))
        reply = self.request('HELLO', **fields)
        if not reply.get('ok'):
            self.close()
        return reply

    def close(self):
        if self.sock is not None:
            self.sock.close()
            self.sock = None


def change_request(conn, cmd, show_result, **fields):
    """送出會改資料的請求（點餐、結帳、作廢、標記完成、刪除），並用 show_result 把結果印出來。

    從「送出」到「結果印在畫面上」這整段，Ctrl+C 都先記下來、不打斷：
    伺服器已經做了的事，一定要讓使用者看到，免得以為沒成功又做一次。
    結束後：伺服器有做 → 回到選單時提醒；伺服器沒做（被拒絕）→ 當作取消。
    """
    with capture_ctrl_c() as ctrl_c:
        reply = conn.request(cmd, **fields)
        show_result(reply)
    if ctrl_c.pressed:
        if reply.get('ok'):
            conn.ctrl_c_pending = True
        else:
            raise KeyboardInterrupt
    return reply


def remind_ctrl_c(conn):
    """回到選單時，如果剛才的操作途中有按 Ctrl+C，告訴使用者操作其實已經完成。"""
    if conn.ctrl_c_pending:
        conn.ctrl_c_pending = False
        print('（收到 Ctrl+C：剛才的操作已經完成，結果如上，已回到選單）')


# ---------- 讀取使用者輸入 ----------

def ask_int(prompt, minimum, maximum):
    """一直問到使用者輸入 minimum–maximum 之間的整數為止。"""
    while True:
        text = input(prompt).strip()
        try:
            value = int(text)
        except ValueError:
            print('請輸入數字')
            continue
        if minimum <= value <= maximum:
            return value
        print('請輸入 {}–{} 之間的數字'.format(minimum, maximum))


def ask_yes_no(prompt):
    """問是或否，輸入 y 回傳 True，n 回傳 False。"""
    while True:
        text = input(prompt).strip().lower()
        if text in ('y', 'yes'):
            return True
        if text in ('n', 'no'):
            return False
        print('請輸入 y 或 n')


def ask_password(prompt):
    """輸入密碼。在真的終端機上，打的字會顯示成 *（Python 3.14 起才有這個功能，
    舊版完全不顯示）；自動測試時改用一般輸入。"""
    if not sys.stdin.isatty():
        return input(prompt)
    if sys.version_info >= (3, 14):
        return getpass.getpass(prompt, echo_char='*')
    return getpass.getpass(prompt)


def ask_order_id(prompt):
    """輸入訂單編號，0 代表取消。"""
    return ask_int(prompt, 0, 10 ** 9)


# ---------- 廚師、櫃檯共用 ----------

def staff_login(conn, role):
    """廚師或櫃檯輸入密碼登入，直到成功為止。"""
    label = ROLE_LABELS[role]
    while True:
        password = ask_password('請輸入{}密碼> '.format(label))
        reply = conn.hello(role=role, password=password)
        if reply.get('ok'):
            print('已連線到伺服器 {}:{}'.format(*conn.address))
            print('登入成功，{}你好！'.format(label))
            return
        print('登入失敗：{}'.format(reply.get('error')))
        if reply.get('error') == '密碼錯誤':
            print('（請確認輸入法是英文、Caps Lock 沒有開）')


def fetch_orders(conn):
    """向伺服器要訂單清單（LIST_ORDERS），回傳整個回覆；失敗時印出原因並回傳 None。"""
    reply = conn.request('LIST_ORDERS')
    if not reply.get('ok'):
        print('錯誤：{}'.format(reply.get('error')))
        return None
    return reply


def print_orders(orders, show_total, new_ids=()):
    """印出訂單表格；new_ids 裡的訂單會標上「新」。"""
    rows = []
    for order in orders:
        mark = ' 新' if order['id'] in new_ids else ''
        row = ['#{}{}'.format(order['id'], mark),
               '{} 號桌'.format(order['table']),
               order['created_at'][11:16],
               describe_items(order['items'])]
        if show_total:
            row.append(order['total'])
        row.append(STATUS_LABELS.get(order['status'], order['status']))
        rows.append(row)
    headers = ['訂單', '桌號', '時間', '品項'] + (['金額'] if show_total else []) + ['狀態']
    print_table(headers, rows)


def watch(refresh, interval=3):
    """自動刷新：每 interval 秒呼叫一次 refresh()，直到使用者按 Ctrl+C。

    這裡把 Ctrl+C 改成「只設一個旗標」，等這一輪問完伺服器才停，
    避免在送出請求、還沒收到回覆的瞬間中斷，讓之後的一問一答對不上。
    """
    stop = []

    def on_ctrl_c(signum, frame):
        stop.append(True)

    previous = signal.signal(signal.SIGINT, on_ctrl_c)
    print('\n自動刷新中（每 {} 秒），按 Ctrl+C 回到選單'.format(interval))
    try:
        while not stop:
            refresh()
            deadline = time.monotonic() + interval
            while not stop and time.monotonic() < deadline:
                time.sleep(0.1)
    finally:
        signal.signal(signal.SIGINT, previous)
    print('\n已停止自動刷新')


# ---------- 畫面顯示 ----------

def display_width(text):
    """字串在終端機上佔幾格（中文字佔 2 格，英數字佔 1 格）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ('F', 'W') else 1
               for ch in str(text))


def pad(text, width):
    """在字串右邊補空白，補到指定寬度（中英混合也能對齊）。"""
    text = str(text)
    return text + ' ' * max(0, width - display_width(text))


def format_table(headers, rows):
    """把表格排成對齊的文字。"""
    widths = [display_width(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], display_width(cell))
    header_line = '  '.join(pad(h, w) for h, w in zip(headers, widths))
    lines = [header_line, '-' * display_width(header_line)]
    for row in rows:
        lines.append('  '.join(pad(cell, w) for cell, w in zip(row, widths)))
    return '\n'.join(lines)


def print_table(headers, rows):
    """印出對齊的表格。"""
    print(format_table(headers, rows))
