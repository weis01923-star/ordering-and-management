"""
協定（protocol）：伺服器和客戶端事先約好的「講話格式」。

每一則訊息 = 一個 JSON 物件，用 UTF-8 編碼，最後加一個換行字元 '\\n' 當結尾。

    客戶端 → 伺服器： {"cmd": "MENU"}
    伺服器 → 客戶端： {"ok": true, "menu": [{"id": 1, "name": "牛肉麵", "price": 120}, ...]}
    出錯時：          {"ok": false, "error": "錯誤原因"}

和課本 zen_utils.py 的 recv_until() 相比，改良了三點：
1. 結尾符號：課本用 '?' 當結尾，但訊息內容本身也可能有 '?'。
   JSON 會把內容裡的換行寫成 \\n 兩個字元，所以真正的換行只會出現在訊息結尾，不會切錯。
2. 訊息邊界：課本一次 recv() 收到兩則訊息時會黏成一則；
   這裡用緩衝區（buffer）暫存，每次只切出一則完整訊息，剩下的留給下一次。
3. 長度上限：課本沒有上限，對方一直送不帶結尾的資料就會吃光記憶體；
   這裡超過 MAX_MESSAGE_BYTES 就拒絕。

指令一覽（目前已完成的）：

    指令        誰能用        要送的欄位                         成功時回覆的欄位
    ---------  ------------  ---------------------------------  ----------------
    MENU       任何人         （無）                              menu
    HELLO      任何人         role="customer", table=桌號         role, table
    ORDER      顧客（已 HELLO） items=[{"id": 菜品編號, "qty": 數量}]  order
    MY_ORDERS  顧客（已 HELLO） （無）                              orders

每條連線要先用 HELLO 報身分，伺服器才會讓它用該角色的指令。
"""

import json

ENCODING = 'utf-8'
DELIMITER = b'\n'
MAX_MESSAGE_BYTES = 64 * 1024   # 一則訊息最多 64 KB
RECV_SIZE = 4096

# ---------- 伺服器和客戶端共用的規則 ----------

MIN_TABLE, MAX_TABLE = 1, 20      # 桌號範圍
MIN_QTY, MAX_QTY = 1, 20          # 每道菜的數量範圍
MAX_ITEMS_PER_ORDER = 20          # 一張訂單最多幾道不同的菜

# 訂單狀態：程式裡用英文代碼，畫面上顯示中文
PENDING, DONE, PAID, VOID = 'PENDING', 'DONE', 'PAID', 'VOID'
STATUS_LABELS = {
    PENDING: '待製作',
    DONE: '已完成',
    PAID: '已結帳',
    VOID: '已作廢',
}


def describe_items(items):
    """把訂單品項寫成一行文字，例如「牛肉麵 x2、紅茶 x1」。"""
    return '、'.join('{} x{}'.format(item['name'], item['qty']) for item in items)


class ProtocolError(Exception):
    """對方送來的資料不符合協定格式（例如不是 JSON）。"""


class MessageTooLong(ProtocolError):
    """訊息超過長度上限。"""


def encode_message(obj):
    """把 dict 轉成要送出的 bytes（JSON + 換行）。"""
    text = json.dumps(obj, ensure_ascii=False)
    return text.encode(ENCODING) + DELIMITER


def decode_message(raw):
    """把收到的一行 bytes（不含換行）轉回 dict。"""
    try:
        obj = json.loads(raw.decode(ENCODING))
    except (UnicodeDecodeError, ValueError):
        raise ProtocolError('格式錯誤：不是合法的 JSON 訊息')
    if not isinstance(obj, dict):
        raise ProtocolError('格式錯誤：訊息必須是 JSON 物件 {...}')
    return obj


def send_message(sock, obj):
    """送出一則訊息。"""
    sock.sendall(encode_message(obj))


class MessageReader:
    """從 socket 一次讀出一則完整訊息（zen_utils.recv_until 的改良版）。"""

    def __init__(self, sock, max_bytes=MAX_MESSAGE_BYTES):
        self.sock = sock
        self.max_bytes = max_bytes
        self.buffer = b''

    def read_message(self):
        """讀出下一則訊息並回傳 dict。

        對方關閉連線時丟出 EOFError；
        格式錯誤丟出 ProtocolError（這一行已被丟棄，可以繼續讀下一則）；
        太長丟出 MessageTooLong（應該直接斷線）。
        """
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

            data = self.sock.recv(RECV_SIZE)
            if not data:
                if self.buffer:
                    raise EOFError('連線在訊息傳到一半時被關閉')
                raise EOFError('對方已關閉連線')
            self.buffer += data
