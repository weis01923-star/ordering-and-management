"""
效能測試：回應時間、同時連線數量、長時間運行穩定性（專題製作指南 4.2「效能測試」）。

這支程式會自己在背景開一台「測試用伺服器」（用暫存資料夾裡的菜單和密碼複本），
測完就關掉：不會動到 data/ 裡真正的菜單和訂單，也不會跟正在展示的伺服器搶埠號。

用法（在專案資料夾）：
    python tools/benchmark.py                  全部測一次（穩定性測 1 分鐘）
    python tools/benchmark.py --minutes 10     穩定性測 10 分鐘

說明：所有模擬的客戶端都在同一台電腦（127.0.0.1），所以測試時暫時把「每個 IP 最多
10 條連線」放寬，才能測到更多同時連線；客戶端也照「每秒最多 20 個請求」的規定放慢送出。
"""

import argparse
import contextlib
import io
import logging
import os
import random
import shutil
import sys
import tempfile
import threading
import time
import tracemalloc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from client_base import ConnectionLost, ServerConnection, format_table  # noqa: E402
from server import OrderServer, create_listener  # noqa: E402
from storage import load_json  # noqa: E402

logging.getLogger('server').addHandler(logging.NullHandler())
logging.getLogger('server').propagate = False


# ---------------- 測試用伺服器 ----------------

class TestServer:
    """在背景開一台用暫存資料的伺服器；with 區塊結束就關掉並刪掉暫存資料。"""

    def __enter__(self):
        self.tmp = tempfile.mkdtemp()
        for name in ('menu.json', 'accounts.json'):
            shutil.copy(os.path.join(ROOT, 'data', name), self.tmp)
        self.server = OrderServer(data_dir=self.tmp)
        self.server.max_connections = 200
        self.server.max_connections_per_ip = 200     # 模擬的客戶端都來自同一台電腦
        with contextlib.redirect_stdout(io.StringIO()):
            self.listener = create_listener(('127.0.0.1', 0))
        self.address = self.listener.getsockname()
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       args=(self.listener, 0.2), daemon=True)
        self.thread.start()
        self.dish_ids = [d['id'] for d in self.server.menu_snapshot()]
        self.chef_password = load_json(os.path.join(self.tmp, 'accounts.json'), {})['chef']
        return self

    def __exit__(self, *exc):
        self.server.stop()
        self.thread.join(timeout=3)
        self.listener.close()
        self.server.shutdown(timeout=10)
        shutil.rmtree(self.tmp, ignore_errors=True)


def customer(address, table):
    conn = ServerConnection(address)
    conn.request('HELLO', role='customer', table=table)
    return conn


def paced(rate):
    """回傳一個函式：每呼叫一次就等到「下一個該送出的時間」，讓速度維持在每秒 rate 個。"""
    interval = 1.0 / rate
    state = {'next': time.monotonic()}

    def wait():
        state['next'] += interval
        delay = state['next'] - time.monotonic()
        if delay > 0:
            time.sleep(delay)
    return wait


def summary_ms(samples):
    """把秒數清單整理成（平均、中位數、95%、最慢），單位毫秒。"""
    if not samples:
        return '-', '-', '-', '-'
    ordered = sorted(samples)
    pick = lambda q: ordered[min(len(ordered) - 1, int(q * len(ordered)))]
    return ('{:.2f}'.format(sum(ordered) / len(ordered) * 1000),
            '{:.2f}'.format(pick(0.5) * 1000),
            '{:.2f}'.format(pick(0.95) * 1000),
            '{:.2f}'.format(ordered[-1] * 1000))


# ---------------- 1. 回應時間 ----------------

