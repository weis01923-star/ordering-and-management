"""
點餐與管理系統 — 伺服器

用法：
    python server.py 127.0.0.1          只讓這台電腦自己連（單機測試用）
    python server.py 0.0.0.0            讓同一個網路的其他電腦也能連
    python server.py 0.0.0.0 -p 1060    指定埠號（預設 1060）

按 Ctrl+C 關閉伺服器。

目前完成：步驟 1（查看菜單）。
"""

import json
import logging
import os
import socket
import threading

import zen_utils
from protocol import MessageReader, MessageTooLong, ProtocolError, send_message

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, 'data')
LOG_FILE = os.path.join(BASE_DIR, 'server.log')

log = logging.getLogger('server')


def error_reply(message):
    return {'ok': False, 'error': message}


def load_menu(path):
    """讀取菜單檔，並檢查格式是否正確。"""
    with open(path, encoding='utf-8') as f:
        menu = json.load(f)
    if not isinstance(menu, list):
        raise ValueError('{} 的內容必須是清單 [...]'.format(path))
    for item in menu:
        if not (isinstance(item, dict)
                and isinstance(item.get('id'), int)
                and isinstance(item.get('name'), str)
                and isinstance(item.get('price'), int)
                and item['price'] >= 0):
            raise ValueError('{} 裡有格式錯誤的品項：{}'.format(path, item))
    return menu


class OrderServer:
    """伺服器本體：保存資料，並替每個連進來的客戶端開一條執行緒服務。"""

    def __init__(self, data_dir=DATA_DIR):
        self.data_dir = data_dir
        # 多條執行緒會同時讀寫共用資料，用鎖（Lock）確保一次只有一條在改
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.menu = load_menu(os.path.join(data_dir, 'menu.json'))
        # 指令名稱 → 處理函式
        self.handlers = {
            'MENU': self.cmd_menu,
        }

    # ---------- 連線管理 ----------

    def serve_forever(self, listener):
        """不斷接受新連線，每個連線交給一條新的執行緒處理。

        課本的 accept_connections_forever() 一次只能服務一個人，
        第二個人會卡住；這裡改成每人一條執行緒，三台客戶端才能同時連線。
        """
        # 每 1 秒醒來一次檢查是否要關閉；
        # 否則在 Windows 上 accept() 會一直卡住，按 Ctrl+C 也關不掉
        listener.settimeout(1.0)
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
        log.info('連線進來：%s:%s', *address)
        reader = MessageReader(sock)
        try:
            while True:
                try:
                    request = reader.read_message()
                except MessageTooLong as e:
                    log.warning('%s:%s 送來過長訊息，強制斷線（%s）', address[0], address[1], e)
                    send_message(sock, error_reply('訊息太長，連線已關閉'))
                    break
                except ProtocolError as e:
                    log.warning('%s:%s 送來格式錯誤的訊息', *address)
                    send_message(sock, error_reply(str(e)))
                    continue

                log.info('%s:%s 要求 %s', address[0], address[1], request.get('cmd'))
                send_message(sock, self.dispatch(request))
        except EOFError:
            log.info('已離線：%s:%s', *address)
        except OSError as e:
            log.warning('%s:%s 連線異常：%s', address[0], address[1], e)
        finally:
            sock.close()

    def dispatch(self, request):
        """依照 cmd 找到對應的處理函式。"""
        cmd = request.get('cmd')
        handler = self.handlers.get(cmd)
        if handler is None:
            return error_reply('未知的指令：{}'.format(cmd))
        try:
            return handler(request)
        except Exception:
            log.exception('處理指令 %s 時發生錯誤', cmd)
            return error_reply('伺服器內部錯誤')

    # ---------- 各指令 ----------

    def cmd_menu(self, request):
        """MENU：回傳整份菜單。"""
        with self.lock:
            items = [dict(item) for item in self.menu]
        return {'ok': True, 'menu': items}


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
    log.info('伺服器啟動，菜單共 %d 項。按 Ctrl+C 關閉。', len(server.menu))
    try:
        server.serve_forever(listener)
    except KeyboardInterrupt:
        log.info('伺服器關閉（Ctrl+C）')
    finally:
        listener.close()


if __name__ == '__main__':
    main()
