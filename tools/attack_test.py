"""
防護自我測試：模擬幾種常見的攻擊，確認伺服器有擋下來。

⚠ 只能用來測試「你自己開的」伺服器。對別人的伺服器做這種測試可能違法或違反校規。
   攻擊量刻意設得很小（十幾條連線、幾百個請求），只是為了展示防護有沒有作用。

用法（伺服器要先開著）：
    python tools/attack_test.py 127.0.0.1
    python tools/attack_test.py 127.0.0.1 -p 1060
    python tools/attack_test.py 127.0.0.1 --password-test   # 加測密碼暴力破解

注意：--password-test 會讓「這台電腦」的廚師、櫃檯登入被封鎖 60 秒
（已經登入的不受影響），展示時請在大家都登入之後再跑。
"""

import argparse
import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from client_base import format_table  # noqa: E402
from protocol import MessageReader, encode_message  # noqa: E402

FLOOD_CONNECTIONS = 15      # 連線洪水：一次開幾條
FLOOD_REQUESTS = 200        # 請求洪水：連續送幾個
WAIT_LIMIT = 25             # 等伺服器斷線最多等幾秒


def connect(address, timeout=3):
    return socket.create_connection(address, timeout=timeout)


def wait_until_closed(sock, limit):
    """等到伺服器把連線關掉，回傳等了幾秒；超過 limit 秒還沒關就回傳 None。"""
    start = time.monotonic()
    sock.settimeout(limit)
    try:
        while sock.recv(4096):
            pass
    except socket.timeout:
        return None
    except OSError:
        pass
    return time.monotonic() - start


def test_connection_flood(address):
    socks, accepted, rejected = [], 0, 0
    for _ in range(FLOOD_CONNECTIONS):
        try:
            sock = connect(address)
        except OSError:
            rejected += 1
            continue
        socks.append(sock)
    for sock in socks:
        sock.settimeout(0.5)
        try:
            data = sock.recv(4096)
            if '太多' in data.decode('utf-8', 'replace') or '已滿' in data.decode('utf-8', 'replace'):
                rejected += 1
            else:
                accepted += 1
        except socket.timeout:
            accepted += 1          # 沒有收到拒絕訊息 = 被接受了
        except OSError:
            rejected += 1
    for sock in socks:
        sock.close()
    return (rejected > 0,
            '一次開 {} 條連線：接受 {} 條、拒絕 {} 條'.format(FLOOD_CONNECTIONS, accepted, rejected))


def test_idle_without_hello(address, results):
    sock = connect(address)
    seconds = wait_until_closed(sock, WAIT_LIMIT)
    sock.close()
    if seconds is None:
        results['idle'] = (False, '連上後不報到，{} 秒後還沒被斷線'.format(WAIT_LIMIT))
    else:
        results['idle'] = (True, '連上後不報到，{:.1f} 秒後被伺服器斷線'.format(seconds))


def test_slow_message(address, results):
    sock = connect(address)
    reader = MessageReader(sock)
    sock.sendall(encode_message({'cmd': 'HELLO', 'role': 'customer', 'table': 20}))
    reader.read_message()
    start = time.monotonic()
    closed_after = None
    try:
        for ch in b'{"cmd": "MENU"':            # 一秒送一個字，而且永遠不送結尾
            sock.sendall(bytes([ch]))
            sock.settimeout(1.0)
            try:
                if sock.recv(4096) == b'':
                    closed_after = time.monotonic() - start
                    break
            except socket.timeout:
                pass
            if time.monotonic() - start > WAIT_LIMIT:
                break
    except OSError:
        closed_after = time.monotonic() - start
    sock.close()
    if closed_after is None:
        results['slow'] = (False, '一秒傳一個字，{} 秒後還沒被斷線'.format(WAIT_LIMIT))
    else:
        results['slow'] = (True, '一秒傳一個字，{:.1f} 秒後被伺服器斷線'.format(closed_after))


