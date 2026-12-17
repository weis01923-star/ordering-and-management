"""
伺服器畫面卡住時（例如 Windows 命令視窗被滑鼠點到、進入「選取模式」），伺服器要照常服務：
紀錄先放進排隊區，由專門的執行緒寫到畫面和檔案。

執行方式（在專案資料夾）：
    python -m unittest discover -s tests -v
"""

import io
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import unittest

from helpers import ServerTestCase

import server  # noqa: E402
from client_base import ConnectionLost, ServerConnection  # noqa: E402


class StuckScreen(io.StringIO):
    """模擬伺服器畫面：gate 關著的時候，寫東西會一直等（像命令視窗的選取模式）。"""

    def __init__(self):
        super().__init__()
        self.gate = threading.Event()
        self.gate.set()

    def write(self, text):
        # 最多卡 5 秒：程式改壞的話，測試會失敗，而不是整個測試一直卡住
        self.gate.wait(5)
        return super().write(text)


class LogPipelineCase(unittest.TestCase):

    def start(self, logger_name, queue_size=server.LOG_QUEUE_SIZE):
        self.screen = StuckScreen()
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.logger = logging.getLogger(logger_name)
        # 測試完還原這個 logger 原本的設定，不影響其他測試
        self.addCleanup(setattr, self.logger, 'propagate', self.logger.propagate)
        self.addCleanup(self.logger.setLevel, self.logger.level)
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        self.switch = server.setup_logging(screen=self.screen, log_dir=self.folder,
                                           queue_size=queue_size, logger=self.logger)
        # 收尾：先打開畫面，再把排隊中的紀錄寫完、關閉
        self.addCleanup(server.stop_logging)
        self.addCleanup(self.screen.gate.set)

    def log_quickly(self, messages, timeout=2):
        """在另一條執行緒寫紀錄，timeout 秒內一定要寫完（不能被卡住的畫面拖住）。"""
        caller = threading.Thread(target=lambda: [self.logger.info(m) for m in messages],
                                  daemon=True)
        caller.start()
        caller.join(timeout)
        self.assertFalse(caller.is_alive(), '畫面卡住時，寫紀錄的人被卡住了')

    def file_text(self):
        text = ''
        for name in os.listdir(self.folder):
            with open(os.path.join(self.folder, name), encoding='utf-8') as f:
                text += f.read()
        return text

    def wait_until(self, condition, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.02)
        self.fail('等了 {} 秒條件還是沒有成立'.format(timeout))


class TestLogPipeline(LogPipelineCase):

    def test_stuck_screen_does_not_block_logging(self):
        self.start('test_log_writer.block')
        self.screen.gate.clear()
        self.log_quickly(['第 {} 筆'.format(n) for n in range(50)], timeout=1)   # 不用等畫面
        self.screen.gate.set()
        server.stop_logging()
        lines = [line for line in self.screen.getvalue().splitlines() if '第 ' in line]
        self.assertEqual(len(lines), 50)
        self.assertIn('第 0 筆', lines[0])                     # 順序不變
        self.assertIn('第 49 筆', lines[-1])

    def test_file_keeps_recording_while_screen_is_stuck(self):
        self.start('test_log_writer.file')
        self.screen.gate.clear()
        self.log_quickly(['畫面卡住時的紀錄'], timeout=1)
        self.wait_until(lambda: '畫面卡住時的紀錄' in self.file_text(), timeout=2)

    def test_full_queue_drops_and_reports_how_many(self):
        """畫面卡太久、排隊區滿了：先略過，空出來後補一行「略過了幾筆」，記憶體不會一直增加。"""
        self.start('test_log_writer.drop', queue_size=5)
        self.screen.gate.clear()
        self.log_quickly(['第 {} 筆'.format(n) for n in range(20)], timeout=1)
        self.screen.gate.set()
        self.wait_until(lambda: '第 ' in self.screen.getvalue())
        time.sleep(0.2)                                       # 讓排隊區清空
        self.logger.info('之後的紀錄')
        server.stop_logging()
        text = self.screen.getvalue()
        skipped = re.search(r'略過了 (\d+) 筆', text)
        self.assertIsNotNone(skipped, text)
        written = len(re.findall(r'第 \d+ 筆', text))
        self.assertEqual(written + int(skipped.group(1)), 20)
        self.assertLess(text.index('略過了'), text.index('之後的紀錄'))

    def test_stop_does_not_hang_when_screen_is_stuck(self):
        self.start('test_log_writer.stop')
        self.screen.gate.clear()
        self.logger.info('卡住的紀錄')
        start = time.monotonic()
        server.stop_logging(timeout=0.3)
        self.assertLess(time.monotonic() - start, 1.5)

    def test_stop_waits_while_slow_screen_is_still_printing(self):
        """畫面印得慢但還在印：關閉時要等它印完，不是固定 2 秒就放棄。"""
        self.start('test_log_writer.slow')
        self.screen.gate.clear()
        self.log_quickly(['第 {} 筆'.format(n) for n in range(3000)])
        original_write = self.screen.write

        def slow_write(text):
            time.sleep(0.001)
            return original_write(text)
        self.screen.write = slow_write
        self.screen.gate.set()
        self.assertTrue(server.stop_logging(timeout=0.3))
        self.assertIn('第 2999 筆', self.screen.getvalue())

    def test_pause_still_hides_screen_output(self):
        self.start('test_log_writer.pause')
        self.switch.enabled = False                           # 主控台打 pause
        self.logger.info('暫停時的紀錄')
        server.stop_logging()
        self.assertNotIn('暫停時的紀錄', self.screen.getvalue())
        self.assertIn('暫停時的紀錄', self.file_text())         # 檔案照寫

    def test_stop_removes_handlers(self):
        self.start('test_log_writer.remove')
        self.assertTrue(self.logger.handlers)
        server.stop_logging()
        self.assertEqual(self.logger.handlers, [])


