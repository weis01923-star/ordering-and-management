"""
步驟 5 自動測試：伺服器主控台指令（改菜單、看訂單、看連線、踢人）。

執行方式（在專案資料夾）：
    python -m unittest discover -s tests -v
"""

import json
import os
import time
import unittest

from helpers import ServerTestCase

from client_base import ConnectionLost
from server_console import ServerConsole


class ConsoleTestCase(ServerTestCase):

    def setUp(self):
        super().setUp()
        self.lines = []
        self.console = ServerConsole(self.server, output=self.lines.append)

    def run_command(self, line):
        self.lines.clear()
        result = self.console.execute(line)
        return '\n'.join(self.lines), result


class TestMenuCommands(ConsoleTestCase):

    def test_add_dish(self):
        output, _ = self.run_command('add 滷肉飯 35')
        self.assertIn('已新增 #6 滷肉飯 35 元', output)
        menu = self.connect().request('MENU')['menu']
        self.assertEqual(menu[-1], {'id': 6, 'name': '滷肉飯', 'price': 35})

    def test_add_dish_name_with_space(self):
        self.run_command('add 珍珠 奶茶 50')
        self.assertEqual(self.server.menu_snapshot()[-1]['name'], '珍珠 奶茶')

    def test_change_price_saves_file(self):
        self.run_command('price 1 130')
        with open(os.path.join(self.tmp, 'menu.json'), encoding='utf-8') as f:
            self.assertEqual(json.load(f)['dishes'][0]['price'], 130)

    def test_price_change_does_not_affect_old_orders(self):
        self.place_order(items=[{'id': 1, 'qty': 1}])
        self.run_command('price 1 999')
        self.assertEqual(self.server.orders_snapshot()['orders'][0]['total'], 120)

    def test_remove_dish(self):
        output, _ = self.run_command('remove 3')
        self.assertIn('已移除', output)
        ids = [d['id'] for d in self.server.menu_snapshot()]
        self.assertNotIn(3, ids)
        # 移除後顧客點這道菜會被拒絕
        reply = self.connect_customer(1).request('ORDER', items=[{'id': 3, 'qty': 1}])
        self.assertFalse(reply['ok'])

    def test_new_id_after_remove_is_not_reused(self):
        self.run_command('remove 5')
        self.run_command('add 綠茶 25')
        self.assertEqual(self.server.menu_snapshot()[-1]['id'], 6)   # 移除的 5 號不會被重用

    def test_bad_inputs(self):
        for line, expected in [('add 滷肉飯', '用法'),
                               ('add 滷肉飯 abc', '必須是數字'),
                               ('add 滷肉飯 -5', '0–99999'),
                               ('add 牛肉麵 100', '已經有'),
                               ('price 99 10', '沒有編號 99'),
                               ('remove x', '必須是數字'),
                               ('fly', '不認得的指令')]:
            output, _ = self.run_command(line)
            self.assertIn(expected, output, line)

    def test_menu_and_help(self):
        self.assertIn('牛肉麵', self.run_command('menu')[0])
        self.assertIn('kick', self.run_command('help')[0])

    def test_quit(self):
        self.assertEqual(self.run_command('quit')[1], 'quit')


class TestOrdersAndConnections(ConsoleTestCase):

    def test_orders_shows_hidden_info(self):
        order_id = self.place_order()
        chef = self.connect_staff('chef')
        chef.request('MARK_DONE', id=order_id)
        chef.request('HIDE', id=order_id)
        output, _ = self.run_command('orders')
        self.assertIn('#{}'.format(order_id), output)
        self.assertIn('廚師', output)      # 「已被誰刪除」欄位

    def test_who_lists_connections(self):
        self.connect_customer(8)
        self.connect_staff('counter')
        self.connect()   # 還沒報到
        self.wait_until(lambda: len(self.server.list_connections()) == 3)
        output, _ = self.run_command('who')
        self.assertIn('8 號桌顧客', output)
        self.assertIn('櫃檯', output)
        self.assertIn('尚未報到', output)

    def test_kick(self):
        conn = self.connect_customer(8)
        conn_id = self.server.list_connections()[0]['id']
        output, _ = self.run_command('kick {}'.format(conn_id))
        self.assertIn('已踢掉', output)
        with self.assertRaises(ConnectionLost):
            conn.request('MY_ORDERS')
        self.wait_until(lambda: self.server.list_connections() == [])

    def test_kick_unknown(self):
        self.assertIn('找不到連線', self.run_command('kick 999')[0])


