#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Возврат писем, похороненных skip-permanent, в очередь дозаписи Mail Vault.

Читает vault_errors.csv, находит строки 'skipped-permanent' и восстанавливает
их uid в state (failed_uids + failed_attempts=1). При следующем прогоне
v1.30 вернёт письма в todo (todo |= failed), FETCH повторится и письма
дозапишутся. Дублей нет: похороненные письма не успевали записаться в mbox.

Запуск: python restore_permanent.py
Перед запуском убедись, что на томах есть свободное место и прогон остановлен.
"""
import csv
import json
import os
import shutil
import sys
from collections import defaultdict

ERR_CSV = r'\\fileserver\share\mail_backup\vault_errors.csv'
STATE_DIR = r'\\fileserver\share\mail_backup\.backup_state'


def main():
    if not os.path.isfile(ERR_CSV):
        print('ERROR: нет файла %s' % ERR_CSV)
        return 2
    bag = defaultdict(set)
    rows = 0
    with open(ERR_CSV, newline='', encoding='utf-8-sig', errors='replace') as fh:
        for row in csv.reader(fh, delimiter=';'):
            if len(row) < 5:
                continue
            status = row[4].strip()
            if status != 'skipped-permanent':
                continue
            uid = row[3].strip()
            if not uid.isdigit() or int(uid) <= 0:
                continue
            bag[(row[1].strip(), row[2].strip())].add(int(uid))
            rows += 1
    print('похороненных записей: %d в %d папках' % (rows, len(bag)))

    total_restored = 0
    warnings = 0
    for (login, folder), uids in sorted(bag.items()):
        sname = login.replace('@', '_') + '.json'
        path = os.path.join(STATE_DIR, sname)
        if not os.path.isfile(path):
            print('WARN: нет state для %s (%s)' % (login, sname))
            warnings += 1
            continue
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                st = json.load(fh)
        except (OSError, ValueError) as e:
            print('WARN: не читается state %s: %s' % (sname, e))
            warnings += 1
            continue
        fs = st.get(folder)
        if not isinstance(fs, dict):
            print('WARN: %s | %s — папки нет в state (ящик пересоздан?)' % (login, folder))
            warnings += 1
            continue
        fu = set(int(x) for x in (fs.get('failed_uids') or [])
                 if isinstance(x, (int, float)) and int(x) > 0)
        atts = fs.get('failed_attempts') or {}
        atts = {str(k): int(v) for k, v in atts.items()
                if str(k).lstrip('-').isdigit()}
        added = uids - fu
        fu |= uids
        for u in uids:
            atts[str(u)] = 1
        fs['failed_uids'] = sorted(fu)
        fs['failed_attempts'] = atts
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(st, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        total_restored += len(added)
    print('возвращено в очередь писем: %d (по %d папкам)'
          % (total_restored, len(bag) - warnings))
    if warnings:
        print('предупреждений: %d' % warnings)
    return 0


if __name__ == '__main__':
    sys.exit(main())
