"""
伺服器主控台：伺服器開著的時候，直接在伺服器視窗打指令管理。

伺服器同時會一直印出 log；如果 log 一直跳、不好打字，先輸入 pause 暫停顯示
（紀錄檔照常記錄，今天的紀錄檔已滿 10 MB 時除外），打完再輸入 resume 恢復。
"""

from client_base import format_table
from protocol import ROLE_LABELS, STATUS_LABELS, describe_items

HELP = """
========== 伺服器管理指令 ==========
  menu                  看菜單
  add 品名 價格          新增菜品，例如：add 滷肉飯 35
  price 編號 價格        修改價格，例如：price 1 130
  remove 編號            移除菜品（已經點過的訂單不受影響）
  orders                看所有訂單（包含廚師、櫃檯刪除過的）
  who                   看目前有誰連線
  kick 連線編號          踢掉一條連線
  pause / resume        暫停／恢復在畫面上顯示 log
  help                  顯示這個說明
  quit                  關閉伺服器
===================================="""


class ServerConsole:

    def __init__(self, server, screen_switch=None, output=print):
        self.server = server
        self.screen_switch = screen_switch
        self.out = output
        self.commands = {
            'help': self.cmd_help, '?': self.cmd_help,
            'menu': self.cmd_menu,
            'add': self.cmd_add,
            'price': self.cmd_price,
            'remove': self.cmd_remove,
            'orders': self.cmd_orders,
            'who': self.cmd_who,
            'kick': self.cmd_kick,
            'pause': self.cmd_pause,
            'resume': self.cmd_resume,
            'quit': self.cmd_quit, 'exit': self.cmd_quit,
        }

    def run(self):
        """一直讀鍵盤指令。輸入 quit 回傳 True；沒有輸入可讀（EOF）回傳 False。"""
        while True:
            try:
                line = input()
            except EOFError:
                return False
            if self.execute(line) == 'quit':
                return True

    def execute(self, line):
        parts = line.split()
        if not parts:
            return None
        name, args = parts[0].lower(), parts[1:]
        command = self.commands.get(name)
        if command is None:
            self.out('不認得的指令「{}」，輸入 help 看說明'.format(name))
            return None
        try:
            return command(args)
        except ValueError as e:
            self.out('錯誤：{}'.format(e))
        except OSError as e:
            self.out('存檔失敗：{}'.format(e))
        return None

    # ---------- 各指令 ----------

    def cmd_help(self, args):
        self.out(HELP)

    def cmd_menu(self, args):
        menu = self.server.menu_snapshot()
        self.out(format_table(['編號', '品名', '價格'],
                              [[d['id'], d['name'], d['price']] for d in menu]))

    def cmd_add(self, args):
        if len(args) < 2:
            raise ValueError('用法：add 品名 價格，例如 add 滷肉飯 35')
        name, price = ' '.join(args[:-1]), parse_int(args[-1], '價格')
        dish = self.server.add_dish(name, price)
        self.out('已新增 #{} {} {} 元'.format(dish['id'], dish['name'], dish['price']))

    def cmd_price(self, args):
        if len(args) != 2:
            raise ValueError('用法：price 編號 價格，例如 price 1 130')
        dish = self.server.set_price(parse_int(args[0], '編號'), parse_int(args[1], '價格'))
        self.out('已把 #{} {} 改成 {} 元'.format(dish['id'], dish['name'], dish['price']))

    def cmd_remove(self, args):
        if len(args) != 1:
            raise ValueError('用法：remove 編號，例如 remove 3')
        dish = self.server.remove_dish(parse_int(args[0], '編號'))
        self.out('已移除 #{} {}'.format(dish['id'], dish['name']))

    def cmd_orders(self, args):
        data = self.server.orders_snapshot()
        if not data['orders']:
            self.out('目前沒有任何訂單')
            return
        hidden_by = {role: set(ids) for role, ids in data['hidden'].items()}
        rows = []
        for order in data['orders']:
            hidden = '、'.join(ROLE_LABELS[role] for role in ('chef', 'counter')
                              if order['id'] in hidden_by.get(role, ()))
            rows.append(['#{}'.format(order['id']), order['table'],
                         order['created_at'][11:16], describe_items(order['items']),
                         order['total'], STATUS_LABELS[order['status']], hidden or '-'])
        self.out(format_table(['訂單', '桌號', '時間', '品項', '金額', '狀態', '已被誰刪除'], rows))

    def cmd_who(self, args):
        sessions = sorted(self.server.list_connections(), key=lambda s: s['id'])
        if not sessions:
            self.out('目前沒有人連線')
            return
        rows = []
        for s in sessions:
            if s['role'] is None:
                identity = '尚未報到'
            elif s['role'] == 'customer':
                identity = '{} 號桌顧客'.format(s['table'])
            else:
                identity = ROLE_LABELS[s['role']]
            rows.append([s['id'], identity, '{}:{}'.format(*s['address'][:2]), s['since']])
        self.out(format_table(['連線編號', '身分', '位址', '連線時間'], rows))

    def cmd_kick(self, args):
        if len(args) != 1:
            raise ValueError('用法：kick 連線編號，例如 kick 6（編號用 who 查）')
        conn_id = parse_int(args[0], '連線編號')
        if self.server.kick(conn_id):
            self.out('已踢掉連線 {}'.format(conn_id))
        else:
            self.out('找不到連線 {}（用 who 查目前的連線）'.format(conn_id))

    def cmd_pause(self, args):
        if self.screen_switch is not None:
            self.screen_switch.enabled = False
        self.out('已暫停在畫面上顯示 log（logs 資料夾裡的紀錄檔照常記錄，今天已滿 10 MB 時除外），輸入 resume 恢復')

    def cmd_resume(self, args):
        if self.screen_switch is not None:
            self.screen_switch.enabled = True
        self.out('已恢復顯示 log')

    def cmd_quit(self, args):
        return 'quit'


def parse_int(text, what):
    try:
        return int(text)
    except ValueError:
        raise ValueError('{}必須是數字，你輸入的是「{}」'.format(what, text))