class TestServerProgram(unittest.TestCase):
    """實際執行 server.py，在伺服器視窗打指令（用暫存資料夾裡的複本，不動到真正的資料）。"""

    def setUp(self):
        import shutil
        import socket
        import tempfile
        from helpers import ROOT, copy_fixtures
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        for name in os.listdir(ROOT):
            if name.endswith('.py'):
                shutil.copy(os.path.join(ROOT, name), self.tmp)
        os.mkdir(os.path.join(self.tmp, 'data'))
        copy_fixtures(os.path.join(self.tmp, 'data'))

    def run_server(self, keyboard_input):
        import subprocess
        import sys
        env = dict(os.environ, PYTHONIOENCODING='utf-8')
        # 埠號 0：讓作業系統挑一個沒人用的，不會跟別的程式搶
        result = subprocess.run(
            [sys.executable, os.path.join(self.tmp, 'server.py'), '127.0.0.1', '-p', '0'],
            input=keyboard_input.encode('utf-8'), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, env=env, timeout=15)
        return result.stdout.decode('utf-8')

    def test_console_commands(self):
        output = self.run_server('help\nadd 滷肉飯 35\nmenu\nwho\nquit\n')
        self.assertIn('伺服器啟動', output)
        self.assertIn('伺服器管理指令', output)
        self.assertIn('已新增 #6 滷肉飯 35 元', output)
        self.assertIn('目前沒有人連線', output)
        self.assertIn('伺服器關閉', output)
        with open(os.path.join(self.tmp, 'data', 'menu.json'), encoding='utf-8') as f:
            self.assertEqual(json.load(f)['dishes'][-1]['name'], '滷肉飯')
        # 紀錄檔每天一個（logs/server-日期.log）；全部讀出來，跨過半夜也不會漏
        import glob
        text = ''
        for path in glob.glob(os.path.join(self.tmp, 'logs', 'server-*.log')):
            with open(path, encoding='utf-8') as f:
                text += f.read()
        self.assertIn('伺服器新增菜品 #6 滷肉飯 35 元', text)

    def start_background_server(self, folder):
        """在背景開一個伺服器（埠號由作業系統挑），回傳它實際使用的埠號。"""
        import ast
        import subprocess
        import sys
        env = dict(os.environ, PYTHONIOENCODING='utf-8')
        proc = subprocess.Popen(
            [sys.executable, os.path.join(folder, 'server.py'), '127.0.0.1', '-p', '0'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)

        def finish():
            try:
                proc.stdin.write(b'quit\n')
                proc.stdin.close()
                proc.wait(timeout=10)
            except Exception:
                proc.kill()
                proc.wait()
            proc.stdout.close()
        self.addCleanup(finish)
        line = proc.stdout.readline().decode('utf-8')     # 例如 Listening at ('127.0.0.1', 51234)
        self.assertIn('Listening at', line)
        return ast.literal_eval(line.split('Listening at', 1)[1].strip())[1]

    def run_server_in(self, folder, port, keyboard_input='quit\n'):
        import subprocess
        import sys
        env = dict(os.environ, PYTHONIOENCODING='utf-8')
        result = subprocess.run(
            [sys.executable, os.path.join(folder, 'server.py'), '127.0.0.1', '-p', str(port)],
            input=keyboard_input.encode('utf-8'), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, env=env, timeout=15)
        return result.stdout.decode('utf-8'), result.returncode

    def test_server_reports_its_real_port(self):
        port = self.start_background_server(self.tmp)
        self.assertGreater(port, 0)

    def test_second_server_on_same_data_is_refused(self):
        self.start_background_server(self.tmp)
        output, code = self.run_server_in(self.tmp, 0)
        self.assertIn('另一個伺服器正在使用', output)
        self.assertNotIn('伺服器啟動', output)
        self.assertNotIn('Logging error', output)
        self.assertEqual(code, 1)          # 啟動失敗要回報失敗

    def test_second_server_on_same_port_is_refused(self):
        import shutil
        import tempfile
        port = self.start_background_server(self.tmp)
        other = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, other, True)
        shutil.copytree(self.tmp, os.path.join(other, 'copy'),
                        ignore=shutil.ignore_patterns('server.lock', 'logs', '*.tmp'))
        output, code = self.run_server_in(os.path.join(other, 'copy'), port)
        self.assertIn('無法在', output)
        self.assertNotIn('伺服器啟動', output)
        self.assertEqual(code, 1)

    def test_log_file_that_cannot_be_opened(self):
        with open(os.path.join(self.tmp, 'logs'), 'w', encoding='utf-8') as f:   # 故意讓紀錄檔資料夾開不了
            f.write('這是檔案，不是資料夾')
        output, code = self.run_server_in(self.tmp, 0)
        self.assertIn('無法開啟 log 檔', output)
        self.assertNotIn('Traceback', output)
        self.assertEqual(code, 1)

if __name__ == '__main__':
    unittest.main()
