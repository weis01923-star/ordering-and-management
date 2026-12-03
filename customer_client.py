"""
點餐與管理系統 — 顧客端

用法：
    python customer_client.py 127.0.0.1          連到這台電腦上的伺服器
    python customer_client.py 192.168.x.x        連到其他電腦上的伺服器
    python customer_client.py 127.0.0.1 -p 1060  指定埠號（預設 1060）

目前完成：步驟 1（查看菜單）。
"""

import zen_utils
from client_base import ConnectionLost, connect_or_exit, print_table

OPTIONS = """
======== 顧客點餐 ========
  1. 看菜單
  0. 離開
=========================="""


def show_menu(conn):
    reply = conn.request('MENU')
    if not reply.get('ok'):
        print('錯誤：{}'.format(reply.get('error')))
        return
    rows = [[item['id'], item['name'], item['price']] for item in reply['menu']]
    print()
    print_table(['編號', '品名', '價格'], rows)


def main():
    address = zen_utils.parse_command_line('點餐與管理系統 — 顧客端')
    conn = connect_or_exit(address)
    print('已連線到伺服器 {}:{}'.format(*address))
    try:
        while True:
            print(OPTIONS)
            choice = input('請選擇> ').strip()
            if choice == '1':
                show_menu(conn)
            elif choice == '0':
                break
            else:
                print('沒有這個選項，請重新輸入')
    except ConnectionLost as e:
        print(e)
    except (EOFError, KeyboardInterrupt):
        print()
    finally:
        conn.close()
        print('已離開，謝謝光臨！')


if __name__ == '__main__':
    main()
