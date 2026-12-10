"""
協定（protocol）：伺服器和客戶端事先約好的「講話格式」。

每一則訊息 = 一個 JSON 物件，用 UTF-8 編碼，最後加一個換行字元 '\\n' 當結尾。

    客戶端 → 伺服器： {"cmd": "MENU"}
    伺服器 → 客戶端： {"ok": true, "menu": [{"id": 1, "name": "牛肉麵", "price": 120}, ...]}
    出錯時：          {"ok": false, "error": "錯誤原因"}

和課本 zen_utils.py 的 recv_until() 相比，改良了四點：
1. 結尾符號：課本用 '?' 當結尾，但訊息內容本身也可能有 '?'。
   JSON 會把內容裡的換行寫成 \\n 兩個字元，所以真正的換行只會出現在訊息結尾，不會切錯。
2. 訊息邊界：課本一次 recv() 收到兩則訊息時會黏成一則；
   這裡用緩衝區（buffer）暫存，每次只切出一則完整訊息，剩下的留給下一次。
3. 長度上限：課本沒有上限，對方一直送不帶結尾的資料就會吃光記憶體；
   這裡超過 MAX_MESSAGE_BYTES 就拒絕。
4. 時間上限：課本會永遠等下去；伺服器端可以設定「閒置多久斷線」
   和「一則訊息開始傳之後，多久內要傳完」，防止連上來卻不講完話的連線佔住資源。

指令一覽：

    指令        誰能用              要送的欄位                              成功時回覆的欄位
    ----------  ------------------  --------------------------------------  ------------------
    MENU        任何人               （無）                                   menu
    HELLO       任何人               顧客：role="customer", table=桌號         role, table
                                     廚師／櫃檯：role="chef"/"counter",
                                     password=密碼
    ORDER       顧客                 items=[{"id": 菜品編號, "qty": 數量}]      order
    MY_ORDERS   顧客                 （無）                                   orders（只有這桌這一輪的）
    LIST_ORDERS 廚師、櫃檯            （無）                                   orders（櫃檯另有 paid_total）
    MARK_DONE   廚師                 id=訂單編號                               order
    PAY         櫃檯                 id=訂單編號                               order, table_settled
    VOID        櫃檯                 id=訂單編號                               order, table_settled
    HIDE        廚師、櫃檯            id=訂單編號                               id

每條連線要先用 HELLO 報身分，伺服器才會讓它用該角色的指令。

ORDER 的每個品項可以再附上顧客確認時看到的 "name" 和 "price"。
如果菜單在這之間被改了，伺服器會回覆 {"ok": false, "menu_changed": true, "error": "..."}，
客戶端就重新顯示最新的明細，請顧客再確認一次，避免「看到 120 元、卻被收 130 元」。

「一輪」= 一組客人從這桌第一次點餐開始，到全部結清（沒有待製作、待結帳的訂單，
而且至少結帳過一張）為止。顧客的 MY_ORDERS 只看得到這一輪，看不到上一組客人的訂單。
結清時 PAY／VOID 的回覆會帶 "table_settled": true；之後這桌顧客的下一個請求會收到
{"ok": false, "checked_out": true, "error": "..."}，伺服器回覆後就關閉那條連線。
"""

import json
import socket
import time

ENCODING = 'utf-8'
DELIMITER = b'\n'
MAX_MESSAGE_BYTES = 64 * 1024   # 一則訊息最多 64 KB
RECV_SIZE = 4096

# ---------- 伺服器和客戶端共用的規則 ----------

MIN_TABLE, MAX_TABLE = 1, 20      # 桌號範圍
MIN_QTY, MAX_QTY = 1, 20          # 每道菜的數量範圍
MAX_ITEMS_PER_ORDER = 20          # 一張訂單最多幾道不同的菜

# 角色
CUSTOMER, CHEF, COUNTER = 'customer', 'chef', 'counter'
ROLE_LABELS = {CUSTOMER: '顧客', CHEF: '廚師', COUNTER: '櫃檯'}

# 訂單狀態：程式裡用英文代碼，畫面上顯示中文
PENDING, DONE, PAID, VOID = 'PENDING', 'DONE', 'PAID', 'VOID'
STATUS_LABELS = {
    PENDING: '待製作',
    DONE: '已完成',
    PAID: '已結帳',
    VOID: '已作廢',
}

# 廚師、櫃檯各自可以「刪除（隱藏）」哪些狀態的訂單；還沒處理完的不能刪
HIDEABLE = {
    CHEF: (DONE, PAID, VOID),
    COUNTER: (PAID, VOID),
}


def describe_items(items):
    """把訂單品項寫成一行文字，例如「牛肉麵 x2、紅茶 x1」。"""
    return '、'.join('{} x{}'.format(item['name'], item['qty']) for item in items)


class ProtocolError(Exception):
    """對方送來的資料不符合協定格式（例如不是 JSON）。"""


class MessageTooLong(ProtocolError):
    """訊息超過長度上限。"""