class TestServerWithStuckScreen(ServerTestCase, LogPipelineCase):
    """實際的伺服器：畫面卡住時，顧客照樣能報到、看菜單、點餐。"""

    def test_customers_are_served_while_screen_is_stuck(self):
        self.start('server')
        self.screen.gate.clear()
        conn = ServerConnection(self.address, timeout=3, connect=False)
        self.addCleanup(conn.close)
        try:
            self.assertTrue(conn.hello(role='customer', table=3)['ok'])
            self.assertTrue(conn.request('MENU')['ok'])
            self.assertTrue(conn.request('ORDER', items=[{'id': 1, 'qty': 1}])['ok'])
        except ConnectionLost as e:
            self.fail('畫面卡住時伺服器沒有回應：{}'.format(e))
        self.screen.gate.set()
        server.stop_logging()
        self.assertIn('下單 #1', self.screen.getvalue())        # 畫面恢復後補印出來


class TestQuitWhileScreenIsStuck(unittest.TestCase):
    """畫面卡住時打 quit：伺服器要能結束（訂單和紀錄檔已經存好，只是畫面少印幾行）。"""

    @unittest.skipUnless(hasattr(__import__('fcntl') if os.name != 'nt' else None, 'F_SETPIPE_SZ'),
                         '要用 Linux 的管線大小設定來模擬畫面卡住')
    def test_server_exits(self):
        import fcntl
        import subprocess
        import sys
        from helpers import ROOT, copy_fixtures
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        for name in ('server.py', 'server_console.py', 'protocol.py', 'storage.py',
                     'zen_utils.py', 'client_base.py'):
            shutil.copy(os.path.join(ROOT, name), folder)
        os.mkdir(os.path.join(folder, 'data'))
        copy_fixtures(os.path.join(folder, 'data'))
        read_end, write_end = os.pipe()           # 畫面：一個沒人讀的小管線，寫滿就會卡住
        self.addCleanup(os.close, read_end)
        fcntl.fcntl(write_end, fcntl.F_SETPIPE_SZ, 4096)
        commands = ''.join('add 測試菜{} 10\n'.format(n) for n in range(80)) + 'quit\n'
        proc = subprocess.Popen([sys.executable, os.path.join(folder, 'server.py'),
                                 '127.0.0.1', '-p', '0'],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=write_end)
        os.close(write_end)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        proc.stdin.write(commands.encode('utf-8'))
        proc.stdin.close()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.fail('畫面卡住時，打 quit 之後伺服器沒有結束')
        self.assertEqual(proc.returncode, 0)
        with open(os.path.join(folder, 'data', 'menu.json'), encoding='utf-8') as f:
            self.assertIn('測試菜79', f.read())                 # 資料都存好了
        logs = os.path.join(folder, 'logs')
        text = ''
        for name in os.listdir(logs):
            with open(os.path.join(logs, name), encoding='utf-8') as f:
                text += f.read()
        self.assertIn('測試菜79', text)                         # 紀錄檔也完整


class TestQuickEdit(unittest.TestCase):
    """Windows 命令視窗：伺服器啟動時關掉「快速編輯（選取）模式」。"""

    def test_mode_bits(self):
        mode = 0x01F7                        # 一般命令視窗的設定（含快速編輯 0x0040、滑鼠輸入 0x0010）
        new = server.without_quick_edit(mode)
        self.assertEqual(new & 0x0040, 0)    # 關掉快速編輯
        self.assertEqual(new & 0x0010, 0)    # 也關掉滑鼠輸入：滾輪才能照常捲動視窗
        self.assertEqual(new & 0x0080, 0x0080)   # 要設定這個旗標，Windows 才會套用
        self.assertEqual(new | 0x0050, mode | 0x0080)   # 其他設定不變

    def test_main_turns_quick_edit_off_and_restores_it(self):
        """實際執行 main()（用暫存資料夾裡複製的 server.py），檢查有關掉、也有還原。"""
        import json
        import subprocess
        import sys
        from helpers import ROOT, copy_fixtures
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        for name in ('server.py', 'server_console.py', 'protocol.py', 'storage.py',
                     'zen_utils.py', 'client_base.py'):
            shutil.copy(os.path.join(ROOT, name), folder)
        os.mkdir(os.path.join(folder, 'data'))
        copy_fixtures(os.path.join(folder, 'data'))
        wrapper = os.path.join(folder, 'run_main.py')
        with open(wrapper, 'w', encoding='utf-8') as f:
            f.write(
                'import json, sys\n'
                'import server\n'
                'calls = []\n'
                'def fake():\n'
                '    calls.append("disable")\n'
                '    return (lambda: calls.append("restore")), True\n'
                'server.disable_quick_edit = fake\n'
                'sys.argv = ["server.py", "127.0.0.1", "-p", "0"]\n'
                'code = server.main()\n'
                'print("CALLS=" + json.dumps(calls), flush=True)\n'
                'sys.exit(code)\n')
        env = dict(os.environ, PYTHONIOENCODING='utf-8')
        result = subprocess.run([sys.executable, wrapper], input=b'quit\n', cwd=folder, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=20)
        output = result.stdout.decode('utf-8')
        self.assertEqual(result.returncode, 0, output)
        self.assertIn('CALLS=["disable", "restore"]', output)
        self.assertIn('已關閉這個視窗的滑鼠選取功能', output)

    def test_safe_to_call_and_restore(self):
        restore, changed = server.disable_quick_edit()
        restore()
        if os.name != 'nt':
            self.assertFalse(changed)


if __name__ == '__main__':
    unittest.main()
