"""
點餐與管理系統 — 顧客端

用法：
    python customer_client.py 127.0.0.1          連到這台電腦上的伺服器
    python customer_client.py 192.168.x.x        連到其他電腦上的伺服器
    python customer_client.py 127.0.0.1 -p 1060  指定埠號（預設 1060）

功能：報桌號、看菜單、點餐、查自己這桌的訂單狀態。
顧客送出的訂單不能取消、也不能刪除（點錯請找櫃檯作廢）。
"""

import sys

import zen_utils
from client_base import (CannotConnect, CheckedOut, ConnectionLost, ServerConnection, ask_int,
                         ask_yes_no, change_request, print_table, remind_ctrl_c)
from protocol import (MAX_ITEMS_PER_ORDER, MAX_QTY, MAX_TABLE, MIN_QTY, MIN_TABLE,
                      STATUS_LABELS, describe_items)

OPTIONS = """
======== 顧客點餐（{table} 號桌）========
  1. 看菜單
  2. 點餐
  3. 查我的訂單
  0. 離開
======================================"""


def fetch_menu(conn):
    """向伺服器要菜單；失敗時印出原因並回傳 None。"""
    reply = conn.request('MENU')
    if not reply.get('ok'):
        print('錯誤：{}'.format(reply.get('error')))
        return None
    return reply['menu']


def print_menu(menu):
    print()
    print_table(['編號', '品名', '價格'],
                [[dish['id'], dish['name'], dish['price']] for dish in menu])


def show_menu(conn):
    menu = fetch_menu(conn)
    if menu is not None:
        print_menu(menu)


def login(conn):
    """輸入桌號並向伺服器報到（HELLO），成功後回傳桌號。"""
    while True:
        table = ask_int('請輸入桌號（{}–{}）> '.format(MIN_TABLE, MAX_TABLE),
                        MIN_TABLE, MAX_TABLE)
        reply = conn.hello(role='customer', table=table)
        if reply.get('ok'):
            print('已連線到伺服器 {}:{}'.format(*conn.address))
            return table
        print('錯誤：{}'.format(reply.get('error')))


def choose_dishes(dishes):
    """讓顧客一道一道加菜，回傳 {菜品編號: 數量}；什麼都沒點就回傳空的。

    每道菜可以先打編號、再打數量，也可以打在同一行，例如「1 2」= 1 號菜 2 份。
    """
    cart = {}
    print('\n輸入菜品編號和數量，例如「1 2」= 1 號菜 2 份（也可以先打編號、再打數量）。')
    print('可以一直加，輸入 0 結束。')
    while True:
        try:
            numbers = [int(part) for part in input('菜品編號（0 = 結束）> ').split()]
        except ValueError:
            numbers = []
        if len(numbers) not in (1, 2):
            print('請輸入菜品編號，或「編號 數量」，例如 1 2')
            continue
        dish_id = numbers[0]
        if dish_id == 0:
            return cart
        if dish_id not in dishes:
            print('菜單上沒有編號 {} 的菜'.format(dish_id))
            continue
        if dish_id not in cart and len(cart) >= MAX_ITEMS_PER_ORDER:
            print('一張訂單最多 {} 道不同的菜'.format(MAX_ITEMS_PER_ORDER))
            continue
        name = dishes[dish_id]['name']
        already = cart.get(dish_id, 0)
        if already >= MAX_QTY:
            print('{} 已經點了 {} 份，不能再加'.format(name, already))
            continue
        most = MAX_QTY - already
        if len(numbers) == 2:
            qty = numbers[1]
            if not MIN_QTY <= qty <= most:
                print('數量請輸入 {}–{} 之間的數字'.format(MIN_QTY, most))
                continue
        else:
            qty = ask_int('數量（{}–{}）> '.format(MIN_QTY, most), MIN_QTY, most)
        cart[dish_id] = already + qty
        print('已加入：{} x{}（這道菜目前共 {} 份）'.format(name, qty, cart[dish_id]))


def show_details(cart, dishes):
    """印出這次點餐的明細和總金額。"""
    rows = []
    total = 0
    for dish_id, qty in cart.items():
        dish = dishes[dish_id]
        subtotal = dish['price'] * qty
        total += subtotal
        rows.append([dish['name'], dish['price'], qty, subtotal])
    print('\n======== 訂單明細 ========')
    print_table(['品名', '單價', '數量', '小計'], rows)
    print('總金額：{} 元'.format(total))