class ReadTimeout(Exception):
    """等太久：閒置超過時間，或一則訊息沒有在時間內傳完。"""


class NothingYet(Exception):
    """定期醒來看看（poll_interval）時還沒有新訊息。不是錯誤，可以再繼續等。"""


def encode_message(obj):
    """把 dict 轉成要送出的 bytes（JSON + 換行）。

    errors='replace'：萬一內容裡有無法編碼的怪字元（例如對方故意送來的），
    換成 ? 送出，而不是讓程式當掉。
    """
    text = json.dumps(obj, ensure_ascii=False)
    return text.encode(ENCODING, 'replace') + DELIMITER


def decode_message(raw):
    """把收到的一行 bytes（不含換行）轉回 dict。"""
    try:
        obj = json.loads(raw.decode(ENCODING))
    except (UnicodeDecodeError, ValueError):
        raise ProtocolError('格式錯誤：不是合法的 JSON 訊息')
    except RecursionError:
        # 例如三萬層的 [[[[...，Python 解析時會超過遞迴上限
        raise ProtocolError('格式錯誤：括號層數太多')
    if not isinstance(obj, dict):
        raise ProtocolError('格式錯誤：訊息必須是 JSON 物件 {...}')
    return obj


def send_message(sock, obj):
    """送出一則訊息。"""
    sock.sendall(encode_message(obj))


class MessageReader:
    """從 socket 一次讀出一則完整訊息（zen_utils.recv_until 的改良版）。

    idle_timeout：還沒收到任何資料時最多等幾秒（None = 一直等）
    message_timeout：一則訊息開始傳之後，最多幾秒要傳完（None = 不限制）
    deadline：絕對期限（time.monotonic() 的時間點），不論如何都不能等超過它
    poll_interval：還沒收到任何資料時，每隔幾秒醒來一次（丟出 NothingYet），
        讓伺服器可以檢查「要不要關閉、有沒有被踢」。在 Windows 上，從別的執行緒
        沒辦法可靠地叫醒正在 recv() 的執行緒，所以用這種「定期醒來」的方式。
    都沒設定時完全不動 socket 本身的逾時設定（客戶端用這種）。
    """

    def __init__(self, sock, max_bytes=MAX_MESSAGE_BYTES,
                 idle_timeout=None, message_timeout=None):
        self.sock = sock
        self.max_bytes = max_bytes
        self.buffer = b''
        self.idle_timeout = idle_timeout
        self.message_timeout = message_timeout
        self.deadline = None
        self.poll_interval = None
        self.manage_timeouts = idle_timeout is not None or message_timeout is not None

    def read_message(self):
        """讀出下一則訊息並回傳 dict。

        對方關閉連線時丟出 EOFError；
        格式錯誤丟出 ProtocolError（這一行已被丟棄，可以繼續讀下一則）；
        太長丟出 MessageTooLong、等太久丟出 ReadTimeout（這兩種應該直接斷線）。
        """
        started = time.monotonic() if self.buffer else None
        while True:
            index = self.buffer.find(DELIMITER)
            if index >= 0:
                raw = self.buffer[:index]
                self.buffer = self.buffer[index + 1:]
                if len(raw) > self.max_bytes:
                    raise MessageTooLong('訊息超過 {} bytes'.format(self.max_bytes))
                return decode_message(raw)

            if len(self.buffer) > self.max_bytes:
                raise MessageTooLong('訊息超過 {} bytes'.format(self.max_bytes))

            just_polling = False
            if self.manage_timeouts:
                timeout, just_polling = self._timeout_for_next_recv(started)
                self.sock.settimeout(timeout)
            try:
                data = self.sock.recv(RECV_SIZE)
            except socket.timeout:
                if just_polling and not self.buffer:
                    raise NothingYet()
                if self.buffer:
                    raise ReadTimeout('一則訊息沒有在時間內傳完')
                raise ReadTimeout('等待逾時')
            if not data:
                if self.buffer:
                    raise EOFError('連線在訊息傳到一半時被關閉')
                raise EOFError('對方已關閉連線')
            if started is None:
                started = time.monotonic()
            self.buffer += data

    def _timeout_for_next_recv(self, started):
        """這次 recv() 最多等幾秒，以及「時間到」是不是只是定期醒來看看。

        已經超過期限就直接丟出 ReadTimeout。
        """
        now = time.monotonic()
        limits = []           # (秒數, 是不是只是定期醒來)
        if self.buffer:
            if self.message_timeout is not None:
                limits.append((started + self.message_timeout - now, False))
        else:
            if self.idle_timeout is not None:
                limits.append((self.idle_timeout, False))
            if self.poll_interval is not None:
                limits.append((self.poll_interval, True))
        if self.deadline is not None:
            limits.append((self.deadline - now, False))
        if not limits:
            return None, False
        remaining, just_polling = min(limits)
        if remaining <= 0:
            raise ReadTimeout('一則訊息沒有在時間內傳完' if self.buffer else '等待逾時')
        return remaining, just_polling
