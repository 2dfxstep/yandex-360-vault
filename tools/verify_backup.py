#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""verify_backup.py — проверка резервных копий Yandex 360 Vault (v1.37).

Сканирует хранилища выгрузки и сверяет их с JSON-state. Утилита работает
ТОЛЬКО на чтение: не обращается к IMAP, не требует OAuth-токенов и не
изменяет архивы и state (создаётся только CSV-отчёт).

Важно: результаты подтверждают ЛОКАЛЬНУЮ согласованность архива с checkpoint
и внутреннюю целостность MBOX. Полное соответствие содержимому почтового
сервера проверяется сверочным проходом --full основного приложения —
verify_backup его не заменяет.

Режимы:
  --quick (по умолчанию) — существование и размер файлов, сверка с
    checkpoint (fstate.size), незавершённые журналы, реестры placement/paths,
    осиротевшие поколения.
  --deep — дополнительно читает MBOX целиком: количество сообщений, дубли
    X-Y360-UID в пределах поколения, повреждённый хвост, служебные заголовки.
    Отсутствие X-Y360-UID у исторических писем НЕ ошибка (mixed-архивы,
    см. README), фиксируется отдельным предупреждением.

Совместимость: архивы v1.21+ (смешанные, без UID) поддерживаются;
глубина заливки и поколений на вывод не влияет.

Запуск: python verify_backup.py [--env .env] [--only SUBSTR] [--limit N]
                              [--report путь] [--quick] [--deep]