def show_order_result(reply):
    """印出送單的結果。"""
    if reply.get('ok'):
        order = reply['order']
        print('點餐成功！訂單編號 #{}，金額 {} 元，狀態：{}'.format(
            order['id'], order['total'], STATUS_LABELS.get(order['status'], order['status'])))
    elif reply.get('menu_changed'):
        print('\n{}'.format(reply.get('error')))
    else:
        print('點餐失敗：{}'.format(reply.get('error')))


def place_order(conn):
    menu = fetch_menu(conn)
    if menu is None:
        return
    print_menu(menu)
    dishes = {dish['id']: dish for dish in menu}

    cart = choose_dishes(dishes)
    if not cart:
        print('沒有點任何東西，已取消這次點餐')
        return

    while True:
        show_details(cart, dishes)
        print('注意：送出後就不能取消，請確認無誤。')
        if not ask_yes_no('確定送出？(y/n)> '):
            print('已放棄這次點餐，沒有送出')
            return

        # 附上確認時看到的品名和價格；如果菜單剛好被改了，伺服器會拒絕，請顧客重新確認
        items = [{'id': dish_id, 'qty': qty,
                  'name': dishes[dish_id]['name'], 'price': dishes[dish_id]['price']}
                 for dish_id, qty in cart.items()]
        try:
            reply = change_request(conn, 'ORDER', show_order_result, items=items)
        except ConnectionLost as e:
            raise ConnectionLost(
                '{}\n注意：剛才的訂單不確定有沒有成立。請重新開啟程式，'
                '先選「3. 查我的訂單」確認，不要直接再點一次。'.format(e))
        if reply.get('ok') or not reply.get('menu_changed'):
            return

        # 菜單在顧客確認的時候被改了：拿最新菜單，重新顯示明細再問一次
        old_names = {dish_id: dishes[dish_id]['name'] for dish_id in cart}
        menu = fetch_menu(conn)
        if menu is None:
            return
        dishes = {dish['id']: dish for dish in menu}
        for dish_id in list(cart):
            if dish_id not in dishes:
                print('「{}」已經下架，從這次點餐移除'.format(old_names[dish_id]))
                del cart[dish_id]
        if not cart:
            print('點的菜都下架了，已取消這次點餐')
            return
        print('以下是更新後的內容，請再確認一次：')


def show_my_orders(conn, table):
    reply = conn.request('MY_ORDERS')
    if not reply.get('ok'):
        print('錯誤：{}'.format(reply.get('error')))
        return
    orders = reply['orders']
    if not orders:
        print('\n{} 號桌目前沒有訂單'.format(table))
        return
    rows = [['#{}'.format(order['id']),
             order['created_at'][11:16],          # 只顯示「時:分」
             describe_items(order['items']),
             order['total'],
             STATUS_LABELS.get(order['status'], order['status'])]
            for order in orders]
    print()
    print_table(['訂單', '時間', '品項', '金額', '狀態'], rows)


def main():
    """執行顧客端。連不上伺服器時回傳 1（給作業系統的結束碼）。"""
    address = zen_utils.parse_command_line('點餐與管理系統 — 顧客端')
    conn = ServerConnection(address, connect=False)    # 打完桌號才連線（見 hello()）
    try:
        table = login(conn)
        while True:
            try:
                print(OPTIONS.format(table=table))
                choice = input('請選擇> ').strip()
                if choice == '1':
                    show_menu(conn)
                elif choice == '2':
                    place_order(conn)
                elif choice == '3':
                    show_my_orders(conn, table)
                elif choice == '0':
                    break
                else:
                    print('沒有這個選項，請重新輸入')
                remind_ctrl_c(conn)
            except KeyboardInterrupt:
                # 在選單或操作途中按 Ctrl+C：取消目前的動作，不會直接關掉程式
                print('\n（已取消。要離開請選 0）')
    except CannotConnect as e:
        print(e)
        return 1
    except CheckedOut as e:
        print(e)                       # 櫃檯已經把這桌結清：這組客人的點餐結束
    except ConnectionLost as e:
        print(e)
    except (EOFError, KeyboardInterrupt):
        print()
    finally:
        conn.close()
        print('已離開，謝謝光臨！')
    return 0


if __name__ == '__main__':
    sys.exit(main())
