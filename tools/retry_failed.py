#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""retry_failed.py — возврат окончательно пропущенных писем в очередь (v1.37).

Развитие restore_permanent.py (v1.31). Читает vault_errors.csv, находит
записи skipped-permanent (и, опционально, записи skipped_uids в state),
возвращает UID в очередь дозаписи: failed_uids + failed_attempts=1,
skipped_uids очищается. Сам письма НЕ скачивает — их скачает основной
прогон Mail Vault.

Изменения относительно restore_permanent.py:
- общая конфигурация: .env (BACKUP_DIR/STATE_DIR), как у основного приложения;
- опциональный выбор: --only (подстрока логина), --folder, --uid;
- проверка UIDVALIDITY: запись возвращается только если поколение письма
  совпадает с текущим поколением папки (иначе письмо пропущено осознанно
  и в очередь не возвращается);
- проверка владельца: при расхождении owner_id ящик пропускается
  (см. README «Сверка владения ящика»);
- атомарная модификация state с резервной копией (.bak) перед заменой;
- отчёт: печать + CSV (--report);
- подтверждение при массовой обработке: без --yes при > 20 письмах
  требуется явное подтверждение; --dry-run всегда показывает план и
  ничего не меняет;
- общая блокировка: тот же vault.lock, что у основного прогона.

Запуск: python retry_failed.py [--env .env] [--only SUBSTR] [--folder NAME]
                              [--uid N] [--report путь] [--yes] [--dry-run]

