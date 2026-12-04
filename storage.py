"""
存檔工具：把資料存成 JSON 檔，伺服器重開後還讀得回來。
"""

import errno
import json
import os
import time

# 「已經被別人鎖住」時作業系統會給的錯誤碼（Windows 是 EACCES，Linux/macOS 是 EAGAIN/EWOULDBLOCK）
LOCK_CONFLICT_ERRNOS = {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK}


def load_json(path, default):
    """讀取 JSON 檔；檔案不存在就回傳 default。

    檔案存在但內容壞掉時會丟出 ValueError，
    讓伺服器停下來，而不是默默用空資料把舊資料蓋掉。
    """
    if not os.path.exists(path):
        return default
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def save_json(path, data):
    """安全地寫入 JSON 檔。

    先寫到暫存檔，寫完再一次換掉正式檔。
    這樣就算寫到一半當機，正式檔也不會只剩半份。
    """
    tmp_path = path + '.tmp'
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    # Windows 上防毒軟體可能剛好在掃這個檔案而暫時鎖住，稍等再試幾次
    for attempt in range(5):
        try:
            os.replace(tmp_path, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.1)


def lock_data_dir(data_dir):
    """鎖住資料夾，確保同一時間只有一個伺服器在使用這份資料。

    回傳一個檔案物件，伺服器執行期間要一直保留它；程式結束（包含當掉）時
    作業系統會自動解鎖，不會留下「鎖住打不開」的問題。
    已經有別的伺服器在用、或鎖檔建立不了時，丟出 RuntimeError（訊息會說明是哪一種）。
    """
    path = os.path.join(data_dir, 'server.lock')
    try:
        handle = open(path, 'a+')
    except OSError as e:
        raise RuntimeError('無法建立鎖檔 {}（{}）：請確認 data 資料夾存在、而且可以寫入'.format(path, e))
    try:
        if os.name == 'nt':
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        handle.close()
        if e.errno in LOCK_CONFLICT_ERRNOS:
            raise RuntimeError('另一個伺服器正在使用 {} 這份資料；同一份資料只能開一個伺服器'.format(data_dir))
        raise RuntimeError('無法鎖定 {}（{}）'.format(path, e))
    return handle