def test_response_time(server, count=200, rate=10):
    """一位顧客依序送出請求，記錄每一次從送出到收到回覆的時間。"""
    conn = customer(server.address, 1)
    results = {}
    for cmd, make_fields in (('MENU', lambda: {}),
                             ('ORDER', lambda: {'items': [{'id': random.choice(server.dish_ids), 'qty': 1}]}),
                             ('MY_ORDERS', lambda: {})):
        wait = paced(rate)
        samples = []
        for _ in range(count if cmd != 'ORDER' else count // 4):
            wait()
            start = time.perf_counter()
            reply = conn.request(cmd, **make_fields())
            samples.append(time.perf_counter() - start)
            if not reply.get('ok'):
                raise RuntimeError('{} 失敗：{}'.format(cmd, reply))
        results[cmd] = samples
    conn.close()
    return results


# ---------------- 2. 同時連線數量 ----------------

def test_concurrency(server, levels=(1, 10, 50, 90), requests_per_client=20, rate=5):
    """同時開 N 個顧客，每人送 requests_per_client 個請求，看成功率和回應時間。"""
    rows = []
    for level in levels:
        samples, failures = [], []
        lock = threading.Lock()
        ready = threading.Barrier(level + 1)

        def one_client(n):
            try:
                conn = customer(server.address, n % 20 + 1)
            except (OSError, ConnectionLost) as e:
                with lock:
                    failures.append(str(e))
                ready.wait()
                return
            ready.wait()
            wait = paced(rate)
            try:
                for _ in range(requests_per_client):
                    wait()
                    start = time.perf_counter()
                    reply = conn.request('MENU')
                    took = time.perf_counter() - start
                    with lock:
                        (samples if reply.get('ok') else failures).append(took)
            except ConnectionLost as e:
                with lock:
                    failures.append(str(e))
            finally:
                conn.close()

        threads = [threading.Thread(target=one_client, args=(n,)) for n in range(level)]
        for thread in threads:
            thread.start()
        ready.wait()
        start = time.monotonic()
        for thread in threads:
            thread.join()
        elapsed = time.monotonic() - start
        avg, _, p95, worst = summary_ms(samples)
        rows.append([level, len(samples), len(failures), avg, p95, worst,
                     '{:.0f}'.format(len(samples) / elapsed if elapsed else 0)])
    return rows


# ---------------- 3. 長時間運行穩定性 ----------------

def test_stability(server, minutes=1.0, customers=5, rate=2):
    """幾位顧客和一位廚師持續操作 minutes 分鐘，檢查有沒有錯誤、記憶體和執行緒有沒有一直增加。"""
    stop = threading.Event()
    counts = {'requests': 0, 'orders': 0, 'errors': []}
    lock = threading.Lock()

    def customer_loop(table):
        try:
            conn = customer(server.address, table)
        except (OSError, ConnectionLost) as e:
            with lock:
                counts['errors'].append(str(e))
            return
        wait = paced(rate)
        try:
            while not stop.is_set():
                for cmd, fields in (('MENU', {}),
                                    ('ORDER', {'items': [{'id': random.choice(server.dish_ids), 'qty': 1}]}),
                                    ('MY_ORDERS', {})):
                    wait()
                    reply = conn.request(cmd, **fields)
                    with lock:
                        counts['requests'] += 1
                        if not reply.get('ok'):
                            counts['errors'].append('{}：{}'.format(cmd, reply.get('error')))
                        elif cmd == 'ORDER':
                            counts['orders'] += 1
        except ConnectionLost as e:
            with lock:
                counts['errors'].append(str(e))
        finally:
            conn.close()

    def chef_loop():
        conn = ServerConnection(server.address)
        conn.request('HELLO', role='chef', password=server.chef_password)
        wait = paced(rate)
        try:
            while not stop.is_set():
                wait()
                reply = conn.request('LIST_ORDERS')
                with lock:
                    counts['requests'] += 1
                for order in reply.get('orders', []):
                    if order['status'] == 'PENDING' and not stop.is_set():
                        wait()
                        conn.request('MARK_DONE', id=order['id'])
                        with lock:
                            counts['requests'] += 1
                        break
        except ConnectionLost as e:
            with lock:
                counts['errors'].append(str(e))
        finally:
            conn.close()

    def saved_orders():
        return len(load_json(os.path.join(server.tmp, 'orders.json'), {'orders': []})['orders'])

    saved_before = saved_orders()      # 前面的測試已經下過的單，不算進來
    tracemalloc.start()
    threads = [threading.Thread(target=customer_loop, args=(n + 1,)) for n in range(customers)]
    threads.append(threading.Thread(target=chef_loop))
    for thread in threads:
        thread.start()

    samples = []          # (經過秒數, 記憶體 KB, 執行緒數, 伺服器連線數)
    start = time.monotonic()
    end = start + minutes * 60
    step = max(1.0, minutes * 60 / 10)
    while time.monotonic() < end:
        time.sleep(min(step, max(0, end - time.monotonic())))
        current, _ = tracemalloc.get_traced_memory()
        samples.append((time.monotonic() - start, current // 1024, threading.active_count(),
                        len(server.server.list_connections())))
    stop.set()
    for thread in threads:
        thread.join(timeout=10)
    tracemalloc.stop()

    return counts, samples, saved_orders() - saved_before


# ---------------- 主程式 ----------------

def main():
    parser = argparse.ArgumentParser(description='點餐系統效能測試（自己開測試用伺服器，不動到真正的資料）')
    parser.add_argument('--minutes', type=float, default=1.0, help='穩定性測試要跑幾分鐘（預設 1）')
    args = parser.parse_args()

    print('效能測試（測試用伺服器在背景執行，不會動到 data/ 的資料）\n')
    with TestServer() as server:
        print('[1/3] 回應時間：一位顧客依序送出請求...')
        rows = []
        for cmd, samples in test_response_time(server).items():
            rows.append([cmd, len(samples)] + list(summary_ms(samples)))
        print(format_table(['指令', '次數', '平均(ms)', '中位數(ms)', '95%(ms)', '最慢(ms)'], rows))

        print('\n[2/3] 同時連線數量：每位顧客送 20 個請求（每秒 5 個）...')
        print(format_table(['同時連線', '成功', '失敗', '平均(ms)', '95%(ms)', '最慢(ms)', '每秒處理'],
                           test_concurrency(server)))

        print('\n[3/3] 長時間運行：5 位顧客＋1 位廚師持續操作 {} 分鐘...'.format(args.minutes))
        counts, samples, saved = test_stability(server, args.minutes)
        print(format_table(['經過(秒)', '記憶體(KB)', '執行緒數', '伺服器連線數'],
                           [['{:.0f}'.format(t), kb, threads, conns] for t, kb, threads, conns in samples]))
        print('\n總請求數 {}、成功下單 {} 張、這段時間存進檔案 {} 張、錯誤 {} 個'.format(
            counts['requests'], counts['orders'], saved, len(counts['errors'])))
        for error in counts['errors'][:5]:
            print('  錯誤：{}'.format(error))
        ok = not counts['errors'] and saved == counts['orders']
        print('穩定性：{}'.format('通過（沒有錯誤，下單數和存檔數一致）' if ok else '未通過'))
        print('（記憶體會隨訂單變多而增加，這是正常的；執行緒數和連線數應該維持不變）')


if __name__ == '__main__':
    main()