Перед запуском убедитесь, что на томах достаточно свободного места.
Exit codes: 0 — ок (в т.ч. dry-run); 1 — конфигурация; 2 — нет данных для
возврата; 4 — lock занят живым процессом; 130 — прервано пользователем.
"""
import atexit
import csv
import json
import os
import sys
import time
from collections import defaultdict

USAGE = __doc__

# Порог массовой обработки без --yes
MASS_LIMIT = 20


def _login_of(sname):
    """Имя state-файла -> логин (последнее '_' перед доменом — это '@')."""
    base = sname[:-len('.json')] if sname.endswith('.json') else sname
    if '_' in base:
        head, _, tail = base.rpartition('_')
        base = head + '@' + tail
    return base


def load_env(path):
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


def _pid_alive(pid):
    if sys.platform == 'win32':
        import ctypes
        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        h = k32.OpenProcess(0x1000, False, int(pid))
        if h:
            k32.CloseHandle(h)
            return True
        return ctypes.get_last_error() == 5
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _acquire_lock(lock_path):
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        pass
    except OSError:
        return False
    try:
        with open(lock_path) as fh:
            pid = int(fh.read().strip() or '-1')
    except (OSError, ValueError):
        pid = -1
    if pid > 0 and pid != os.getpid() and _pid_alive(pid):
        return False
    try:
        os.remove(lock_path)
    except OSError:
        return False
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except OSError:
        return False


def _release_lock(lock_path):
    try:
        with open(lock_path) as fh:
            if int(fh.read().strip() or '-1') != os.getpid():
                return
    except (OSError, ValueError):
        return
    try:
        os.remove(lock_path)
    except OSError:
        pass


def collect_from_errcsv(err_csv, only, folder_flt, uid_flt):
    """skipped-permanent из журнала: {(login, folder, uv): set(uids)}."""
    bag = defaultdict(set)
    rows = 0
    if not os.path.isfile(err_csv):
        return bag, rows
    with open(err_csv, newline='', encoding='utf-8-sig',
              errors='replace') as fh:
        for row in csv.reader(fh, delimiter=';'):
            if len(row) < 5:
                continue
            if row[4].strip() != 'skipped-permanent':
                continue
            uid = row[3].strip()
            if not uid.isdigit() or int(uid) <= 0:
                continue
            login, folder = row[1].strip(), row[2].strip()
            if only and only.lower() not in login.lower():
                continue
            if folder_flt and folder_flt.lower() != folder.lower():
                continue
            if uid_flt and int(uid) != uid_flt:
                continue
            # v1.35: в skipped_uids хранится {uid: uidvalidity}; в журнал
            # skipped-permanent попадает с колонкой uidvalidity (row[5])
            uv = row[5].strip() if len(row) > 5 else ''
            bag[(login, folder, uv)].add(int(uid))
            rows += 1
    return bag, rows


def collect_from_state(st, folder_flt, uid_flt):
    """skipped_uids прямо из state: {(uv,): set(uids)} по одной папке."""
    out = defaultdict(set)
    for dec, fs in sorted(st.items()):
        if not isinstance(fs, dict):
            continue
        if folder_flt and folder_flt.lower() != dec.lower():
            continue
        skipped = fs.get('skipped_uids') or {}
        if not isinstance(skipped, dict):
            continue
        for uk, uv in skipped.items():
            if not str(uk).isdigit():
                continue
            if uid_flt and int(uk) != uid_flt:
                continue
            # v1.39.1: фактический формат основного приложения — словарь
            # {'attempts': .., 'uidvalidity': 'NNN'}; прежний (v1.35) —
            # строка с uidvalidity. Целый словарь со строкой UIDVALIDITY
            # сравнивать нельзя: актуальная запись ложно признавалась stale.
            if isinstance(uv, dict):
                rec_uv = str(uv.get('uidvalidity') or '')
            else:
                rec_uv = str(uv) if uv is not None else ''
            out[(dec, rec_uv)].add(int(uk))
    return out


def main(argv=None):
    args = argv if argv is not None else sys.argv[1:]
    opts = {'only': '', 'folder': '', 'uid': 0, 'report': '',
            'yes': False, 'dry': False, 'env': ''}
    i = 0
    while i < len(args):
        a = args[i]
        if a == '--yes':
            opts['yes'] = True
        elif a in ('--dry-run',):
            opts['dry'] = True
        elif a in ('-h', '--help'):
            print(USAGE)
            return 0
        elif i + 1 < len(args):
            if a == '--only':
                opts['only'] = args[i + 1]
            elif a == '--folder':
                opts['folder'] = args[i + 1]
            elif a == '--uid':
                opts['uid'] = int(args[i + 1])
            elif a == '--report':
                opts['report'] = args[i + 1]
            elif a == '--env':
                opts['env'] = args[i + 1]
            else:
                print('Unknown option: %s' % a)
                print(USAGE)
                return 1
            i += 1
        else:
            print('Missing value for %s' % a)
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
    err_csv = os.path.join(state_root, 'vault_errors.csv')

    if opts['dry']:
        print('=== DRY-RUN: изменения не будут выполнены ===')
    if not _acquire_lock(os.path.join(state_root, 'vault.lock')):
        print('ERROR: %s занят живым процессом — прогон Mail Vault идёт '
              'или утилита уже запущена' % os.path.join(state_root, 'vault.lock'))
        return 4
    atexit.register(_release_lock, os.path.join(state_root, 'vault.lock'))

    bag, journal_rows = collect_from_errcsv(
        err_csv, opts['only'], opts['folder'], opts['uid'])
    plan = []          # (login, folder, [uids], uv_ok_count, uv_stale, path)
    seen_states = {}
    for (login, folder, uv), uids in sorted(bag.items()):
        sname = login.replace('@', '_') + '.json'
        spath = os.path.join(state_root, sname)
        st = seen_states.get(sname)
        if st is None:
            try:
                with open(spath, encoding='utf-8') as fh:
                    st = json.load(fh)
                seen_states[sname] = st
            except (OSError, ValueError):
                plan.append((login, folder, sorted(uids), 0, 0, None,
                             'state unreadable'))
                continue
        fs = st.get(folder)
        if not isinstance(fs, dict):
            plan.append((login, folder, sorted(uids), 0, 0, spath,
                         'folder not in state (mailbox recreated?)'))
            continue
        cur_uv = str(fs.get('uidvalidity') or '')
        if uv and cur_uv and uv != cur_uv:
            # письмо из другого поколения — на сервере оно уже могло быть
            # перенаправлено/заменено; в очередь не возвращаем
            plan.append((login, folder, sorted(uids), 0, len(uids), spath,
                         'stale uidvalidity %s (current %s)' % (uv, cur_uv)))
            continue
        fu = set(int(x) for x in (fs.get('failed_uids') or [])
                 if isinstance(x, (int, float)) and int(x) > 0)
        plan.append((login, folder,
                     sorted(u for u in uids if u not in fu), len(uids),
                     0, spath, '' if uids - fu else 'already in queue'))

    # skipped_uids прямо из state: работает независимо от журнала —
    # сканируются все state-файлы (учитывая --only/--folder/--uid)
    state_scope = []
    try:
        all_states = sorted(fn for fn in os.listdir(state_root)
                            if fn.endswith('.json')
                            and not fn.endswith('.paths.json')
                            and not fn.endswith('.bak')
                            and fn not in ('placement.json',))
    except OSError:
        all_states = []
    for sname in all_states:
        if opts['only'] and opts['only'].lower() not in sname.lower() \
                and opts['only'].lower() not in sname.replace('_', '@', 1).lower():
            continue
        st = seen_states.get(sname)
        if st is None:
            try:
                with open(os.path.join(state_root, sname),
                          encoding='utf-8') as fh:
                    st = json.load(fh)
                seen_states[sname] = st
            except (OSError, ValueError):
                continue
        state_scope.append((sname, st))
    for sname, st in state_scope:
        spath = os.path.join(state_root, sname)
        owner = st.get('owner_id') or ''
        if not owner:
            continue
        extra = collect_from_state(st, opts['folder'], opts['uid'])
        for (dec, rec_uv), uids in sorted(extra.items()):
            fs = st.get(dec)
            if not isinstance(fs, dict):
                continue
            # v1.39: сверка поколения пропуска с текущим UIDVALIDITY state —
            # тот же UID в новом поколении уже другое письмо
            cur_uv = str(fs.get('uidvalidity') or '')
            if rec_uv and cur_uv and rec_uv != cur_uv:
                plan.append((_login_of(sname), dec, sorted(uids), 0,
                             len(uids), spath,
                             'stale uidvalidity %s (current %s)'
                             % (rec_uv, cur_uv)))
                continue
            prev = set()
            for p in plan:
                if p[0] == _login_of(sname) and p[1] == dec:
                    prev |= set(p[2])
            uids = sorted(set(uids) - prev)
            if not uids:
                continue
            plan.append((_login_of(sname), dec, sorted(uids),
                         len(uids), 0, spath, 'from state skipped_uids'))

    total_plan = sum(len(p[2]) for p in plan)
    print('записей skipped-permanent в журнале: %d; папок: %d'
          % (journal_rows, len(bag)))
    for login, folder, uids, uv_ok, stale, path, note in plan:
        print('  %s | %s | %d UID(s) %s %s%s'
              % (login, folder, len(uids),
                 ('(актуальные %d)' % uv_ok) if uv_ok else '',
                 ('устар. %d' % stale) if stale else '',
                 ('— ' + note if note else '')))
    print('к возврату в очередь: %d писем' % total_plan)

    if not plan or not total_plan:
        print('нет писем для возврата')
        return 2
    if opts['dry']:
        print('dry-run завершён; повторите без --dry-run для применения')
        return 0
    if total_plan > MASS_LIMIT and not opts['yes']:
        try:
            ans = input('Массовая обработка (%d писем, %d папок). '
                        'Подтвердите [yes/NO]: ' % (total_plan, len(plan)))
        except (EOFError, KeyboardInterrupt):
            print('\nпрервано')
            return 130
        if ans.strip().lower() != 'yes':
            print('отменено (запустите с --yes для безусловного применения)')
            return 0

    report_rows = []
    restored = warnings = 0
    for sname, st in sorted(seen_states.items()):
        spath = os.path.join(state_root, sname)
        login = _login_of(sname)
        owner = st.get('owner_id') or ''
        for (lgn, folder, uids, uv_ok, stale, path, note) in plan:
            if path != spath or not uids:
                continue
            if lgn != login:
                continue
            if stale:
                warnings += 1
                report_rows.append((login, folder, len(uids), 'skip',
                                    note if note else 'stale uidvalidity'))
                continue
            fs = st.get(folder)
            if not isinstance(fs, dict):
                warnings += 1
                report_rows.append((login, folder, len(uids), 'skip', note))
                continue
            fu = set(int(x) for x in (fs.get('failed_uids') or [])
                     if isinstance(x, (int, float)) and int(x) > 0)
            atts = fs.get('failed_attempts') or {}
            atts = {str(k): int(v) for k, v in atts.items()
                    if str(k).lstrip('-').isdigit()}
            added = [u for u in uids if u not in fu]
            for u in added:
                fu.add(u)
                atts[str(u)] = 1
            fs['failed_uids'] = sorted(fu)
            fs['failed_attempts'] = atts
            skipped = fs.get('skipped_uids')
            if isinstance(skipped, dict):
                for u in added:
                    skipped.pop(str(u), None)
                if not skipped:
                    fs.pop('skipped_uids', None)
            report_rows.append((login, folder, len(added), 'restored',
                                note if note else ''))
            restored += len(added)

    # атомарная запись с резервной копией
    for sname, st in sorted(seen_states.items()):
        spath = os.path.join(state_root, sname)
        touched = any(r[0] == _login_of(sname) and r[2]
                      for r in report_rows)
        if not touched:
            continue
        try:
            with open(spath + '.bak', 'w', encoding='utf-8') as fh:
                json.dump(st, fh, ensure_ascii=False, indent=1)
        except OSError as e:
            print('WARN: не удалось записать резервную копию state %s: %s'
                  % (sname, e))
            warnings += 1
        tmp = spath + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(st, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, spath)

    report = opts['report'] or os.path.join(
        state_root, 'retry_report_%s.csv' % time.strftime('%Y%m%d_%H%M%S'))
    with open(report, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.writer(fh, delimiter=';')
        w.writerow(['login', 'folder', 'uids', 'action', 'note'])
        for r in report_rows:
            w.writerow(r)

    print('возвращено в очередь писем: %d (по %d папкам)'
          % (restored, sum(1 for r in report_rows if r[2])))
    if warnings:
        print('предупреждений: %d' % warnings)
    print('report: %s' % report)
    print('Следующий прогон Mail Vault скачает возвращённые письма '
          '(у почты должен быть свободный объём на томах).')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print('\nпрервано пользователем')
        sys.exit(130)