def test_request_flood(address):
    sock = connect(address)
    reader = MessageReader(sock)
    sock.sendall(encode_message({'cmd': 'HELLO', 'role': 'customer', 'table': 19}))
    reader.read_message()
    ok = rejected = 0
    closed = False
    start = time.monotonic()
    try:
        for _ in range(FLOOD_REQUESTS):
            sock.sendall(encode_message({'cmd': 'MENU'}))
            reply = reader.read_message()
            if reply.get('ok'):
                ok += 1
            else:
                rejected += 1
    except (EOFError, OSError):
        closed = True
    sock.close()
    seconds = time.monotonic() - start
    text = '{:.2f} 秒內狂送請求：成功 {} 個、被拒絕 {} 個{}'.format(
        seconds, ok, rejected, '，最後被斷線' if closed else '')
    return rejected > 0, text


def test_long_message(address):
    sock = connect(address)
    try:
        sock.sendall(b'x' * (100 * 1024))
        reply = MessageReader(sock).read_message()
        passed = '太長' in reply.get('error', '')
        text = '送出 100 KB 沒有結尾的資料：' + reply.get('error', str(reply))
    except (EOFError, OSError):
        passed, text = True, '送出 100 KB 沒有結尾的資料：伺服器直接斷線'
    sock.close()
    return passed, text


def test_password_guessing(address):
    sock = connect(address)
    reader = MessageReader(sock)
    for attempt in range(1, 11):
        try:
            sock.sendall(encode_message({'cmd': 'HELLO', 'role': 'chef',
                                         'password': 'guess{}'.format(attempt)}))
            reply = reader.read_message()
        except (EOFError, OSError):
            sock.close()
            return True, '猜到第 {} 次時被斷線'.format(attempt)
        if '太多次' in reply.get('error', ''):
            sock.close()
            return True, '猜到第 {} 次被封鎖：{}'.format(attempt, reply['error'])
    sock.close()
    return False, '猜了 10 次都沒有被封鎖'


def test_normal_user(address):
    sock = connect(address)
    reader = MessageReader(sock)
    sock.sendall(encode_message({'cmd': 'HELLO', 'role': 'customer', 'table': 18}))
    hello = reader.read_message()
    sock.sendall(encode_message({'cmd': 'MENU'}))
    menu = reader.read_message()
    sock.close()
    passed = hello.get('ok') and menu.get('ok')
    return passed, '一般顧客報到並查菜單：' + ('正常' if passed else '失敗 {}'.format(menu))


def main():
    parser = argparse.ArgumentParser(description='防護自我測試（只能測自己的伺服器）')
    parser.add_argument('host', help='伺服器 IP，例如 127.0.0.1')
    parser.add_argument('-p', metavar='port', type=int, default=1060, help='埠號（預設 1060）')
    parser.add_argument('--password-test', action='store_true',
                        help='加測密碼暴力破解（會讓這台電腦的員工登入被封鎖 60 秒）')
    args = parser.parse_args()
    address = (args.host, args.p)

    print('防護自我測試：{}:{}（只能用來測試自己的伺服器）'.format(*address))
    try:
        connect(address).close()
    except OSError as e:
        print('連不上伺服器（{}），請先開啟伺服器'.format(e))
        return

    rows = []

    def record(name, result):
        passed, detail = result
        rows.append([name, '通過' if passed else '未通過', detail])
        print('  {}：{}'.format(name, '通過' if passed else '未通過'))

    print('\n[1/5] 連線洪水...')
    record('連線洪水', test_connection_flood(address))

    print('[2/5] 佔線不報到、慢速傳送（同時進行，最多約 {} 秒）...'.format(WAIT_LIMIT))
    results = {}
    threads = [threading.Thread(target=test_idle_without_hello, args=(address, results)),
               threading.Thread(target=test_slow_message, args=(address, results))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    record('佔線不報到', results['idle'])
    record('慢速傳送', results['slow'])

    print('[3/5] 請求洪水...')
    record('請求洪水', test_request_flood(address))

    print('[4/5] 超長訊息...')
    record('超長訊息', test_long_message(address))

    if args.password_test:
        print('[+] 密碼暴力破解...')
        record('密碼暴力破解', test_password_guessing(address))

    print('[5/5] 攻擊結束後，一般使用者還能用嗎...')
    record('正常服務', test_normal_user(address))

    print()
    print(format_table(['項目', '結果', '說明'], rows))
    passed = sum(1 for row in rows if row[1] == '通過')
    print('\n共 {} 項，通過 {} 項'.format(len(rows), passed))


if __name__ == '__main__':
    main()
