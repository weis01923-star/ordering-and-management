"""
三個客戶端（顧客、廚師、櫃檯）共用的程式：連線、送出請求、印出表格。
"""

import socket
import sys
import unicodedata

from protocol import MessageReader, ProtocolError, send_message


class ConnectionLost(Exception):
    """和伺服器的連線中斷了。"""


class ServerConnection:
    """一條連到伺服器的 TCP 連線，用 request() 一問一答。"""

    def __init__(self, address, timeout=10):
        # timeout：伺服器超過 10 秒沒回應就當作連線有問題
        self.sock = socket.create_connection(address, timeout=timeout)
        self.reader = MessageReader(self.sock)

    def request(self, cmd, **fields):
        """送出一個指令，等伺服器回覆，回傳回覆的 dict。"""
        message = {'cmd': cmd}
        message.update(fields)
        try:
            send_message(self.sock, message)
            return self.reader.read_message()
        except (EOFError, OSError, ProtocolError) as e:
            raise ConnectionLost('和伺服器的連線中斷了（{}）'.format(e))

    def close(self):
        self.sock.close()


def connect_or_exit(address):
    """連線到伺服器；連不上就印出原因並結束程式。"""
    try:
        return ServerConnection(address)
    except OSError as e:
        print('連不上伺服器 {}:{}（{}）'.format(address[0], address[1], e))
        print('請確認：1. 伺服器已經開啟  2. IP 和埠號正確  3. 防火牆沒有擋住')
        sys.exit(1)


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


# ---------- 畫面顯示 ----------

def display_width(text):
    """字串在終端機上佔幾格（中文字佔 2 格，英數字佔 1 格）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ('F', 'W') else 1
               for ch in str(text))


def pad(text, width):
    """在字串右邊補空白，補到指定寬度（中英混合也能對齊）。"""
    text = str(text)
    return text + ' ' * max(0, width - display_width(text))


def print_table(headers, rows):
    """印出對齊的表格。"""
    widths = [display_width(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], display_width(cell))
    line = '  '.join(pad(h, w) for h, w in zip(headers, widths))
    print(line)
    print('-' * display_width(line))
    for row in rows:
        print('  '.join(pad(cell, w) for cell, w in zip(row, widths)))