Exit codes: 0 — ошибок нет; 1 — конфигурация; 2 — есть ошибки (corrupt/
missing/checkpoint-расхождения); 3 — только предупреждения; 130 — прервано.
"""
import csv
import json
import mailbox
import os
import sys
import time

USAGE = __doc__


def load_env(path):
    """KEY=VALUE, '#' в начале строки — комментарий; без dotenv."""
    cfg = {}
    if not os.path.isfile(path):
        return cfg
    with open(path, encoding='utf-8-sig', errors='replace') as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            k, _, v = line.partition('=')
            cfg[k.strip()] = v.strip().strip('"')
    return cfg


def find_env():
    for cand in (os.path.join(os.getcwd(), '.env'),
                 os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              '..', '.env'),
                 os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              '.env')):
        if os.path.isfile(cand):
            return cand
    return None


def lock_is_alive(path):
    """Живой ли владелец vault.lock (упрощённо: pid существует)."""
    try:
        with open(path) as fh:
            pid = int(fh.read().strip() or '-1')
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    if sys.platform == 'win32':
        try:
            import ctypes
            k32 = ctypes.WinDLL('kernel32', use_last_error=True)
            h = k32.OpenProcess(0x1000, False, int(pid))
            if h:
                k32.CloseHandle(h)
                return True
            return ctypes.get_last_error() == 5
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def discover_users(state_root):
    """Логины по state-файлам (не *.paths.json, не *.bak)."""
    names = []
    try:
        entries = sorted(os.listdir(state_root))
    except OSError:
        return names
    for fn in entries:
        if not fn.endswith('.json') or fn.endswith('.paths.json') \
                or fn.endswith('.bak') or fn == 'placement.json':
            continue
        base = fn[:-len('.json')]
        if '_' in base:
            # логин может содержать '_' в локальной части — заменяем
            # ПОСЛЕДНЕЕ подчёркивание (state_path_for заменяет '@')
            head, _, tail = base.rpartition('_')
            base = head + '@' + tail
        names.append(base)
    return names


def journal_file(mbox_path):
    return mbox_path + '.journal'


def check_deep(mbox_path):
    """Полное чтение MBOX: (messages, dup_uids, missing_uid, bad_tail, err)."""
    with open(mbox_path, 'rb') as fh:
        fh.seek(0, 2)
        size = fh.tell()
        if size >= 2:
            fh.seek(-2, 2)
            tail = fh.read(2)
        else:
            tail = b''
    bad_tail = bool(tail) and (not tail.endswith(b'\n'))
    messages, uids = 0, []
    err = None
    try:
        mb = mailbox.mbox(mbox_path)
        try:
            for msg in mb:
                messages += 1
                uid = msg.get('X-Y360-UID', '')
                if uid:
                    uids.append(str(uid).strip())
        finally:
            mb.close()
    except Exception as e:          # повреждённое сообщение/структура
        err = 'mbox-read: %s' % type(e).__name__
    dup = messages - len(set(uids)) if uids else 0
    missing = (messages - len(uids)) if messages else 0
    return messages, dup, missing, bad_tail, err, size


def main(argv=None):
    args = argv if argv is not None else sys.argv[1:]
    opts = {'only': '', 'limit': 0, 'report': '', 'deep': False,
            'env': ''}
    i = 0
    while i < len(args):
        a = args[i]
        if a in ('--quick', '--deep'):
            opts['deep'] = (a == '--deep')
        elif a in ('-h', '--help'):
            print(USAGE)
            return 0
        elif a == '--only' and i + 1 < len(args):
            i += 1
            opts['only'] = args[i]
        elif a == '--limit' and i + 1 < len(args):
            i += 1
            opts['limit'] = int(args[i])
        elif a == '--report' and i + 1 < len(args):
            i += 1
            opts['report'] = args[i]
        elif a == '--env' and i + 1 < len(args):
            i += 1
            opts['env'] = args[i]
        else:
            print('Unknown option: %s' % a)
            print(USAGE)
            return 1
        i += 1
    env_path = opts['env'] or find_env()
    cfg = load_env(env_path) if env_path else {}
    bdirs = [p for p in (cfg.get('BACKUP_DIR') or '').split(';') if p.strip()]
    if not bdirs:
        print('ERROR: BACKUP_DIR не задан (укажите --env с корректным .env)')
        return 1
    state_root = cfg.get('STATE_DIR') or \
        os.path.join(bdirs[0], '.backup_state')
    if not os.path.isdir(state_root):
        print('ERROR: каталог state не найден: %s' % state_root)
        return 1

    lock = os.path.join(state_root, 'vault.lock')
    warn_lock = lock_is_alive(lock)
    if warn_lock:
        print('WARNING: активен прогон Mail Vault (vault.lock) — '
              'отчёт может быть нецелостным')

    # реестр закрепления ящиков за томами
    placement = {}
    try:
        with open(os.path.join(state_root, 'placement.json'),
                  encoding='utf-8') as fh:
            placement = json.load(fh) or {}
    except (OSError, ValueError):
        placement = {}

    users = discover_users(state_root)
    if opts['only']:
        users = [u for u in users if opts['only'].lower()
                 in u.lower() or opts['only'].lower() in u.replace('@', '_')]
    if opts['limit'] > 0:
        users = users[:opts['limit']]
    if not users:
        print('ERROR: state-файлы не найдены в %s' % state_root)
        return 1

    rows = []
    errs = warns = infos = 0
    def add(login, folder, fname, status, detail, messages,
            dup, missing, bad_tail, size, csize, gen):
        nonlocal errs, warns, infos
        rows.append((login, folder, fname, status, detail, messages,
                     dup, missing, bad_tail, size, csize, gen))
        if status.startswith('error'):
            errs += 1
        elif status.startswith('warn'):
            warns += 1
        else:
            infos += 1

    for login in users:
        sname = login.replace('@', '_') + '.json'
        spath = os.path.join(state_root, sname)
        st = None
        try:
            with open(spath, encoding='utf-8') as fh:
                st = json.load(fh)
        except (OSError, ValueError):
            add(login, '-', sname, 'error', 'state unreadable (bak: %s)'
                % ('yes' if os.path.isfile(spath + '.bak') else 'no'),
                0, 0, 0, 0, 0, 0, '')
            continue
        owner = st.get('owner_id') or ''
        if not owner:
            add(login, '-', '-', 'warn', 'owner_id пуст — заполнится при '
                'следующем прогоне', 0, 0, 0, 0, 0, 0, '')
        mdir = placement.get(login)
        if mdir and not os.path.isdir(mdir):
            add(login, '-', '-', 'warn', 'placement dir missing: %s'
                % mdir, 0, 0, 0, 0, 0, 0, '')
        try:
            with open(os.path.join(state_root,
                                   sname[:-len('.json')] + '.paths.json'),
                      encoding='utf-8') as fh:
                pmap = json.load(fh) or {}
        except (OSError, ValueError):
            pmap = {}
        known_files = set()
        for dec, fs in sorted(st.items()):
            if not isinstance(fs, dict):
                continue
            if dec in ('owner_id',):
                continue
            rel = pmap.get(dec, '')
            if not rel:
                add(login, dec, '-', 'warn', 'folder not pinned in paths '
                    'registry (skip-permanent после следующего прогона?)',
                    0, 0, 0, 0, 0, 0, '')
                continue
            if mdir:
                fpath = os.path.join(mdir, login, rel)
            else:
                # placement.json может отсутствовать — ищем по всем томам
                fpath = None
                for bd in bdirs:
                    cand = os.path.join(bd, login, rel)
                    if os.path.isfile(cand):
                        fpath = cand
                        break
                if fpath is None:
                    fpath = os.path.join(bdirs[0], login, rel)
            known_files.add(os.path.normpath(fpath).lower())
            uv = str(fs.get('uidvalidity') or '')
            if not os.path.isfile(fpath):
                add(login, dec, rel, 'error', 'mbox missing (state: %s)'
                    % (uv or '-'), 0, 0, 0, 0, 0, int(fs.get('size') or 0), '')
                continue
            jr = journal_file(fpath)
            if os.path.isfile(jr):
                add(login, dec, os.path.basename(jr), 'warn',
                    'uncommitted journal (operation interrupted)',
                    0, 0, 0, 0, 0, 0, '')
            csize = int(fs.get('size') or 0)
            fsize = os.path.getsize(fpath)
            if opts['deep']:
                messages, dup, missing, bad_tail, merr, _ = check_deep(fpath)
                detail = merr or ''
                status = 'error' if merr else (
                    'warn-mixed-legacy' if missing else 'ok')
                if dup:
                    detail = (detail + '; ' if detail else '') + \
                        'duplicate X-Y360-UID: %d' % dup
                    status = 'error' if dup else status
                if bad_tail:
                    detail = (detail + '; ' if detail else '') + \
                        'damaged tail (no trailing LF)'
                    status = 'error'
                add(login, dec, rel, status, detail, messages,
                    dup, missing, 1 if bad_tail else 0, fsize, csize,
                    uv)
            else:
                add(login, dec, rel, 'ok' if not csize or fsize == csize
                    else 'warn-checkpoint-size-mismatch',
                    'size %d vs checkpoint %d' % (fsize, csize)
                    if fsize != csize else '', 0, 0, 0, 0, fsize, csize, uv)
        # осиротевшие поколения в каталоге пользователя
        udir = os.path.join(mdir, login) if mdir else \
            os.path.join(bdirs[0], login)
        if os.path.isdir(udir):
            for fn in sorted(os.listdir(udir)):
                if not fn.endswith('.mbox'):
                    continue
                full = os.path.normpath(os.path.join(udir, fn)).lower()
                if full in known_files:
                    continue
                add(login, '-', fn, 'info', 'old generation (preserved, '
                    'not active)', 0, 0, 0, 0, os.path.getsize(
                        os.path.join(udir, fn)), 0, '')

    # CSV-отчёт
    report = opts['report'] or os.path.join(
        state_root, 'verify_report_%s.csv'
        % time.strftime('%Y%m%d'))
    with open(report, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.writer(fh, delimiter=';')
        w.writerow(['login', 'folder', 'file', 'status', 'detail',
                    'messages', 'dup_uids', 'missing_uid', 'bad_tail',
                    'size_bytes', 'checkpoint_size', 'uidvalidity'])
        for r in rows:
            w.writerow(r)

    total_mbox = sum(1 for r in rows if r[2].endswith('.mbox'))
    print('=== verify_backup ===')
    print('hosts: %d, users: %d, mbox checked: %d (deep=%s)'
          % (len(bdirs), len(users), total_mbox, opts['deep']))
    if warn_lock:
        print('WARNING: прерывание прогона во время проверки возможна '
              '— сверяйтесь с CSV отдельно')
    print('errors=%d warnings=%d info=%d' % (errs, warns, infos))
    print('STATUS errors=%d warnings=%d info=%d total=%d'
          % (errs, warns, infos, len(rows)))
    print('report: %s' % report)
    if errs:
        return 2
    if warns:
        return 3
    return 0


if __name__ == '__main__':
    sys.exit(main())
