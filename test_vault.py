# -*- coding: utf-8 -*-
import glob
import os, sys, shutil, tempfile, mailbox, re, time, subprocess, json
import email.header
import imaplib
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from y360_mail_vault import (
    imap_utf7_decode, imap_utf7_encode, imap_quote,
    parse_internaldate, uids_from_search, build_uid_set, search_uids_gt,
    is_conn_err, flags_to_mbox, mbox_message, folder_safe_path, folder_excluded,
    load_state, save_state, backup_folder, mailboxes_from_csv, TokenManager,
    ErrorsLog, _xoauth2_continuation, acquire_lock, release_lock,
    dir_for_mailbox,
)
import y360_mail_vault as mv
# v1.34: свободное место в тестах всегда «большое» (контейнерное /tmp мал);
# отдельные тесты этапа 4 подменяют mv.disk_free_bytes точечно
_disk_free_default = mv.disk_free_bytes
mv.disk_free_bytes = lambda path: 10 ** 15

def run_folder(conn, folder, path, st, cfg, log=None, full=False, dry=False,
               errlog=None, login='u@example.com', box=None, reconnect=None,
               prog=None, stop=None, save_cb=None, recreate=False):
    box = box if box is not None else {'imap': conn}
    reconnect = reconnect or (lambda: conn)
    res = backup_folder(box, reconnect, folder, path, st,
                        cfg or {}, log or (lambda m: None),
                        full=full, dry=dry, errlog=errlog, login=login,
                        prog=prog, stop=stop, save_cb=save_cb,
                        recreate=recreate)
    if prog is not None and not dry:
        processed = res.get('processed', res['copied'])
        total = res.get('total', processed) or processed
        rate = processed / max(res.get('sec', 0.1), 0.1) if processed else 0
        prog(login, folder, processed, total, res.get('bytes', 0), rate,
             final=True, status='done' if res['error'] is None
             else 'fail: %s' % str(res['error'])[:40])
    return res

def test_utf7():
    for n in ('Корзина', 'Спам', 'Отправленные', 'INBOX/Sub/Папка и дела',
              'Amp & Sons', 'INBOX', 'ТПК "ПЕГАС"'):
        assert imap_utf7_decode(imap_utf7_encode(n)) == n, n
    assert imap_utf7_encode('A&B') == 'A&-B'
    print('OK test_utf7')

def test_imap_quote():
    assert imap_quote('ТПК "ПЕГАС"') == '"ТПК \\"ПЕГАС\\""'
    assert imap_quote('\\Sent') == '"\\Sent"'
    print('OK test_imap_quote')

def test_parse_internaldate():
    dt = parse_internaldate('05-Jan-2023 10:00:00 +0300')
    assert dt is not None and dt.tzinfo is not None
    assert dt.utcoffset().total_seconds() == 3 * 3600
    assert (dt.year, dt.month, dt.day, dt.hour) == (2023, 1, 5, 10)
    assert parse_internaldate('мусор') is None
    print('OK test_parse_internaldate')

def test_uid_sets():
    assert build_uid_set([1, 2, 3, 7, 10, 11]) == '1:3,7,10:11'
    assert build_uid_set([5]) == '5'
    assert build_uid_set([]) == ''
    assert uids_from_search([b'1 2 3 11', b'4']) == [1, 2, 3, 4, 11]
    print('OK test_uid_sets')

def test_is_conn_err():
    assert is_conn_err(OSError('connection reset by peer'))
    assert is_conn_err('socket error: EOF')
    assert not is_conn_err(OSError('some other error'))
    assert not is_conn_err(None)
    print('OK test_is_conn_err')

class FakeConn:
    def __init__(self, uids=3, uidvalidity='777'):
        self.uids = list(range(1, uids + 1))
        self.uidvalidity = uidvalidity
        self.search_all_calls = 0
    def select(self, name, readonly=True):
        return 'OK', [str(len(self.uids)).encode()]
    def response(self, key):
        if key == 'UIDVALIDITY':
            return 'OK', [self.uidvalidity.encode()]
        return None, [None]
    def uid(self, cmd, *args):
        if cmd == 'SEARCH':
            if len(args) > 1 and args[1] == 'UID':
                n = int(str(args[2]).split(':')[0])
                sel = [u for u in self.uids if u >= n]
                if not sel and self.uids:
                    sel = [max(self.uids)]
                return 'OK', [b' '.join(str(u).encode() for u in sel)]
            self.search_all_calls += 1
            return 'OK', [b' '.join(str(u).encode() for u in self.uids)]
        if cmd == 'FETCH':
            out = []
            for u in self._expand(args[0]):
                raw = (b'From: x@y\r\nSubject: msg %d\r\n\r\nbody %d\r\n' % (u, u))
                meta = (b'1 (UID %d FLAGS (\\Seen) INTERNALDATE "05-Jan-2023 10:00:00 +0300")' % u)
                out.append((meta, raw))
            return 'OK', out
        raise NotImplementedError(cmd)
    @staticmethod
    def _expand(s):
        uids = []
        for part in s.split(','):
            if ':' in part:
                a, b = part.split(':')
                uids.extend(range(int(a), int(b) + 1))
            else:
                uids.append(int(part))
        return uids

def test_search_incremental():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        r1 = run_folder(FakeConn(uids=3), 'INBOX', p, st, {'VAULT_FULL_RESCAN_H': '24'})
        assert r1['copied'] == 3 and r1['error'] is None, r1
        assert st['last_uid'] == 3 and st['last_full'], st
        conn2 = FakeConn(uids=5)
        r2 = run_folder(conn2, 'INBOX', p, st, {'VAULT_FULL_RESCAN_H': '24'})
        assert r2['copied'] == 2 and r2['error'] is None, r2
        assert conn2.search_all_calls == 0, conn2.search_all_calls
        mb = mailbox.mbox(p); n = len(mb); mb.close(); assert n == 5
        conn3 = FakeConn(uids=6)
        r3 = run_folder(conn3, 'INBOX', p, st, {'VAULT_FULL_RESCAN_H': '0'})
        assert r3['copied'] == 1 and conn3.search_all_calls == 1, r3
    finally:
        shutil.rmtree(tmp)
    print('OK test_search_incremental')

def test_search_uids_gt_direct():
    class C:
        def uid(self, cmd, *args):
            assert args == (None, 'UID', '4:*'), args
            return 'OK', [b'5 6 3']
    assert search_uids_gt(C(), 3) == [5, 6]
    print('OK test_search_uids_gt_direct')

def test_flags_mbox():
    assert flags_to_mbox('\\Seen \\Flagged') == 'FR'
    assert flags_to_mbox('') == ''
    print('OK test_flags_mbox')

def test_mbox_message():
    raw = (b'From: a@b.ru\r\nTo: c@d.ru\r\nSubject: x\r\n\r\nbody\r\n')
    msg = mbox_message(raw, '\\Seen \\Flagged', '05-Jan-2023 10:00:00 +0300',
                       folder_label='Входящие', add_header=True)
    assert 'R' in msg.get_flags() and 'F' in msg.get_flags()
    assert 'Jan  5 07:00:00 2023' in msg.get_from(), msg.get_from()
    assert msg['X-Y360-Internaldate'] == '05-Jan-2023 10:00:00 +0300'
    print('OK test_mbox_message')

def test_safe_path():
    p = folder_safe_path('INBOX/Папка: дела?')
    assert ':' not in p and '?' not in p
    assert '"' not in folder_safe_path('ТПК "ПЕГАС"')
    print('OK test_safe_path')

def test_exclude():
    assert folder_excluded('Корзина', [])
    assert folder_excluded('INBOX/Спам', [])
    assert not folder_excluded('INBOX', [])
    assert folder_excluded('Архив/Trash', [])
    assert not folder_excluded('Trashbin', [])
    print('OK test_exclude')

def test_state():
    tmp = tempfile.mkdtemp()
    try:
        save_state(tmp, 'a@example.com', {'INBOX': {'last_uid': 5}})
        assert load_state(tmp, 'a@example.com') == {'INBOX': {'last_uid': 5}}
        assert load_state(tmp, 'none@example.com') == {}
    finally:
        shutil.rmtree(tmp)
    print('OK test_state')

def test_errors_log():
    tmp = tempfile.mkdtemp()
    try:
        path = os.path.join(tmp, 'e.csv')
        el = ErrorsLog(path)
        el.append(('t1', 'a@example.com', 'INBOX', 5, 'err one'))
        el.append(('t2', 'a@example.com', 'INBOX', 7, 'err two'))
        with open(path, encoding='utf-8-sig') as fh:
            lines = fh.read().strip().splitlines()
        assert len(lines) == 3, lines
        assert 'err two' in lines[2]
        ErrorsLog(None).append(('t', 'x', 'y', 1, 'z'))
    finally:
        shutil.rmtree(tmp)
    print('OK test_errors_log')

class FlakyConn(FakeConn):
    def __init__(self, uids=4, uidvalidity='777', fail_uids=()):
        super().__init__(uids, uidvalidity)
        self.fail_uids = set(fail_uids)
    def uid(self, cmd, *args):
        if cmd == 'FETCH':
            uids = self._expand(args[0])
            if len(uids) > 1:
                raise OSError('server hiccup')
            u = uids[0]
            if u in self.fail_uids:
                raise OSError('server error on uid %d' % u)
            raw = (b'From: x@y\r\nSubject: msg %d\r\n\r\nbody %d\r\n' % (u, u))
            meta = (b'1 (UID %d FLAGS (\\Seen) INTERNALDATE "05-Jan-2023 10:00:00 +0300")' % u)
            return 'OK', [(meta, raw)]
        return super().uid(cmd, *args)

def test_failed_uids_retry():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        r1 = run_folder(FlakyConn(uids=4, fail_uids=(3,)), 'INBOX', p, st,
                        {'FETCH_CHUNK': '4', 'VAULT_FULL_RESCAN_H': '24'})
        assert r1['copied'] == 3, r1
        assert st['failed_uids'] == [3], st
        mb = mailbox.mbox(p); assert len(mb) == 3; mb.close()
        r2 = run_folder(FakeConn(uids=4), 'INBOX', p, st,
                        {'VAULT_FULL_RESCAN_H': '24'})
        assert r2['retried'] == 1, r2
        assert st.get('failed_uids') is None, st
        mb = mailbox.mbox(p); n2 = len(mb); mb.close(); assert n2 == 4
    finally:
        shutil.rmtree(tmp)
    print('OK test_failed_uids_retry')

class BrokenConn(FakeConn):
    def __init__(self, uids=4):
        super().__init__(uids)
        self.broken = True
    def uid(self, cmd, *args):
        if cmd == 'FETCH' and self.broken and len(self._expand(args[0])) > 1:
            self.broken = False
            raise OSError('connection reset by peer')
        return super().uid(cmd, *args)

def test_batch_retry_with_reconnect():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        box = {'imap': BrokenConn(uids=4)}
        reconnects = []
        def reconnect():
            reconnects.append(1)
            box['imap'] = FakeConn(uids=4)
            return box['imap']
        r = run_folder(None, 'INBOX', p, st,
                       {'FETCH_CHUNK': '4', 'VAULT_FULL_RESCAN_H': '24',
                        'BATCH_RETRIES': '3', 'RECONNECT_DELAY': '0'},
                       box=box, reconnect=reconnect)
        assert r['copied'] == 4 and r['error'] is None, r
        assert len(reconnects) == 1, reconnects
        mb = mailbox.mbox(p); n = len(mb); mb.close(); assert n == 4
        assert st['last_uid'] == 4 and not st.get('failed_uids'), st
    finally:
        shutil.rmtree(tmp)
    print('OK test_batch_retry_with_reconnect')

def test_adaptive_chunk():
    tmp = tempfile.mkdtemp()
    try:
        class BigConn(FakeConn):
            def uid(self, cmd, *args):
                res = super().uid(cmd, *args)
                if cmd == 'FETCH':
                    out = [(item[0], b'x' * 1000000) for item in res[1]]
                    return 'OK', out
                return res
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        r = run_folder(BigConn(uids=4), 'INBOX', p, st,
                       {'FETCH_CHUNK': '16', 'FETCH_CHUNK_MIN': '1',
                        'CHUNK_MAX_BYTES': '1500000',
                        'VAULT_FULL_RESCAN_H': '24'})
        assert r['copied'] == 4, r
        assert st['max_size'] == 1000000, st['max_size']
        mb = mailbox.mbox(p); n = len(mb); mb.close(); assert n == 4
    finally:
        shutil.rmtree(tmp)
    print('OK test_adaptive_chunk')

def test_uidvalidity_reset():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        run_folder(FakeConn(uids=3, uidvalidity='1'), 'INBOX', p, st,
                   {'VAULT_FULL_RESCAN_H': '0'})
        r = run_folder(FakeConn(uids=2, uidvalidity='99'), 'INBOX', p, st,
                       {'VAULT_FULL_RESCAN_H': '0'})
        assert r['vchanged'] is True and r['copied'] == 2
        mb = mailbox.mbox(p); assert len(mb) == 2; mb.close()
        assert st['uidvalidity'] == '99'
    finally:
        shutil.rmtree(tmp)
    print('OK test_uidvalidity_reset')

def test_empty_and_full_and_dry():
    tmp = tempfile.mkdtemp()
    try:
        st = {}
        p = os.path.join(tmp, 'e.mbox')
        r = run_folder(FakeConn(uids=0), 'INBOX', p, st, {})
        # v1.15: пустая папка не создаёт файл
        assert r['copied'] == 0 and not r['error'] and not os.path.exists(p)
        st2 = {}
        r2 = run_folder(FakeConn(uids=9), 'INBOX', os.path.join(tmp, 'd.mbox'),
                        st2, {}, dry=True)
        assert r2['copied'] == 0 and '9' in r2['msg']
        assert not os.path.exists(os.path.join(tmp, 'd.mbox'))
        p3 = os.path.join(tmp, 'f.mbox')
        st3 = {}
        run_folder(FakeConn(uids=4), 'INBOX', p3, st3, {'VAULT_FULL_RESCAN_H': '0'})
        r3 = run_folder(FakeConn(uids=2, uidvalidity='1'), 'INBOX', p3, st3,
                        {'VAULT_FULL_RESCAN_H': '0'}, full=True)
        assert r3['copied'] == 2
        mb = mailbox.mbox(p3); assert len(mb) == 2; mb.close()
    finally:
        shutil.rmtree(tmp)
    print('OK test_empty_and_full_and_dry')

def test_csv():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'users.csv')
        with open(p, 'w', encoding='utf-8-sig', newline='') as fh:
            fh.write('nickname;include\r\ndemo.user;true\r\nblocked;false\r\nfull@x.ru;true\r\n')
        assert mailboxes_from_csv(p, 'example.com') == ['demo.user@example.com', 'full@x.ru']
        with open(p, 'w', encoding='utf-8-sig', newline='') as fh:
            fh.write('email\nivanov@domen.ru\n')
        assert mailboxes_from_csv(p, 'example.com') == ['ivanov@domen.ru']
    finally:
        shutil.rmtree(tmp)
    print('OK test_csv')

def test_token_manager():
    tm = TokenManager('', '', 'STATIC')
    assert tm.get('a@b.ru') == 'STATIC'
    tm2 = TokenManager('', '', '')
    try:
        tm2.get('a@b.ru'); assert False
    except RuntimeError:
        pass
    print('OK test_token_manager')



class DatedConn(FakeConn):
    """Письма с разными INTERNALDATE: uids в dates — свежие, остальные — старые.
    Эмуляция SEARCH SINCE: сервер возвращает UIDs с INTERNALDATE >= cutoff."""
    def __init__(self, fresh_uids, total=5, now='10-Nov-2026 12:00:00 +0300'):
        super().__init__(total)
        self.fresh = set(fresh_uids)
        self.now = now
        self.since_calls = []
    def uid(self, cmd, *args):
        if cmd == 'SEARCH' and len(args) > 1 and args[1] == 'SINCE':
            from datetime import datetime
            import calendar as _cal
            self.since_calls.append(args[2])
            m = re.match(r'(\d{2})-([A-Za-z]{3})-(\d{4})', args[2])
            if not m:
                raise ValueError('bad SINCE: %s' % args[2])
            d, mon_s, y = m.groups()
            from y360_mail_vault import MONTHS
            mon = MONTHS[mon_s.lower()]
            # INTERNALDATE свежих = self.now; старых = '01-Jan-2023'
            import re as _re
            nm = _re.match(r'(\d{1,2})-([A-Za-z]{3})-(\d{4})', self.now)
            nd, nmon, ny = nm.groups()
            from y360_mail_vault import MONTHS
            ts_now = _cal.timegm((int(ny), MONTHS[nmon.lower()], int(nd), 0, 0, 0))
            ts_cut = _cal.timegm((int(y), mon, int(d), 0, 0, 0))
            sel = [u for u in self.uids
                   if u in self.fresh and ts_now >= ts_cut]
            return 'OK', [b' '.join(str(u).encode() for u in sorted(sel))]
        if cmd == 'FETCH':
            out = []
            for u in self._expand(args[0]):
                idate = self.now if u in self.fresh else '01-Jan-2023 10:00:00 +0300'
                raw = (b'From: x@y\r\nSubject: msg %d\r\n\r\nbody %d\r\n' % (u, u))
                meta = (b'1 (UID %d FLAGS (\\Seen) INTERNALDATE "%s")'
                        % (u, idate.encode()))
                out.append((meta, raw))
            return 'OK', out
        return super().uid(cmd, *args)

def test_window_days_90():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        # окно 90 дней: копируются только свежие (uid 4,5)
        r1 = run_folder(DatedConn(fresh_uids=(4, 5), total=5), 'INBOX', p, st,
                        {'MAIL_SYNC_DAYS': '90', 'VAULT_FULL_RESCAN_H': '24'})
        assert r1['copied'] == 2, r1
        assert st['last_uid'] == 5, st          # водяной знак — максимальный UID
        assert st['window_days'] == 90, st
        assert st['server_total'] == 5 and st['window_total'] == 2, st
        mb = mailbox.mbox(p); n1 = len(mb); mb.close(); assert n1 == 2
        # следующий прогон: инкремент без окна — новое копируется всё равно
        conn2 = DatedConn(fresh_uids=(4, 5, 6), total=6)
        r2 = run_folder(conn2, 'INBOX', p, st,
                        {'MAIL_SYNC_DAYS': '90', 'VAULT_FULL_RESCAN_H': '24'})
        assert r2['copied'] == 1, r2            # только новое письмо
        # полный рескан по расписанию — снова SINCE (старые не доезжают)
        r3 = run_folder(DatedConn(fresh_uids=(4, 5, 6), total=6), 'INBOX', p, st,
                        {'MAIL_SYNC_DAYS': '90', 'VAULT_FULL_RESCAN_H': '0'})
        assert r3['copied'] == 0, r3
        mb = mailbox.mbox(p); n3 = len(mb); mb.close(); assert n3 == 3
    finally:
        shutil.rmtree(tmp)
    print('OK test_window_days_90')

def test_window_zero_full_history():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        r = run_folder(DatedConn(fresh_uids=(4, 5), total=5), 'INBOX', p, st,
                       {'MAIL_SYNC_DAYS': '0', 'VAULT_FULL_RESCAN_H': '0'})
        assert r['copied'] == 5, r
        mb = mailbox.mbox(p); n = len(mb); mb.close(); assert n == 5
    finally:
        shutil.rmtree(tmp)
    print('OK test_window_zero_full_history')

def test_since_str():
    from y360_mail_vault import since_str
    s = since_str(90)
    m = re.match(r'(\d{2})-([A-Za-z]{3})-(\d{4})$', s)
    assert m, s
    print('OK test_since_str ->', s)

def test_save_mailboxes_csv():
    tmp = tempfile.mkdtemp()
    try:
        from y360_mail_vault import save_mailboxes_csv
        p = os.path.join(tmp, 'y360_users.csv')
        n = save_mailboxes_csv(p, ['demo.user@example.com', 'blocked@example.com',
                                   'full@other.ru', 'demo.user@example.com'],
                               'example.com')
        assert n == 3
        with open(p, encoding='utf-8-sig') as fh:
            lines = fh.read().strip().splitlines()
        assert lines[0] == 'nickname;include', lines
        assert lines[1] == 'blocked;true', lines
        assert lines[3] == 'full@other.ru;true', lines
        # и файл сразу читается mailboxes_from_csv
        assert mailboxes_from_csv(p, 'example.com') == [
            'blocked@example.com', 'demo.user@example.com', 'full@other.ru']
    finally:
        shutil.rmtree(tmp)
    print('OK test_save_mailboxes_csv')

class StrictConn(FakeConn):
    """Как настоящий imaplib: не-ASCII в командах — падение UnicodeEncodeError."""
    def select(self, name, readonly=True):
        if isinstance(name, str):
            name.encode('ascii')
        return super().select(name, readonly=readonly)
    def uid(self, cmd, *args):
        for a in args:
            if isinstance(a, str):
                a.encode('ascii')
        return super().uid(cmd, *args)

def test_folder_mutf7():
    # папка с кириллицей: на сервер уходит mUTF-7, путь/логи — декодированные
    tmp = tempfile.mkdtemp()
    try:
        mutf7 = imap_utf7_encode('Черновики')
        assert mutf7.encode('ascii')  # mUTF-7 — чистый ASCII
        p = os.path.join(tmp, 'folder.mbox')
        st = {}
        r = run_folder(StrictConn(uids=2), mutf7, p, st,
                       {'VAULT_FULL_RESCAN_H': '24'})
        assert r['copied'] == 2 and r['error'] is None, r
        mb = mailbox.mbox(p); n = len(mb); mb.close(); assert n == 2
        mb = mailbox.mbox(p)
        from email.header import decode_header
        raw = mb[0]['X-Y360-Folder']
        parts = decode_header(raw)
        label = ''.join(
            p.decode(enc or 'ascii') if isinstance(p, bytes) else p
            for p, enc in parts)
        assert label == 'Черновики', raw
        mb.close()
    finally:
        shutil.rmtree(tmp)
    print('OK test_folder_mutf7')

def test_progress_log():
    # 40 писем, порог прогресса 10 — строк прогресса должно быть >= 2
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        lines = []
        def log(s):
            lines.append(s)
        r = run_folder(FakeConn(uids=40), 'INBOX', p, st,
                       {'VAULT_FULL_RESCAN_H': '24',
                        'VAULT_PROGRESS_EVERY': '10',
                        'VAULT_PROGRESS_SEC': '0'}, log=log)
        assert r['copied'] == 40
        prog = [x for x in lines if 'msg/s' in x]
        assert len(prog) >= 2, prog
        assert '16/40' in prog[0] and '32/40' in prog[1], prog
        assert 'u@example.com | INBOX' in prog[0], prog
    finally:
        shutil.rmtree(tmp)
    print('OK test_progress_log')

def test_prog_callback():
    # prog-колбэк получает (login, folder, done, total, bytes, rate) и финал
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        calls = []
        finals = []
        def prog(login, folder, done, total, nbytes, rate, final=False, status=''):
            if final:
                finals.append((login, folder, status, done, total))
            else:
                calls.append((login, folder, done, total))
        r = run_folder(FakeConn(uids=40), 'INBOX', p, st,
                       {'VAULT_FULL_RESCAN_H': '24',
                        'VAULT_PROGRESS_EVERY': '10',
                        'VAULT_PROGRESS_SEC': '0',
                        'VAULT_THREADS': '1'},
                       prog=prog)
        assert r['copied'] == 40
        assert len(calls) >= 2, calls
        assert calls[0][2] > 0 and calls[0][3] == 40, calls
        assert finals == [('u@example.com', 'INBOX', 'done', 40, 40)], finals
    finally:
        shutil.rmtree(tmp)
    print('OK test_prog_callback')

def test_prog_line_writing():
    # перезаписываемая строка и финал: проверяем через перехват stdout
    import io, y360_mail_vault as mv
    buf = io.StringIO()
    mv._prog['out'] = buf
    mv.prog_writer(True)
    try:
        mv.prog_line('a@b.ru', 'INBOX', 10, 40, 1048576, 2.0)
        s1 = buf.getvalue()
        assert '\r' in s1 and 'a@b.ru' in s1 and '10/40 (25%)' in s1, repr(s1)
        mv.prog_line('a@b.ru', 'INBOX', 40, 40, 4194304, 4.0,
                     final=True, status='done')
        s2 = buf.getvalue()
        assert '\n' in s2.split('\r')[-1] or s2.endswith('\n'), repr(s2[-40:])
        assert 'done' in s2 and '40/40' in s2, repr(s2[-80:])
    finally:
        mv.prog_writer(False)
        mv._prog['out'] = mv.sys.stdout
    print('OK test_prog_line_writing')

def test_stop_and_save_cb():
    import threading
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        stop = threading.Event()
        stop.set()  # останов ещё до первой папки
        r = run_folder(FakeConn(uids=40), 'INBOX', p, st,
                       {'VAULT_FULL_RESCAN_H': '24'}, stop=stop)
        assert r['error'] and 'interrupted' in r['error'], r
        assert r['copied'] == 0 and r['total'] == 40, r
        assert not os.path.exists(p) or len(mailbox.mbox(p)) == 0
        print('OK test_stop pre-set')
        # теперь нормальный прогон: save_cb после каждого батча (40/16 -> 3)
        stop.clear()
        saves = []
        r = run_folder(FakeConn(uids=40), 'INBOX', p, st,
                       {'VAULT_FULL_RESCAN_H': '24'}, stop=stop,
                       save_cb=lambda: saves.append(1))
        assert r['copied'] == 40 and len(saves) >= 3, (r, saves)  # >=3: после каждого батча (+1 от clean_ts в v1.27)
    finally:
        shutil.rmtree(tmp)
    print('OK test_stop_and_save_cb')

def test_backup_user_log():
    # строка папки и заголовок ящика содержат логин (потоки перемешивают)
    import y360_mail_vault as mv
    tmp = tempfile.mkdtemp()
    try:
        conn = FakeConn(uids=2)
        conn.list = lambda *a, **k: (
            'OK', [b'(\\HasNoChildren) "/" INBOX'])
        mv.connect_yandex = lambda tm, login, cfg: conn
        lines = []
        def log(s):
            lines.append(s)
        out_root = os.path.join(tmp, 'out')
        state_root = os.path.join(tmp, 'st')
        status, rows = mv.backup_user(
            'box@example.com', {'VAULT_FULL_RESCAN_H': '24'},
            None, out_root, state_root, log)
        assert status == 'ok', (status, rows)
        joined = '\n'.join(lines)
        # v1.14: папки не печатаются вовсе — только заголовок ящика
        assert 'box@example.com: 1 folders' in joined, joined
        assert not any('+2' in x or '+0' in x for x in lines), lines
        # строки в отчёте есть (copied=2)
        assert rows[0][0] == 'INBOX' and rows[0][1] == 2, rows
    finally:
        shutil.rmtree(tmp)
    print('OK test_backup_user_log')

def test_interrupt_quits_quickly():
    # stop уже выставлен: воркеры выходят сразу, очередь не докачивается
    import threading
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        stop = threading.Event()
        stop.set()
        r = run_folder(FakeConn(uids=100), 'INBOX', p, st,
                       {'VAULT_FULL_RESCAN_H': '24'}, stop=stop)
        assert 'interrupted' in r['error'] and r['copied'] == 0, r
        # save_cb не нужен: state не менялся (0 писем скопировано)
    finally:
        shutil.rmtree(tmp)
    print('OK test_interrupt_quits_quickly')

def test_empty_folder_no_file():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'Empty.mbox')
        st = {}
        r = run_folder(FakeConn(uids=0), 'Empty', p, st,
                       {'VAULT_FULL_RESCAN_H': '24'})
        assert r['copied'] == 0 and r['exists'] == 0 and not r['error'], r
        assert not os.path.exists(p), 'пустая папка не должна создавать файл'
    finally:
        shutil.rmtree(tmp)
    print('OK test_empty_folder_no_file')


def test_done_line():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        lines = []
        def log(s):
            lines.append(s)
        r = run_folder(FakeConn(uids=2), 'INBOX', p, st,
                       {'VAULT_FULL_RESCAN_H': '24'}, log=log)
        done = [x for x in lines if '(done)' in x]
        assert len(done) == 1, lines
        assert 'u@example.com | INBOX | 2/2 messages (done)' in done[0], done
    finally:
        shutil.rmtree(tmp)
    print('OK test_done_line')


def test_folder_retry_on_conn_error():
    # SELECT папки падает с socket error — backup_user переподключается и
    # перепробует папку (v1.18)
    import y360_mail_vault as mv
    tmp = tempfile.mkdtemp()
    try:
        LIST_OK = ('OK', [b'(\\\\HasNoChildren) "/" INBOX'])

        class FlakyConn(FakeConn):
            def __init__(self, uids=2):
                FakeConn.__init__(self, uids=uids)
                self.fails = 1
            def list(self, *a, **k):
                if self.fails > 0:
                    self.fails -= 1
                    raise OSError('socket error: [WinError 10054] '
                                  'connection forcibly closed')
                return LIST_OK

        flaky = FlakyConn()
        good = FakeConn(uids=2)
        good.list = lambda *a, **k: LIST_OK
        conns = [flaky, good]
        mv.connect_yandex = lambda tm, login, cfg: conns.pop(0)
        lines = []
        def log(s):
            lines.append(s)
        status, rows = mv.backup_user(
            'box@example.com', {'VAULT_FULL_RESCAN_H': '24', 'RECONNECT_DELAY': '0'},
            None, os.path.join(tmp, 'out'), os.path.join(tmp, 'st'), log)
        assert status == 'ok', (status, rows)
        assert rows[0][0] == 'INBOX' and rows[0][1] == 2, rows
        assert any('retry: LIST failed' in x for x in lines), lines
    finally:
        shutil.rmtree(tmp)
    print('OK test_folder_retry_on_conn_error')

def test_errstr():
    import y360_mail_vault as mv
    e = OSError(b'[UNAVAILABLE] UID FETCH Completed. sc=UpapT003TK0_2026')
    s = mv.errstr(e)
    assert "[b'" not in s and 'UNAVAILABLE' in s, s
    e2 = OSError('plain message')
    assert mv.errstr(e2) == 'plain message'
    e3 = OSError()
    assert mv.errstr(e3) == str(e3)
    print('OK test_errstr')

def test_folder_safe_reserved():
    # зарезервированные имена Windows не используются как есть
    import y360_mail_vault as mv
    p = mv.folder_safe_path('INBOX/CON')
    assert os.path.join('INBOX', 'CON_') == p, p
    assert mv.folder_safe_path('INBOX/con.2025') == os.path.join('INBOX', 'con_.2025')
    assert mv.folder_safe_path('INBOX/computer') == os.path.join('INBOX', 'computer')
    assert mv.folder_safe_path('INBOX/A|B*C?D"E<F>G') == os.path.join('INBOX', 'A_B_C_D_E_F_G')
    assert mv.folder_safe_path('INBOX/Год:2026') == os.path.join('INBOX', 'Год_2026')
    assert mv.folder_safe_path('INBOX/CON.папка') == os.path.join('INBOX', 'CON_.папка')
    assert mv.folder_safe_path('INBOX/NUL') == os.path.join('INBOX', 'NUL_')
    print('OK test_folder_safe_reserved')

def test_fill_vs_increment_display():
    # заливка: прогресс от полного окна; инкремент: только новые
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        lines = []
        def log(s):
            lines.append(s)
        cfg = {'VAULT_FULL_RESCAN_H': '24', 'MAIL_SYNC_DAYS': '90'}
        r = run_folder(FakeConn(uids=40), 'INBOX', p, st, cfg, log=log)
        done = [x for x in lines if '(done)' in x]
        assert 'u@example.com | INBOX | 40/40 messages (done)' in done[0], done
        lines.clear()
        r = run_folder(FakeConn(uids=42), 'INBOX', p, st, cfg, log=log)
        assert r['copied'] == 2, r
        done = [x for x in lines if '(done)' in x]
        assert 'u@example.com | INBOX | 2/2 messages (done)' in done[0], done
    finally:
        shutil.rmtree(tmp)
    print('OK test_fill_vs_increment_display')

def test_deep_folder_path():
    # глубина 2+ уровней: makedirs до листа (v1.26; раньше — ENOENT)
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX', '2026', '09', 'Октябрь.mbox')
        st = {}
        r = run_folder(FakeConn(uids=5), 'INBOX/2026/09/Октябрь', p, st,
                       {'VAULT_FULL_RESCAN_H': '24'}, log=lambda s: None)
        assert r['copied'] == 5, r
        assert os.path.getsize(p) > 0
    finally:
        shutil.rmtree(tmp)
    print('OK test_deep_folder_path')

def test_skip_clean_folder():
    # v1.27: чистая папка пропускается, пока clean_ts свежий
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        lines = []
        def log(s):
            lines.append(s)
        cfg = {'VAULT_FULL_RESCAN_H': '24', 'MAIL_SYNC_DAYS': '90',
               'VAULT_SKIP_H': '4'}
        r = run_folder(FakeConn(uids=40), 'INBOX', p, st, cfg, log=log)
        assert r['copied'] == 40 and not r.get('skipped'), r
        # заливка не «чистая» — clean_ts не ставится
        assert not st.get('clean_ts'), st
        # окно докопано (пустой инкремент), прогон чистый -> clean_ts
        r = run_folder(FakeConn(uids=40), 'INBOX', p, st, cfg, log=log)
        assert r['copied'] == 0 and not r.get('skipped'), r
        assert st.get('clean_ts'), st
        r = run_folder(FakeConn(uids=40), 'INBOX', p, st, cfg, log=log)
        assert r.get('skipped') and r['copied'] == 0, r
        assert any('skip (clean' in x for x in lines), lines
        # чистый дольше VAULT_SKIP_H -> снова обычный (пустой) прогон
        st['clean_ts'] -= 5 * 3600
        lines.clear()
        r = run_folder(FakeConn(uids=40), 'INBOX', p, st, cfg, log=log)
        assert not r.get('skipped'), r
        assert not any('skip (' in x for x in lines), lines
        # без VAULT_SKIP_H пропусков нет
        st['clean_ts'] = time.time()
        lines.clear()
        r = run_folder(FakeConn(uids=40), 'INBOX', p, st,
                       {'VAULT_FULL_RESCAN_H': '24', 'MAIL_SYNC_DAYS': '90'},
                       log=log)
        assert not r.get('skipped'), r
    finally:
        shutil.rmtree(tmp)
    print('OK test_skip_clean_folder')

def test_xoauth2_eof():
    # v1.28: гладкий EOF (пустые строки) больше не зависает — abort после 3
    class FakeAuth:
        def readline(self):
            return b'\n'
        def send(self, b):
            pass
        def _new_tag(self):
            return b'A1'
    try:
        _xoauth2_continuation(FakeAuth(), 'x')
        assert False, 'expected abort'
    except imaplib.IMAP4.abort as e:
        assert 'EOF' in str(e), e
    print('OK test_xoauth2_eof')

def test_lock():
    tmp = tempfile.mkdtemp()
    try:
        p = acquire_lock(tmp)
        assert p and os.path.exists(p), p
        assert open(p).read() == str(os.getpid())
        # наш же PID — не блокирует
        assert acquire_lock(tmp) is not None
        # чужой живой PID — блок
        import subprocess
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        try:
            with open(p, 'w') as fh:
                fh.write(str(child.pid))
            assert acquire_lock(tmp) is None
        finally:
            child.terminate()
            child.wait()
        # мёртвый PID — снимается и захватывается
        with open(p, 'w') as fh:
            fh.write('99999999')
        p3 = acquire_lock(tmp)
        assert p3 and open(p3).read() == str(os.getpid()), p3
        release_lock(p3)
        assert not os.path.exists(p3)
        # release не трогает чужой lock
        p4 = acquire_lock(tmp)
        with open(p4, 'w') as fh:
            fh.write('99999999')
        release_lock(p4)
        assert os.path.exists(p4)
    finally:
        shutil.rmtree(tmp)
    print('OK test_lock')

def test_failed_permanent():
    # v1.28: письмо с исчерпанными попытками уходит из очереди навсегда
    # v1.39: сначала создаём реальный mbox (checkpoint без mbox блокируется)
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        r0 = run_folder(FakeConn(uids=4), 'INBOX', p, st,
                        {'VAULT_FULL_RESCAN_H': '0'})
        assert r0['copied'] == 4, r0
        st['last_uid'] = 10
        st['count'] = 10
        st['window_total'] = 12
        st['failed_uids'] = [5, 6]
        st['failed_attempts'] = {'5': '5', '6': '4'}
        errs = []
        log_lines = []
        r = run_folder(FlakyConn(uids=10, fail_uids=(6,)), 'INBOX', p, st,
                       {'VAULT_FULL_RESCAN_H': '24', 'MAIL_SYNC_DAYS': '90',
                        'VAULT_FAIL_ATT': '5'}, log=lambda s: log_lines.append(s),
                       errlog=errs)
        # uid 5: attempts=5 -> permanent, вычтен из очереди сразу
        # uid 6: попытка 5 из 5 -> skip-permanent, из очереди снят
        assert not st.get('failed_uids'), st
        assert not st.get('failed_attempts'), st
        assert any('skipped-permanent' == e[4] and e[3] == '6' for e in errs), errs
        assert any('skip-permanent: uid=6' in x for x in log_lines), log_lines
    finally:
        shutil.rmtree(tmp)
    print('OK test_failed_permanent')

def test_dir_for_mailbox():
    # v1.30: BACKUP_DIR — один путь или список через ';'
    a = tempfile.mkdtemp()
    b = tempfile.mkdtemp()
    import shutil as sh
    import y360_mail_vault as mv
    keep = mv.shutil
    keep_df = mv.disk_free_bytes
    mv.disk_free_bytes = _disk_free_default
    try:
        # один путь — всё как раньше
        assert dir_for_mailbox('x@example.com', {'BACKUP_DIR': a}, a) == a
        # список, но пустой VAULT_MIN_FREE_GB -> всегда первый
        cfg = {'BACKUP_DIR': a + ';' + b, 'VAULT_MIN_FREE_GB': '0'}
        assert dir_for_mailbox('y@example.com', cfg, a) == a
        # ящик уже есть в B -> всегда B (append-only на месте)
        os.makedirs(os.path.join(b, 'x@example.com'))
        assert dir_for_mailbox('x@example.com', cfg, a) == b
        # A забит -> новый ящик уходит в B
        def fake_du(p):
            free = 0 if os.path.normpath(p) == os.path.normpath(a) else 10 ** 11
            return sh._ntuple_diskusage('/tmp', 10 ** 12, free)
        mv.shutil = type('S', (), {'disk_usage': staticmethod(fake_du)})
        try:
            assert dir_for_mailbox('z@example.com',
                                   {'BACKUP_DIR': a + ';' + b,
                                    'VAULT_MIN_FREE_GB': '1'}, a) == b
        finally:
            mv.shutil = keep
            mv.disk_free_bytes = keep_df
    finally:
        shutil.rmtree(a, ignore_errors=True)
        shutil.rmtree(b, ignore_errors=True)
    print('OK test_dir_for_mailbox')


class PartialConn(FakeConn):
    """v1.31: FETCH возвращает только часть запрошенных UID (частичный ответ
    сервера)."""

    def __init__(self, uids=6, reappear_uids=(), deleted_uids=()):
        super().__init__(uids)
        self.reappear = set(reappear_uids)
        self.deleted = set(deleted_uids)

    def uid(self, cmd, *args):
        if cmd == 'FETCH':
            uids = self._expand(args[0])
            if len(uids) > 1:
                out = []
                for u in uids:
                    if u in self.deleted:
                        continue  # сервер не вернул этот UID в батче
                    raw = (b'From: x@y\r\nSubject: msg %d\r\n\r\nbody %d\r\n'
                           % (u, u))
                    meta = (b'1 (UID %d FLAGS (\\Seen) '
                            b'INTERNALDATE "05-Jan-2023 10:00:00 +0300")' % u)
                    out.append((meta, raw))
                return 'OK', out
            u = uids[0]
            if u in self.deleted:
                return 'OK', []  # OK без данных — письма нет
            return super().uid(cmd, *args)
        return super().uid(cmd, *args)


class ListConn(FakeConn):
    """v1.31: две папки, select() падает на выбранных именах."""

    def __init__(self, uids=3, fail_folders=()):
        super().__init__(uids)
        self.fail_folders = set(fail_folders)

    def list(self):
        return 'OK', [b'(\\HasNoChildren) "/" INBOX',
                      b'(\\HasNoChildren) "/" Archive']

    def select(self, name, readonly=True):
        if isinstance(name, bytes):
            name = name.decode('ascii', 'replace')
        if str(name).strip('"') in self.fail_folders:
            raise OSError('disk full')
        return super().select(name, readonly)


def test_regression_no_uid_backoff():
    # регрессия 1: UID=2 не скачивается; следующий запуск докачивает;
    # третий запуск не создаёт дубли; last_uid не уменьшается
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        r1 = run_folder(FlakyConn(uids=6, fail_uids=(2,)), 'INBOX', p, st,
                        {'FETCH_CHUNK': '6', 'VAULT_FULL_RESCAN_H': '24'})
        assert r1['copied'] == 5, r1
        assert st['last_uid'] == 6, st
        assert st['failed_uids'] == [2], st
        # прогон 2: повторная неудача UID=2 — checkpoint не опускается до 2
        r2 = run_folder(FlakyConn(uids=6, fail_uids=(2,)), 'INBOX', p, st,
                        {'FETCH_CHUNK': '6', 'VAULT_FULL_RESCAN_H': '24'})
        assert st['last_uid'] == 6, st
        assert st['failed_uids'] == [2], st
        # прогон 3: письмо 2 докачивается, дублей нет
        r3 = run_folder(FakeConn(uids=6), 'INBOX', p, st,
                        {'VAULT_FULL_RESCAN_H': '24'})
        assert r3['copied'] == 1 and r3['retried'] == 1, r3
        assert st.get('failed_uids') is None, st
        mb = mailbox.mbox(p)
        n = len(mb)
        mb.close()
        assert n == 6, n
        # прогон 4: чистый — ничего не копируется, дубли не появляются
        r4 = run_folder(FakeConn(uids=6), 'INBOX', p, st,
                        {'VAULT_FULL_RESCAN_H': '24'})
        assert r4['copied'] == 0, r4
        mb = mailbox.mbox(p)
        n = len(mb)
        mb.close()
        assert n == 6, n
    finally:
        shutil.rmtree(tmp)
    print('OK test_regression_no_uid_backoff')


def test_regression_attempt_increment_only_on_failure():
    # регрессия 2: одна неудача в первом батче не инкрементит счётчик при
    # обработке следующих батчей
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        r1 = run_folder(FlakyConn(uids=6, fail_uids=(2,)), 'INBOX', p, st,
                        {'FETCH_CHUNK': '3', 'VAULT_FULL_RESCAN_H': '24'})
        assert r1['copied'] == 5, r1
        # в старом коде инкремент шёл на каждый батч: было бы {'2': 2}
        assert st.get('failed_attempts') == {'2': 1}, st.get('failed_attempts')
        assert st['failed_uids'] == [2], st
        # следующая фактическая неудача увеличивает счётчик ровно на 1
        r2 = run_folder(FlakyConn(uids=6, fail_uids=(2,)), 'INBOX', p, st,
                        {'FETCH_CHUNK': '3', 'VAULT_FULL_RESCAN_H': '24'})
        assert r2['copied'] == 0, r2
        assert st.get('failed_attempts') == {'2': 2}, st.get('failed_attempts')
    finally:
        shutil.rmtree(tmp)
    print('OK test_regression_attempt_increment_only_on_failure')


def test_regression_successful_retry_clears_queue():
    # регрессия 3: успешно повторно скачанное письмо удаляется из очереди
    # и очищает счётчик попыток
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        r1 = run_folder(FlakyConn(uids=6, fail_uids=(2,)), 'INBOX', p, st,
                        {'FETCH_CHUNK': '6', 'VAULT_FULL_RESCAN_H': '24'})
        assert st.get('failed_attempts') == {'2': 1}, st
        r2 = run_folder(FakeConn(uids=6), 'INBOX', p, st,
                        {'VAULT_FULL_RESCAN_H': '24'})
        assert r2['retried'] == 1 and r2['copied'] == 1, r2
        assert st.get('failed_uids') is None, st
        assert st.get('failed_attempts') is None, st
    finally:
        shutil.rmtree(tmp)
    print('OK test_regression_successful_retry_clears_queue')


def test_regression_first_folder_error_no_unbound():
    # регрессия 4: исключение в первой папке не даёт UnboundLocalError и
    # не подставляет чужой результат
    import y360_mail_vault as mv
    tmp = tempfile.mkdtemp()
    try:
        conn = ListConn(uids=3, fail_folders=('INBOX',))
        saved = mv.connect_yandex
        mv.connect_yandex = lambda tm, login, cfg: conn
        try:
            r, rows = mv.backup_user('u@example.com',
                                     {'BATCH_RETRIES': '3',
                                      'RECONNECT_DELAY': '0'},
                                     None, tmp, tmp, lambda m: None)
        finally:
            mv.connect_yandex = saved
            try:
                conn.logout()
            except Exception:
                pass
        assert r == 'partial', (r, rows)
        assert len(rows) == 2, rows
        assert rows[0][5] and 'disk full' in rows[0][5], rows[0]
        assert rows[0][1] == 0, rows[0]
    finally:
        shutil.rmtree(tmp)
    print('OK test_regression_first_folder_error_no_unbound')


def test_regression_folder_error_does_not_stop_rest():
    # регрессия 5: ошибка первой папки не останавливает обработку остальных
    import y360_mail_vault as mv
    tmp = tempfile.mkdtemp()
    try:
        conn = ListConn(uids=3, fail_folders=('INBOX',))
        saved = mv.connect_yandex
        mv.connect_yandex = lambda tm, login, cfg: conn
        try:
            r, rows = mv.backup_user('u@example.com',
                                     {'BATCH_RETRIES': '3',
                                      'RECONNECT_DELAY': '0'},
                                     None, tmp, tmp, lambda m: None)
        finally:
            mv.connect_yandex = saved
            try:
                conn.logout()
            except Exception:
                pass
        assert r == 'partial', (r, rows)
        assert rows[1][1] == 3 and rows[1][5] == '', rows[1]
        mb = mailbox.mbox(os.path.join(tmp, 'u@example.com', 'Archive.mbox'))
        n = len(mb)
        mb.close()
        assert n == 3, n
    finally:
        shutil.rmtree(tmp)
    print('OK test_regression_folder_error_does_not_stop_rest')


def test_regression_partial_fetch_handled():
    # регрессия 6: FETCH вернул только часть запрошенных UID — недостающие
    # проверяются доп. запросом; удалённое письмо фиксируется с причиной
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        errs = []
        r = run_folder(PartialConn(uids=6, reappear_uids=(3,), deleted_uids=(5,)),
                       'INBOX', p, st,
                       {'FETCH_CHUNK': '6', 'VAULT_FULL_RESCAN_H': '24'},
                       errlog=errs)
        assert r['copied'] == 5, r  # 1,2,3,4,6
        assert st['last_uid'] == 6, st
        assert st.get('failed_uids') is None, st
        deleted = [e for e in errs if 'deleted' in e[4]]
        assert len(deleted) == 1 and str(deleted[0][3]) == '5', deleted
        mb = mailbox.mbox(p)
        n = len(mb)
        mb.close()
        assert n == 5, n
    finally:
        shutil.rmtree(tmp)
    print('OK test_regression_partial_fetch_handled')


def test_regression_skipped_uids_state_and_requeue():
    # регрессия 7: окончательно пропущенный UID остаётся в state
    # (skipped_uids), записи не дублируются, clean_ts не ставится
    # v1.39: сначала создаём реальный mbox (checkpoint без mbox блокируется)
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        r0 = run_folder(FakeConn(uids=4), 'INBOX', p, st,
                        {'VAULT_FULL_RESCAN_H': '0'})
        assert r0['copied'] == 4, r0
        st.pop('clean_ts', None)
        st['last_uid'] = 10
        st['count'] = 10
        st['window_total'] = 10
        st['failed_uids'] = [6]
        st['failed_attempts'] = {'6': '4'}
        errs = []
        run_folder(FlakyConn(uids=10, fail_uids=(6,)), 'INBOX', p, st,
                   {'VAULT_FULL_RESCAN_H': '24', 'MAIL_SYNC_DAYS': '90',
                    'VAULT_FAIL_ATT': '5'}, errlog=errs)
        sk = st.get('skipped_uids')
        assert sk and set(sk) == {'6'}, st
        assert sk['6']['attempts'] == 5 and sk['6']['uidvalidity'] == '777', sk
        assert 'ts' in sk['6'], sk
        perm = [e for e in errs if e[4] == 'skipped-permanent']
        assert len(perm) == 1 and perm[0][3] == '6', perm
        # clean_ts не ставится — папка с пропущенными не «чистая»
        assert not st.get('clean_ts'), st
        # повторный прогон не создаёт дублей записи и не тикает счётчик
        run_folder(FakeConn(uids=10), 'INBOX', p, st,
                   {'VAULT_FULL_RESCAN_H': '0', 'MAIL_SYNC_DAYS': '90',
                    'VAULT_FAIL_ATT': '5'}, errlog=errs)
        assert st['skipped_uids']['6']['attempts'] == 5, st
        perm = [e for e in errs if e[4] == 'skipped-permanent']
        assert len(perm) == 1, perm
        assert st.get('failed_uids') is None, st
    finally:
        shutil.rmtree(tmp)
    print('OK test_regression_skipped_uids_state_and_requeue')


# ==================== v1.32: регтесты этапа 2 — целостность ====================
import y360_mail_vault as mv  # noqa: E402 (моки по модулю)

class ListErrors:
    def __init__(self):
        self.items = []
    def append(self, row):
        self.items.append(row)
    def __iter__(self):
        return iter(self.items)
    def __len__(self):
        return len(self.items)

def _disk_cb(sr, folder, holder):
    # state на диск, как это делает backup_user
    def cb():
        mv.save_state(sr, 'u@example.com', {folder: holder['f']})
    return cb


def _load_fs(sr, folder):
    st = mv.load_state(sr, 'u@example.com')
    if st is None:
        return None
    return st.get(folder, {})


def _hdr(msg, name):
    # X-Y360-* заголовки хранятся как MIME-слова; вернуть строку
    v = msg.get(name)
    if v is None:
        return None
    parts = email.header.decode_header(str(v))
    out = ''
    for text, enc in parts:
        out += text.decode(enc or 'ascii', 'replace') if isinstance(text, bytes) else text
    return out


def mbox_uid_list(path):
    mb = mailbox.mbox(path)
    out = []
    try:
        for msg in mb:
            v = msg.get('X-Y360-UID')
            out.append(int(str(v).strip()) if v is not None else None)
    finally:
        try:
            mb.close()
        except Exception:
            pass
    return out


CFG_S2 = {'VAULT_FULL_RESCAN_H': '24', 'VAULT_SKIP_H': '0',
          'BATCH_RETRIES': '3', 'RECONNECT_DELAY': '0', 'VAULT_FAIL_ATT': '5'}


# --- 1. crash до записи батча ------------------------------------------------
def test_regression_stage2_recover_before_batch():
    tmp = tempfile.mkdtemp(); sr = tempfile.mkdtemp(prefix='st_')
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}; holder = {'f': st}; cb = _disk_cb(sr, 'INBOX', holder)
        orig = mv.mbox_message
        def broken(*a, **kw):
            raise OSError('simulated crash before write')
        mv.mbox_message = broken
        try:
            r1 = run_folder(FakeConn(uids=4), 'INBOX', p, st, CFG_S2, save_cb=cb)
        finally:
            mv.mbox_message = orig
        assert r1['copied'] == 0 and r1['error'] and 'mbox write failed' in r1['error'], r1
        assert os.path.isfile(mv.journal_path(p)), 'journal expected'
        assert mbox_uid_list(p) == [], mbox_uid_list(p)
        r2 = run_folder(FakeConn(uids=4), 'INBOX', p, st, CFG_S2, save_cb=cb)
        assert r2['copied'] == 4 and r2['error'] is None, r2
        assert mbox_uid_list(p) == [1, 2, 3, 4], mbox_uid_list(p)
        assert not os.path.exists(mv.journal_path(p)), 'journal must be closed'
        assert st.get('size') == os.path.getsize(p), st
        assert st['seq'] == 1, st
    finally:
        shutil.rmtree(tmp); shutil.rmtree(sr)
    print('OK test_regression_stage2_recover_before_batch')


# --- 2. crash во время записи батча ------------------------------------------
def test_regression_stage2_recover_mid_batch():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        orig = mv.mbox_message
        calls = {'n': 0}
        def partly(*a, **kw):
            calls['n'] += 1
            if calls['n'] == 1:
                return orig(*a, **kw)
            raise OSError('simulated crash mid-batch')
        mv.mbox_message = partly
        try:
            r1 = run_folder(FakeConn(uids=4), 'INBOX', p, st, CFG_S2)
        finally:
            mv.mbox_message = orig
        # v1.39: copied подтверждается вместе с fsync — до отката он нулевой
        assert r1['copied'] == 0, r1
        assert 'batch not confirmed' in r1['error'], r1
        assert os.path.isfile(mv.journal_path(p))
        assert mbox_uid_list(p) == [1], 'partial tail expected: %s' % mbox_uid_list(p)
        r2 = run_folder(FakeConn(uids=4), 'INBOX', p, st, CFG_S2)
        assert r2['copied'] == 4 and r2['error'] is None, r2
        assert mbox_uid_list(p) == [1, 2, 3, 4], mbox_uid_list(p)
        assert not os.path.exists(mv.journal_path(p))
    finally:
        shutil.rmtree(tmp)
    print('OK test_regression_stage2_recover_mid_batch')


# --- 3. crash после записи mbox, до checkpoint --------------------------------
def test_regression_stage2_recover_after_write_before_checkpoint():
    tmp = tempfile.mkdtemp(); sr = tempfile.mkdtemp(prefix='st_')
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}; holder = {'f': st}
        def boom():
            raise OSError('simulated crash before checkpoint')
        try:
            r1 = run_folder(FakeConn(uids=4), 'INBOX', p, st, CFG_S2, save_cb=boom)
            raise AssertionError('crash must propagate: %r' % r1)
        except OSError as e:
            assert 'simulated crash' in str(e), e
        assert mbox_uid_list(p) == [1, 2, 3, 4], 'data on disk: %s' % mbox_uid_list(p)
        assert os.path.isfile(mv.journal_path(p))
        assert not os.path.isfile(mv.state_path_for(sr, 'u@example.com')), 'state must not be saved'
        # перезапуск: state грузится с диска (пуст), recovery усекает хвост
        st2 = _load_fs(sr, 'INBOX') or {}
        holder2 = {'f': st2}
        r2 = run_folder(FakeConn(uids=4), 'INBOX', p, st2, CFG_S2,
                        save_cb=_disk_cb(sr, 'INBOX', holder2))
        assert r2['copied'] == 4 and r2['error'] is None, r2
        assert mbox_uid_list(p) == [1, 2, 3, 4], mbox_uid_list(p)
        assert not os.path.exists(mv.journal_path(p))
    finally:
        shutil.rmtree(tmp); shutil.rmtree(sr)
    print('OK test_regression_stage2_recover_after_write_before_checkpoint')


# --- 4. crash во время сохранения JSON-state ----------------------------------
def test_regression_stage2_recover_mid_state_save():
    tmp = tempfile.mkdtemp(); sr = tempfile.mkdtemp(prefix='st_')
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        holder = {'f': {}}
        r0 = run_folder(FakeConn(uids=4), 'INBOX', p, holder['f'], CFG_S2,
                        save_cb=_disk_cb(sr, 'INBOX', holder))
        assert r0['copied'] == 4 and r0['error'] is None, r0
        # сбой при следующем прогоне: state не заменяется (crash до replace)
        orig_ss = mv.save_state
        def save_boom(*a, **kw):
            raise OSError('simulated crash during state save')
        mv.save_state = save_boom
        try:
            try:
                r1 = run_folder(FakeConn(uids=6), 'INBOX', p, holder['f'], CFG_S2,
                                save_cb=_disk_cb(sr, 'INBOX', holder))
                raise AssertionError('crash must propagate: %r' % r1)
            except OSError as e:
                assert 'simulated crash' in str(e), e
        finally:
            mv.save_state = orig_ss
        assert len(mbox_uid_list(p)) == 6, 'writes are on disk'
        # state на диске прежний (последний корректный checkpoint)
        fs = _load_fs(sr, 'INBOX')
        assert fs.get('last_uid') == 4 and fs.get('seq') == 1, fs
        assert os.path.isfile(mv.journal_path(p))
        # перезапуск: хвост усекается, письма 5-6 докапываются заново
        st2 = _load_fs(sr, 'INBOX')
        holder2 = {'f': st2}
        r2 = run_folder(FakeConn(uids=6), 'INBOX', p, st2, CFG_S2,
                        save_cb=_disk_cb(sr, 'INBOX', holder2))
        assert r2['copied'] == 2 and r2['error'] is None, r2
        assert mbox_uid_list(p) == [1, 2, 3, 4, 5, 6], mbox_uid_list(p)
        assert not os.path.exists(mv.journal_path(p))
    finally:
        shutil.rmtree(tmp); shutil.rmtree(sr)
    print('OK test_regression_stage2_recover_mid_state_save')


# --- 5. crash после checkpoint, до удаления журнала ---------------------------
def test_regression_stage2_recover_after_checkpoint():
    tmp = tempfile.mkdtemp(); sr = tempfile.mkdtemp(prefix='st_')
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}; holder = {'f': st}; cb = _disk_cb(sr, 'INBOX', holder)
        orig_rj = mv.remove_journal
        def boom(op):
            raise OSError('simulated crash after checkpoint')
        mv.remove_journal = boom
        try:
            r1 = run_folder(FakeConn(uids=4), 'INBOX', p, st, CFG_S2, save_cb=cb)
        finally:
            mv.remove_journal = orig_rj
        assert r1['copied'] == 4 and r1['error'] is None, r1
        assert os.path.isfile(mv.journal_path(p)), 'journal stays until next run'
        fs = _load_fs(sr, 'INBOX')
        assert fs.get('size') == os.path.getsize(p) and fs.get('seq') == 1, fs
        st2 = _load_fs(sr, 'INBOX')
        holder2 = {'f': st2}
        r2 = run_folder(FakeConn(uids=6), 'INBOX', p, st2, CFG_S2,
                        save_cb=_disk_cb(sr, 'INBOX', holder2))
        assert r2['copied'] == 2 and r2['error'] is None, r2
        assert mbox_uid_list(p) == [1, 2, 3, 4, 5, 6], mbox_uid_list(p)
        assert not os.path.exists(mv.journal_path(p))
    finally:
        shutil.rmtree(tmp); shutil.rmtree(sr)
    print('OK test_regression_stage2_recover_after_checkpoint')


# --- 6. переполнение диска -----------------------------------------------------
def test_regression_stage2_enospc():
    tmp = tempfile.mkdtemp(); sr = tempfile.mkdtemp(prefix='st_')
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}; holder = {'f': st}; cb = _disk_cb(sr, 'INBOX', holder)
        errs = mv.ErrorsLog(os.path.join(tmp, 'err.csv'))
        orig_fs = mv.mbox_fsync
        def fsync_enospc(mb):
            orig_fs(mb)  # частичные данные на диске — как при ENOSPC
            raise OSError('No space left on device')
        mv.mbox_fsync = fsync_enospc
        try:
            r1 = run_folder(FakeConn(uids=4), 'INBOX', p, st, CFG_S2,
                            save_cb=cb, errlog=errs)
        finally:
            mv.mbox_fsync = orig_fs
        # v1.39: copied не растёт до подтверждения fsync (письмо не зафиксировано)
        assert r1['copied'] == 0, 'writes reached the file: %s' % r1
        assert 'batch not confirmed' in r1['error'], r1
        assert os.path.isfile(mv.journal_path(p))
        assert st.get('last_uid') in (None, 0), 'checkpoint not saved: %s' % st
        assert st.get('size') in (None, 0), 'checkpoint not saved: %s' % st
        # попытки не растут: сбой записи не считается сбоем письма
        assert not st.get('failed_attempts'), st
        # «место освободилось» — восстановление и докоп без дублей
        r2 = run_folder(FakeConn(uids=4), 'INBOX', p, st, CFG_S2, save_cb=cb)
        assert r2['copied'] == 4 and r2['error'] is None, r2
        assert mbox_uid_list(p) == [1, 2, 3, 4], mbox_uid_list(p)
        assert not st.get('failed_attempts'), st
    finally:
        shutil.rmtree(tmp); shutil.rmtree(sr)
    print('OK test_regression_stage2_enospc')


# --- 7. потеря доступа к SMB ---------------------------------------------------
def test_regression_stage2_smb_loss():
    tmp = tempfile.mkdtemp(); sr = tempfile.mkdtemp(prefix='st_')
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}; holder = {'f': st}
        def smb_boom():
            raise OSError('[WinError 64] network name no longer available')
        try:
            r1 = run_folder(FakeConn(uids=4), 'INBOX', p, st, CFG_S2, save_cb=smb_boom)
            raise AssertionError('crash must propagate: %r' % r1)
        except OSError as e:
            assert 'network name' in str(e), e
        assert os.path.isfile(mv.journal_path(p))
        # «SMB вернулся»: state с диска пуст (checkpoint не сохранился),
        # recovery усекает хвост и перекачивает батч
        st2 = _load_fs(sr, 'INBOX') or {}
        holder2 = {'f': st2}
        r2 = run_folder(FakeConn(uids=4), 'INBOX', p, st2, CFG_S2,
                        save_cb=_disk_cb(sr, 'INBOX', holder2))
        assert r2['copied'] == 4 and r2['error'] is None, r2
        assert mbox_uid_list(p) == [1, 2, 3, 4], mbox_uid_list(p)
        assert not os.path.exists(mv.journal_path(p))
    finally:
        shutil.rmtree(tmp); shutil.rmtree(sr)
    print('OK test_regression_stage2_smb_loss')



# --- 8. смена UIDVALIDITY: сохранение как генерации ---------------------------
def test_regression_stage2_uidvalidity_generations():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        errs = ListErrors()
        r1 = run_folder(FakeConn(uids=4, uidvalidity='777'), 'INBOX', p, st,
                        CFG_S2, errlog=errs)
        assert r1['copied'] == 4 and not r1['vchanged'], r1
        assert os.path.isfile(p)
        r2 = run_folder(FakeConn(uids=4, uidvalidity='999'), 'INBOX', p, st,
                        CFG_S2, errlog=errs)
        assert r2['vchanged'], r2
        assert r2['copied'] == 4, r2
        gen = os.path.join(tmp, 'INBOX.uv777.mbox')
        assert os.path.isfile(gen), os.listdir(tmp)
        assert mbox_uid_list(gen) == [1, 2, 3, 4], mbox_uid_list(gen)
        assert mbox_uid_list(p) == [1, 2, 3, 4], mbox_uid_list(p)
        mb = mailbox.mbox(gen)
        try:
            uv_tags = [m.get('X-Y360-UIDVALIDITY') for m in mb]
        finally:
            mb.close()
        assert all(_hdr(m, 'X-Y360-UIDVALIDITY') == '777' for m in mailbox.mbox(gen)), uv_tags
        mb = mailbox.mbox(p)
        try:
            uv_tags2 = [m.get('X-Y360-UIDVALIDITY') for m in mb]
        finally:
            mb.close()
        assert all(_hdr(m, 'X-Y360-UIDVALIDITY') == '999' for m in mailbox.mbox(p)), uv_tags2
        assert st['uidvalidity'] == '999' and st['count'] == 4, st
        events = [e for e in errs if e[4].startswith('uidvalidity-changed')]
        assert len(events) == 1, events
        assert 'old=777 new=999' in events[0][4], events
    finally:
        shutil.rmtree(tmp)
    print('OK test_regression_stage2_uidvalidity_generations')


def test_regression_stage2_uidvalidity_missing_no_destroy():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        errs = ListErrors()
        r1 = run_folder(FakeConn(uids=4, uidvalidity='777'), 'INBOX', p, st,
                        CFG_S2, errlog=errs)
        assert r1['copied'] == 4, r1
        # сервер не отдал UIDVALIDITY (или отдал мусор) — данные не уничтожаются
        r2 = run_folder(FakeConn(uids=4, uidvalidity=''), 'INBOX', p, st,
                        CFG_S2, errlog=errs)
        assert not r2['vchanged'], r2
        assert mbox_uid_list(p) == [1, 2, 3, 4], mbox_uid_list(p)
        assert st['uidvalidity'] == '777', 'valid uidvalidity kept: %s' % st
        assert st['last_uid'] == 4, st
        events = [e for e in errs if e[4].startswith('uidvalidity missing')]
        assert len(events) == 1, events
        r3 = run_folder(FakeConn(uids=5, uidvalidity='not-a-number'), 'INBOX', p,
                        st, CFG_S2, errlog=errs)
        assert not r3['vchanged'], r3
        assert mbox_uid_list(p) == [1, 2, 3, 4, 5], mbox_uid_list(p)
        assert st['uidvalidity'] == '777', st
        events = [e for e in errs if e[4].startswith('uidvalidity invalid')]
        assert len(events) == 1, events
    finally:
        shutil.rmtree(tmp)
    print('OK test_regression_stage2_uidvalidity_missing_no_destroy')


# --- 9. повреждение JSON-state --------------------------------------------------
def test_regression_stage2_corrupted_state():
    tmp = tempfile.mkdtemp(); sr = tempfile.mkdtemp(prefix='st_')
    try:
        # backup_user кладёт папки в <out_root>/<login> — согласуем путь
        out_user = os.path.join(tmp, 'u@example.com')
        os.makedirs(out_user)
        p = os.path.join(out_user, 'INBOX.mbox')
        st = {}; holder = {'f': st}; cb = _disk_cb(sr, 'INBOX', holder)
        r1 = run_folder(FakeConn(uids=4), 'INBOX', p, st, CFG_S2, save_cb=cb)
        assert r1['copied'] == 4 and r1['error'] is None, r1
        spath = mv.state_path_for(sr, 'u@example.com')
        assert os.path.isfile(spath) and os.path.isfile(spath + '.bak'), \
            (os.listdir(sr),)
        good = open(spath + '.bak', encoding='utf-8').read()
        # повреждён основной state — последний корректный снимок в .bak
        open(spath, 'w', encoding='utf-8').write('{corrupted json !!!')
        fs = mv.load_state(sr, 'u@example.com')
        assert isinstance(fs, dict), fs
        assert fs['INBOX']['last_uid'] == 4, fs
        # основной файл восстановлен из .bak
        assert open(spath, encoding='utf-8').read() == good
        # повреждены оба — копирование не начинается
        open(spath, 'w', encoding='utf-8').write('also corrupted')
        open(spath + '.bak', 'w', encoding='utf-8').write('also corrupted')
        assert mv.load_state(sr, 'u@example.com') is None
        # ящик: статус blocked, копирование не запускалось
        orig_cy = mv.connect_yandex
        mv.connect_yandex = lambda tm, login, cfg: ListConn(uids=9)
        try:
            cfg = {'VAULT_THREADS': '1', 'RECONNECT_DELAY': '0',
                   'VAULT_FULL_RESCAN_H': '24', 'VAULT_SKIP_H': '0'}
            status, rows = mv.backup_user('u@example.com', cfg, None, tmp, sr,
                                          lambda m: None)
        finally:
            mv.connect_yandex = orig_cy
        assert status == 'blocked', (status, rows)
        assert rows and all('state corrupted' in r[5] for r in rows), rows
        assert mbox_uid_list(p) == [1, 2, 3, 4], 'no copying on corrupted state'
        # ручное восстановление .bak → прогон продолжает
        open(spath, 'w', encoding='utf-8').write(good)
        mv.connect_yandex = lambda tm, login, cfg: ListConn(uids=9)
        try:
            status2, rows2 = mv.backup_user('u@example.com', cfg, None, tmp, sr,
                                            lambda m: None)
        finally:
            mv.connect_yandex = orig_cy
        assert status2 == 'ok', (status2, rows2)
        assert any(r[1] == 5 for r in rows2), rows2
        assert mbox_uid_list(p) == [1, 2, 3, 4, 5, 6, 7, 8, 9], mbox_uid_list(p)
    finally:
        shutil.rmtree(tmp); shutil.rmtree(sr)
    print('OK test_regression_stage2_corrupted_state')


# --- журнал: принадлежность, коммит по seq, усечение ---------------------------
def test_regression_stage2_journal_ownership_and_seq():
    log = lambda s: None
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        mb = mailbox.mbox(p)
        try:
            for i in (1, 2):
                mb.add(mbox_message(b'From: a@x\r\n\r\nbody\r\n', '', '',
                                    folder_label='INBOX'))
        finally:
            mb.close()
        size0 = os.path.getsize(p)
        fs = {'uidvalidity': '777', 'size': size0, 'seq': 3}
        jp = mv.journal_path(p)
        # чужой журнал: файл и журнал НЕ трогаются, папка блокируется
        mv.write_journal(p, {'file': 'OTHER.mbox', 'offset': 5,
                             'uidvalidity': '777', 'uids': [9], 'seq': 3})
        blocks = []
        real = mv.journal_recover(p, fs, '777', log, None, 'u@example.com',
                                  'INBOX', block=blocks)
        assert real == size0 and os.path.getsize(p) == size0
        assert len(blocks) == 1 and os.path.exists(jp)
        # corrupt: журнал не парсится — блок, журнал сохраняется
        with open(jp, 'w', encoding='utf-8') as fh:
            fh.write('{broken json')
        blocks = []
        real = mv.journal_recover(p, fs, '777', log, None, 'u@example.com',
                                  'INBOX', block=blocks)
        assert real == size0 and len(blocks) == 1 and os.path.exists(jp)
        # offset за границей файла — блок, файл не трогается
        mv.write_journal(p, {'file': 'INBOX.mbox', 'offset': 999999,
                             'uidvalidity': '777', 'uids': [9], 'seq': 3})
        blocks = []
        real = mv.journal_recover(p, fs, '777', log, None, 'u@example.com',
                                  'INBOX', block=blocks)
        assert real == size0 and os.path.getsize(p) == size0
        assert len(blocks) == 1 and os.path.exists(jp)
        # коммит: seq вырос после начала операции — журнал закрывается,
        # хвост НЕ усекается
        mv.write_journal(p, {'file': 'INBOX.mbox', 'offset': size0,
                             'uidvalidity': '777', 'uids': [5, 6], 'seq': 3})
        fs2 = {'uidvalidity': '777', 'size': size0, 'seq': 4}
        real = mv.journal_recover(p, fs2, '777', log, None, 'u@example.com',
                                  'INBOX')
        assert real == size0 and os.path.getsize(p) == size0
        assert not os.path.exists(jp)
        # незавершённая операция: seq не вырос — усечение хвоста до offset
        mb = mailbox.mbox(p)
        try:
            mb.add(mbox_message(b'From: a@x\r\n\r\nbody2\r\n', '', '',
                                folder_label='INBOX', uid=7, uidvalidity='777'))
        finally:
            mb.close()
        size1 = os.path.getsize(p)
        assert size1 > size0
        mv.write_journal(p, {'file': 'INBOX.mbox', 'offset': size0,
                             'uidvalidity': '777', 'uids': [7], 'seq': 3})
        real = mv.journal_recover(p, fs, '777', log, None, 'u@example.com',
                                  'INBOX')
        assert real == size0 and os.path.getsize(p) == size0
        # журнал с чужим UIDVALIDITY — блок, файл не трогается
        mb = mailbox.mbox(p)
        try:
            mb.add(mbox_message(b'From: a@x\r\n\r\nbody3\r\n', '', '',
                                folder_label='INBOX', uid=8, uidvalidity='777'))
        finally:
            mb.close()
        size2 = os.path.getsize(p)
        mv.write_journal(p, {'file': 'INBOX.mbox', 'offset': size0,
                             'uidvalidity': '555', 'uids': [8], 'seq': 3})
        blocks = []
        real = mv.journal_recover(p, fs, '777', log, None, 'u@example.com',
                                  'INBOX', block=blocks)
        assert real == size2 and os.path.getsize(p) == size2
        assert len(blocks) == 1 and os.path.exists(jp)
        # probe: corrupt/'ok'/'none' различаются
        assert mv.journal_probe(p) == ('ok', {'file': 'INBOX.mbox', 'offset': size0,
                                              'uidvalidity': '555', 'uids': [8], 'seq': 3})
        os.remove(jp)
        assert mv.journal_probe(p) == ('none', None)
    finally:
        shutil.rmtree(tmp)
    print('OK test_regression_stage2_journal_ownership_and_seq')


# --- --full: сверочный проход без удаления копий --------------------------------
def test_regression_stage2_full_reconcile():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        r1 = run_folder(FakeConn(uids=4), 'INBOX', p, st, CFG_S2)
        assert r1['copied'] == 4, r1
        mtime_before = os.path.getmtime(p)
        # полный проход: имеют 1-4, сервер 1-8 — докопываются только 5-8
        r2 = run_folder(FakeConn(uids=8), 'INBOX', p, st, CFG_S2, full=True)
        assert r2['copied'] == 4, r2
        assert mbox_uid_list(p) == [1, 2, 3, 4, 5, 6, 7, 8], mbox_uid_list(p)
        assert st['last_uid'] == 8 and st['count'] == 8, st
        # повторный полный проход: ничего не докопывается и не удаляется
        r3 = run_folder(FakeConn(uids=8), 'INBOX', p, st, CFG_S2, full=True)
        assert r3['copied'] == 0 and r3['error'] is None, r3
        assert mbox_uid_list(p) == [1, 2, 3, 4, 5, 6, 7, 8]
        # старый архив без X-Y360-UID: full не уничтожает и не дублирует
        p2 = os.path.join(tmp, 'OLD.mbox')
        st2 = {'uidvalidity': '777', 'last_uid': 2, 'count': 2}
        mb = mailbox.mbox(p2)
        try:
            mb.add(mbox_message(b'From: a@x\r\n\r\nbody1\r\n', '', '',
                                folder_label='OLD', add_header=False))
            mb.add(mbox_message(b'From: a@x\r\n\r\nbody2\r\n', '', '',
                                folder_label='OLD', add_header=False))
        finally:
            mb.close()
        r4 = run_folder(FakeConn(uids=4), 'OLD', p2, st2, CFG_S2, full=True)
        assert r4['error'] is None, r4
        assert len(mbox_uid_list(p2)) == 4, mbox_uid_list(p2)
        assert mbox_uid_list(p2).count(None) == 2, 'old letters kept'
    finally:
        shutil.rmtree(tmp)
    print('OK test_regression_stage2_full_reconcile')


# --- --recreate: новая генерация, прежний архив сохраняется ---------------------
def test_regression_stage2_recreate_generation():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        r1 = run_folder(FakeConn(uids=4), 'INBOX', p, st, CFG_S2)
        assert r1['copied'] == 4, r1
        r2 = run_folder(FakeConn(uids=4), 'INBOX', p, st, CFG_S2, recreate=True)
        assert r2['copied'] == 4 and r2['error'] is None, r2
        gens = [f for f in os.listdir(tmp) if f.endswith('.mbox')]
        assert len(gens) == 2, gens
        old = [f for f in gens if f != 'INBOX.mbox'][0]
        assert old.startswith('INBOX.recreated-'), old
        assert mbox_uid_list(os.path.join(tmp, old)) == [1, 2, 3, 4]
        assert mbox_uid_list(p) == [1, 2, 3, 4], 'fresh copy, no dups'
        assert st['last_uid'] == 4 and st['count'] == 4, st
    finally:
        shutil.rmtree(tmp)
    print('OK test_regression_stage2_recreate_generation')


# --- уменьшение mbox и неподтверждённый хвост без журнала ----------------------
def test_regression_stage2_mbox_shrank_and_tail():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}; holder = {'f': st}; cb = _disk_cb(tmp + '/st', 'INBOX', holder)
        os.makedirs(tmp + '/st')
        r1 = run_folder(FakeConn(uids=4), 'INBOX', p, st, CFG_S2, save_cb=cb)
        assert r1['copied'] == 4, r1
        csize = os.path.getsize(p)
        # частичное усечение mbox — копирование папки останавливается
        with open(p, 'r+b') as fh:
            fh.truncate(csize - 5)
        errs = ListErrors()
        r2 = run_folder(FakeConn(uids=6), 'INBOX', p, st, CFG_S2, save_cb=cb,
                        errlog=errs)
        assert 'mbox shrank' in (r2['error'] or ''), r2
        assert r2['copied'] == 0, r2
        events = [e for e in errs if e[4].startswith('mbox-shrunk')]
        assert len(events) == 1, events
        # --recreate решает: новая генерация со старыми данными, докоп заново
        r3 = run_folder(FakeConn(uids=6), 'INBOX', p, st, CFG_S2, save_cb=cb,
                        recreate=True)
        assert r3['copied'] == 6 and r3['error'] is None, r3
        gens = [f for f in os.listdir(tmp) if f.endswith('.mbox')]
        assert len(gens) == 2, gens
        assert mbox_uid_list(p) == [1, 2, 3, 4, 5, 6], mbox_uid_list(p)
        # неподтверждённый хвост без журнала — тоже остановка
        p2 = os.path.join(tmp, 'OTHER.mbox')
        st2 = {}; holder2 = {'f': st2}; cb2 = _disk_cb(tmp + '/st', 'OTHER', holder2)
        r4 = run_folder(FakeConn(uids=2), 'OTHER', p2, st2, CFG_S2, save_cb=cb2)
        assert r4['copied'] == 2, r4
        with open(p2, 'ab') as fh:
            fh.write(b'From: x@y\r\n\r\njunk tail\r\n')
        r5 = run_folder(FakeConn(uids=2), 'OTHER', p2, st2, CFG_S2, save_cb=cb2,
                        errlog=errs)
        assert 'unconfirmed bytes without journal' in (r5['error'] or ''), r5
        assert r5['copied'] == 0, r5
        events = [e for e in errs if e[4].startswith('mbox-tail-unconfirmed')]
        assert len(events) == 1, events
    finally:
        shutil.rmtree(tmp)
    print('OK test_regression_stage2_mbox_shrank_and_tail')


# --- метаданные писем -----------------------------------------------------------
def test_regression_stage2_message_metadata():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        run_folder(FakeConn(uids=3), 'INBOX', p, st, CFG_S2)
        mb = mailbox.mbox(p)
        try:
            for msg in mb:
                assert _hdr(msg, 'X-Y360-UID') in ('1', '2', '3'), _hdr(msg, 'X-Y360-UID')
                assert _hdr(msg, 'X-Y360-UIDVALIDITY') == '777', _hdr(msg, 'X-Y360-UIDVALIDITY')
                assert _hdr(msg, 'X-Y360-Folder') == 'INBOX', _hdr(msg, 'X-Y360-Folder')
                assert _hdr(msg, 'X-Y360-Internaldate') == '05-Jan-2023 10:00:00 +0300'
        finally:
            mb.close()
        # Message-ID не используется как критерий уникальности: два письма с
        # одинаковым Message-ID, но разными UID — копируются оба
        p2 = os.path.join(tmp, 'SAMEID.mbox')
        st2 = {}
        class SameIdConn(FakeConn):
            def uid(self, cmd, *args):
                if cmd == 'FETCH':
                    out = []
                    for u in self._expand(args[0]):
                        raw = (b'From: x@y\r\nMessage-ID: <same@host>\r\n'
                               b'\r\nbody %d\r\n' % u)
                        meta = (b'1 (UID %d FLAGS () INTERNALDATE '
                                b'"05-Jan-2023 10:00:00 +0300")' % u)
                        out.append((meta, raw))
                    return 'OK', out
                return FakeConn.uid(self, cmd, *args)
        r = run_folder(SameIdConn(uids=3), 'SAMEID', p2, st2, CFG_S2)
        assert r['copied'] == 3, r
        mb = mailbox.mbox(p2)
        try:
            n = len(list(mb))
        finally:
            mb.close()
        assert n == 3, n
    finally:
        shutil.rmtree(tmp)
    print('OK test_regression_stage2_message_metadata')


# --- CLI-гвард: --recreate без --yes -------------------------------------------
def test_regression_stage2_recreate_guard_cli():
    tmp = tempfile.mkdtemp()
    try:
        env = os.path.join(tmp, 'test.env')
        with open(env, 'w', encoding='utf-8') as fh:
            fh.write('BACKUP_DIR=%s\n' % tmp)
            fh.write('LOG_FILE=%s\n' % os.path.join(tmp, 'run.log'))
        r = subprocess.run(
            [sys.executable, 'y360_mail_vault.py', '--recreate', '--env', env,
             '--only', 'u@example.com'],
            capture_output=True, text=True, timeout=60)
        assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
        assert '--recreate' in r.stdout and '--yes' in r.stdout, r.stdout
        # с --yes: recreate-гвард проходит, ящик пропускается (места мало
        # в контейнере) — v1.36: недоступность хранилища -> exit code 5
        r2 = subprocess.run(
            [sys.executable, 'y360_mail_vault.py', '--recreate', '--yes',
             '--env', env, '--only', 'u@example.com'],
            capture_output=True, text=True, timeout=60)
        assert r2.returncode == 5, (r2.returncode, r2.stdout, r2.stderr)
    finally:
        shutil.rmtree(tmp)
    print('OK test_regression_stage2_recreate_guard_cli')



# ==================== v1.33: этап 3 — IMAP/OAuth/ИБ ====================
# --- 1. TLS -------------------------------------------------------------------
def test_stage3_tls_context_and_close():
    import ssl as _ssl
    saved_cls = mv.imaplib.IMAP4_SSL
    holder = {}
    created = []
    class FakeSSLConn:
        def __init__(self, host, port, ssl_context=None, timeout=None):
            self.host, self.port = host, port
            self.ssl_context = ssl_context
            self.timeout = timeout
            self.shutdown_n = 0
            self.capabilities = [b'AUTH=XOAUTH2']
            created.append(self)
        def shutdown(self):
            self.shutdown_n += 1
        def authenticate(self, mech, cb):
            holder['auth'] = True
            raise imaplib.IMAP4.error('AUTHENTICATIONFAILED: bad credentials')
    mv.imaplib.IMAP4_SSL = FakeSSLConn
    try:
        # проверка сертификата и имени сервера включена всегда
        err = None
        try:
            c1 = mv.xoauth_connect('imap.example.com', 993, 'u@example.com',
                                   'tok', 30)
        except imaplib.IMAP4.error as e:
            c1 = None
            err = e
        try:
            c2 = mv.xoauth_connect('imap2.example.com', 993, 'u@example.com',
                                   'tok', 30)
        except imaplib.IMAP4.error:
            c2 = None
        assert err is not None, 'auth error must propagate'
        # ошибка аутентификации не отключает проверку TLS
        assert len(created) == 2, created
        c1, c2 = created
        assert isinstance(c1.ssl_context, _ssl.SSLContext), c1.ssl_context
        assert c1.ssl_context.check_hostname is True
        assert c1.ssl_context.verify_mode == _ssl.CERT_REQUIRED
        # один и тот же контекст для основного и резервного хоста
        assert c1.ssl_context is c2.ssl_context, (c1.ssl_context, c2.ssl_context)
        # неаутентифицированные соединения закрываются
        assert c1.shutdown_n == 1, c1.shutdown_n
        assert c2.shutdown_n == 1, c2.shutdown_n
    finally:
        mv.imaplib.IMAP4_SSL = saved_cls
    print('OK test_stage3_tls_context_and_close')


# --- 2. OAuth-ретраи ------------------------------------------------------------
def test_stage3_token_retries():
    orig_open = mv.urllib.request.urlopen
    orig_sleep = mv.time.sleep
    sleeps = []
    calls = []
    holder = {'n': 0}
    class R:
        def __init__(self, body, code=None, headers=None):
            self._b = body; self._c = code; self._h = headers
        def read(self):
            return self._b
        def getcode(self):
            return self._c or 200
        @property
        def headers(self):
            return self._h or {}
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
    def fake(body=b'{"access_token": "tok", "expires_in": 3600}',
             code=None, headers=None):
        calls.append(code)
        if code is not None:
            err = mv.urllib.error.HTTPError('https://x/token', code, 'err',
                                            headers or {}, None)
            err.read = lambda: body
            raise err
        return R(body)
    mv.time.sleep = lambda s: sleeps.append(s)
    try:
        # 429 c Retry-After: пауза ровно из заголовка
        seq429 = {'n': 0}
        def first429(req, timeout=None):
            seq429['n'] += 1
            return fake(headers={'Retry-After': '2'},
                        code=429 if seq429['n'] == 1 else None,
                        body=b'{"access_token": "tok", "expires_in": 3600}')
        mv.urllib.request.urlopen = first429
        sleeps.clear(); calls.clear()
        tm = mv.TokenManager('id', 'sec')
        tok = tm.get('u@example.com')
        assert tok == 'tok'
        assert calls == [429, None], calls
        assert sleeps == [2.0], sleeps  # Retry-After учтён
        # кэш: второй get не ходит в сеть
        tm.get('u@example.com')
        assert len(calls) == 2, calls
        # 500 → 503 без Retry-After: экспоненциальный backoff с jitter
        calls.clear(); sleeps.clear()
        codes = [500, 503, None]
        it = iter(codes)
        mv.urllib.request.urlopen = lambda req, timeout=None: fake(
            code=next(it), body=b'{"access_token": "tok", "expires_in": 3600}')
        tm2 = mv.TokenManager('id', 'sec')
        assert tm2.get('u@example.com') == 'tok'
        assert calls == [500, 503, None], calls
        assert len(sleeps) == 2
        assert 1.5 <= sleeps[0] <= 2.5, sleeps  # 2 * jitter(0.75..1.25)
        assert 3.0 <= sleeps[1] <= 5.0, sleeps   # 4 * jitter
        # 401 — конфигурационная/авторизационная ошибка: без ретраев
        calls.clear(); sleeps.clear()
        mv.urllib.request.urlopen = lambda req, timeout=None: fake(
            code=401, body=b'{"error": "invalid_grant"}')
        tm3 = mv.TokenManager('id', 'sec')
        try:
            tm3.get('u@example.com')
            assert False, 'must raise'
        except RuntimeError as e:
            assert '401' in str(e), e
        assert calls == [401] and sleeps == [], (calls, sleeps)
        # секрет не попадает в сообщение об ошибке
        calls.clear()
        mv.urllib.request.urlopen = lambda req, timeout=None: fake(
            code=401, body=b'error for r=client_secret=TOPSECRET123')
        tm4 = mv.TokenManager('id', 'sec')
        try:
            tm4.get('u@example.com')
            assert False, 'must raise'
        except RuntimeError as e:
            assert 'TOPSECRET123' not in str(e), e
            assert '<redacted>' in str(e), e
        # исчерпание ретраев временных ошибок
        calls.clear(); sleeps.clear()
        holder['n'] = 0
        mv.urllib.request.urlopen = lambda req, timeout=None: fake(
            code=429, headers={'Retry-After': '1'},
            body=b'{"error": "temp"}')
        tm5 = mv.TokenManager('id', 'sec')
        try:
            tm5.get('u@example.com')
            assert False, 'must raise'
        except RuntimeError as e:
            assert '429' in str(e), e
        assert len(calls) == 4, calls  # 1 + 3 ретрая, не бесконечно
        assert len(sleeps) == 3, sleeps
    finally:
        mv.urllib.request.urlopen = orig_open
        mv.time.sleep = orig_sleep
    print('OK test_stage3_token_retries')


def test_stage3_secret_redaction():
    s = mv.redact('cfg client_secret=ABC-123 authorization: Basic dXNlcg== '
                  'Bearer xyz.abc token access_token=987654 ok')
    assert 'ABC-123' not in s and '987654' not in s and 'xyz.abc' not in s
    assert '<redacted>' in s
    assert 'ok' in s  # остальной текст сохранён
    assert mv.redact('nothing to hide') == 'nothing to hide'
    print('OK test_stage3_secret_redaction')


# --- 4. классификация ошибок ----------------------------------------------------
def test_stage3_err_kind():
    cases = [
        (imaplib.IMAP4.error('AUTHENTICATIONFAILED: invalid credentials'), 'auth'),
        (imaplib.IMAP4.error('XOAUTH2: A01 NO [AUTHENTICATIONFAILED] user'), 'auth'),
        (imaplib.IMAP4.error('[THROTTLED] rate limit exceeded, try again later'), 'ratelimit'),
        (imaplib.IMAP4.error('[UNAVAILABLE] UID FETCH Completed sc=101'), 'unavailable'),
        (imaplib.IMAP4.error('too many bad commands'), 'transport'),
        (OSError('[WinError 5] Access is denied'), 'fs'),
        (OSError('[Errno 28] No space left on device'), 'fs'),
        (OSError('disk full'), 'fs'),
        (OSError('[WinError 64] network name no longer available'), 'transport'),
        (imaplib.IMAP4.error('XOAUTH2: EOF during auth (3 empty lines)'), 'transport'),
        (imaplib.IMAP4.error('NO [NONEXISTENT] unknown mailbox'), 'imap'),
        (ValueError('bad data'), 'other'),
    ]
    for err, want in cases:
        got = mv.err_kind(err)
        assert got == want, (err, got, want)
    print('OK test_stage3_err_kind')


def test_stage3_fs_error_no_reconnect():
    # ошибка записи на диск не должна вызывать переподключение к IMAP
    tmp = tempfile.mkdtemp()
    try:
        stats = {'connect': 0}
        saved_cy = mv.connect_yandex
        saved_ss = mv.save_state
        def fake_connect(tm, login, cfg):
            stats['connect'] += 1
            return ListConn(uids=3)
        mv.connect_yandex = fake_connect
        def boom(*a, **kw):
            raise OSError('[WinError 5] Access is denied')
        mv.save_state = boom
        try:
            status, rows = mv.backup_user(
                'u@example.com',
                {'BATCH_RETRIES': '3', 'RECONNECT_DELAY': '0',
                 'VAULT_FULL_RESCAN_H': '24'},
                None, tmp, tmp, lambda m: None)
        finally:
            mv.connect_yandex = saved_cy
            mv.save_state = saved_ss
        # v1.36: не скопировано ни одного письма (state не сохранён) -> error
        assert status == 'error', (status, rows)
        assert rows and any('Access is denied' in r[5] for r in rows), rows
        # переподключения не было — ошибка файловой системы
        assert stats['connect'] == 1, stats
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage3_fs_error_no_reconnect')


def test_stage3_auth_error_no_reconnect():
    tmp = tempfile.mkdtemp()
    try:
        stats = {'connect': 0}
        saved_cy = mv.connect_yandex
        class AuthFailConn(ListConn):
            def select(self, name, readonly=True):
                if isinstance(name, bytes):
                    name = name.decode('ascii', 'replace')
                if str(name).strip('"') == 'INBOX':
                    raise imaplib.IMAP4.error(
                        'AUTHENTICATIONFAILED: invalid credentials')
                return super().select(name, readonly=readonly)
        def fake_connect(tm, login, cfg):
            stats['connect'] += 1
            return AuthFailConn(uids=3)
        mv.connect_yandex = fake_connect
        try:
            status, rows = mv.backup_user(
                'u@example.com',
                {'BATCH_RETRIES': '3', 'RECONNECT_DELAY': '0',
                 'VAULT_FULL_RESCAN_H': '24'},
                None, tmp, tmp, lambda m: None)
        finally:
            mv.connect_yandex = saved_cy
        # v1.36: Archive скопировала письма, INBOX упала -> partial
        assert status == 'partial', (status, rows)
        assert any('AUTHENTICATIONFAILED' in r[5] for r in rows), rows
        assert stats['connect'] == 1, stats  # без ретрая авторизации
        # вторая папка (Archive) обработана
        arch = [r for r in rows if r[0] == 'Archive'][0]
        assert arch[1] == 3 and arch[5] == '', arch
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage3_auth_error_no_reconnect')


# --- 3. reconnect: reselect + UIDVALIDITY --------------------------------------
class MidRunConn(ListConn):
    def __init__(self, uids, uidvalidity='777', fail_after=2):
        FakeConn.__init__(self, uids, uidvalidity)
        self.fail_folders = set()
        self._fetch_n = 0
        self.fail_after = fail_after
    def uid(self, cmd, *args):
        if cmd == 'FETCH':
            if self._fetch_n >= self.fail_after:
                raise imaplib.IMAP4.abort('socket error: connection reset by peer')
            r = super().uid(cmd, *args)
            self._fetch_n += 1
            return r
        return super().uid(cmd, *args)


class BadSelectConn(ListConn):
    def __init__(self, uids, uidvalidity='777'):
        FakeConn.__init__(self, uids, uidvalidity)
        self.fail_folders = set()
    def select(self, name, readonly=True):
        return 'NO', [b'NO mailbox']
    def uid(self, cmd, *args):
        if cmd == 'FETCH':
            raise imaplib.IMAP4.error('FETCH: NO mailbox selected')
        return super().uid(cmd, *args)


def test_stage3_reconnect_uidvalidity_midrun():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        cfg = {'FETCH_CHUNK': '1', 'BATCH_RETRIES': '3', 'RECONNECT_DELAY': '0',
               'VAULT_FULL_RESCAN_H': '24'}
        conn1 = MidRunConn(6, '777', fail_after=3)
        conn2 = FakeConn(6, '999')
        box = {'imap': conn1}
        reconnects = []
        def rec():
            reconnects.append(1)
            box['imap'] = conn2
            return conn2
        r = run_folder(None, 'INBOX', p, st, cfg, box=box, reconnect=rec)
        assert r['error'] and 'mid-run' in r['error'], r
        # прежний архив сохранён как генерация
        gen = os.path.join(tmp, 'INBOX.uv777.mbox')
        assert os.path.isfile(gen), os.listdir(tmp)
        assert mbox_uid_list(gen) == [1, 2, 3], mbox_uid_list(gen)
        # state очищен — следующий прогон копирует всё заново
        assert st.get('uidvalidity') in (None, ''), st
        r2 = run_folder(FakeConn(6, '999'), 'INBOX', p, st,
                        {'VAULT_FULL_RESCAN_H': '24'})
        assert r2['copied'] == 6 and r2['error'] is None, r2
        assert mbox_uid_list(p) == [1, 2, 3, 4, 5, 6], mbox_uid_list(p)
        # журнал не остался
        assert not os.path.exists(p + '.journal')
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage3_reconnect_uidvalidity_midrun')


def test_stage3_select_fail_after_reconnect():
    # реальный путь: backup_user с заменённым connect_yandex
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        stats = {'connect': 0}
        saved_cy = mv.connect_yandex
        def fake_connect(tm, login, cfg):
            stats['connect'] += 1
            if stats['connect'] == 1:
                return MidRunConn(6, '777', fail_after=0)
            return BadSelectConn(6, '777')
        mv.connect_yandex = fake_connect
        try:
            status, rows = mv.backup_user(
                'u@example.com',
                {'BATCH_RETRIES': '3', 'RECONNECT_DELAY': '0',
                 'VAULT_FAIL_ATT': '5', 'VAULT_FULL_RESCAN_H': '24'},
                None, tmp, tmp, lambda m: None)
        finally:
            mv.connect_yandex = saved_cy
        # v1.36: ни одного скопированного письма -> error
        assert status == 'error', (status, rows)
        # SELECT после reconnect не удался: копирование остановлено,
        # попытки ограничены, без зависания и без порчи данных
        assert rows and any(r[5] for r in rows), rows
        assert all(r[1] == 0 for r in rows), rows
        assert mbox_uid_list(p) == [], 'nothing written'
        # reconnect был (2: батч-ретрай + ретрай папки), не бесконечный
        assert 2 <= stats['connect'] <= 4, stats
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage3_select_fail_after_reconnect')


def test_stage3_ratelimit_backoff():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        orig_sleep = mv.time.sleep
        sleeps = []
        mv.time.sleep = lambda s: sleeps.append(s)
        try:
            class RLConn(FakeConn):
                def uid(self, cmd, *args):
                    if cmd == 'FETCH':
                        raise imaplib.IMAP4.error(
                            '[THROTTLED] rate limit exceeded')
                    return super().uid(cmd, *args)
            conn = RLConn(6)
            box = {'imap': conn}
            def rec():
                return box['imap']
            r = run_folder(None, 'INBOX', p, st,
                           {'FETCH_CHUNK': '16', 'BATCH_RETRIES': '2',
                            'RECONNECT_DELAY': '2', 'VAULT_FULL_RESCAN_H': '24'},
                           box=box, reconnect=rec)
            assert r['error'] and 'gave up' in r['error'], r
            # ретраи с экспоненциальной паузой: 2*2^1=4, 2*2^2=8
            assert sleeps == [4, 8], sleeps
        finally:
            mv.time.sleep = orig_sleep
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage3_ratelimit_backoff')


# --- 5. только чтение -----------------------------------------------------------
class RecordingConn(FakeConn):
    def __init__(self, uids=3, uidvalidity='777'):
        super().__init__(uids, uidvalidity)
        self.calls = []
    def list(self):
        self.calls.append(('list',))
        return 'OK', []
    def select(self, name, readonly=True):
        self.calls.append(('select', readonly))
        return super().select(name, readonly=readonly)
    def response(self, cmd, *args):
        self.calls.append(('response', cmd))
        return super().response(cmd, *args)
    def uid(self, cmd, *args):
        self.calls.append(('uid', cmd, args[1] if len(args) > 1 else ''))
        return super().uid(cmd, *args)


def test_stage5_readonly_no_mutations():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        conn = RecordingConn(6)
        r = run_folder(conn, 'INBOX', p, st,
                       {'VAULT_FULL_RESCAN_H': '24', 'FETCH_CHUNK': '2'})
        assert r['copied'] == 6 and r['error'] is None, r
        sel = [c for c in conn.calls if c[0] == 'select']
        assert sel and all(c[1] is True for c in sel), sel
        uidcmds = [c for c in conn.calls if c[0] == 'uid']
        kinds = {c[1] for c in uidcmds}
        assert kinds <= {'SEARCH', 'FETCH'}, kinds
        for c in uidcmds:
            if c[1] == 'FETCH':
                assert 'BODY.PEEK[]' in c[2], c
                assert not re.search(r'(?<!\.PEEK)\.BODY\[\]|(?<!\.PEEK)BODY\[\]',
                                     c[2]), c
        forbidden = ('STORE', 'APPEND', 'EXPUNGE', 'COPY', 'DELETE',
                     'CREATE', 'RENAME', 'CLOSE', 'UNSELECT', 'SETQUOTA',
                     'SUBSCRIBE')
        assert not any(c[1].upper() in forbidden for c in uidcmds if len(c) > 1), uidcmds
        assert all(c[1] != 'store' for c in conn.calls)
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage5_readonly_no_mutations')


# --- 6. prescan RFC822.SIZE ------------------------------------------------------
class SizeConn(FakeConn):
    def __init__(self, uids=3, size=40, uidvalidity='777'):
        super().__init__(uids, uidvalidity)
        self.size = size
        self.size_fetches = 0
    def uid(self, cmd, *args):
        if cmd == 'FETCH' and any('RFC822.SIZE' in str(a) for a in args):
            self.size_fetches += 1
            out = []
            for u in self._expand(args[0]):
                meta = b'1 (UID %d RFC822.SIZE %d)' % (u, self.size)
                out.append((meta, b''))
            return 'OK', out
        return super().uid(cmd, *args)


def test_stage3_prescan_size_limit():
    tmp = tempfile.mkdtemp()
    logs = []
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        cfg = {'VAULT_SIZE_PRESCAN': '1', 'CHUNK_MAX_BYTES': '120',
               'FETCH_CHUNK': '16', 'VAULT_FULL_RESCAN_H': '24'}
        conn = SizeConn(6, size=40)
        r = run_folder(conn, 'INBOX', p, st, cfg,
                       log=lambda m: logs.append(m))
        assert r['copied'] == 6 and r['error'] is None, r
        assert mbox_uid_list(p) == [1, 2, 3, 4, 5, 6], mbox_uid_list(p)
        # батчи обрезаны по сумме SIZE (40*3=120 >= 120)
        assert any('prescan' in m for m in logs), logs
        assert conn.size_fetches >= 2, conn.size_fetches
        # дефолтный режим: prescan-запросов нет
        conn2 = SizeConn(6, size=40)
        r2 = run_folder(conn2, 'INBOX', p, st, {'VAULT_FULL_RESCAN_H': '24'})
        assert r2['copied'] == 0 and r2['error'] is None, r2
        assert conn2.size_fetches == 0, conn2.size_fetches
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage3_prescan_size_limit')


def test_stage3_prescan_failure_falls_back():
    tmp = tempfile.mkdtemp()
    logs = []
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        class BadSizeConn(SizeConn):
            def uid(self, cmd, *args):
                if cmd == 'FETCH' and any('RFC822.SIZE' in str(a) for a in args):
                    raise imaplib.IMAP4.error('UID FETCH SIZE: server error')
                return super().uid(cmd, *args)
        cfg = {'VAULT_SIZE_PRESCAN': '1', 'CHUNK_MAX_BYTES': '120',
               'FETCH_CHUNK': '16', 'VAULT_FULL_RESCAN_H': '24',
               'BATCH_RETRIES': '2'}
        conn = BadSizeConn(4, size=40)
        r = run_folder(conn, 'INBOX', p, st, cfg,
                       log=lambda m: logs.append(m))
        assert r['copied'] == 4 and r['error'] is None, r
        assert mbox_uid_list(p) == [1, 2, 3, 4], mbox_uid_list(p)
        assert any('prescan failed' in m for m in logs), logs
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage3_prescan_failure_falls_back')




# ==================== v1.34: этап 4 — хранилища и структура ====================
def test_stage4_state_root_compat():
    tmp = tempfile.mkdtemp()
    try:
        # STATE_DIR пуст — прежнее место (совместимость)
        assert mv.state_root_for({'STATE_DIR': ''}, tmp) == os.path.join(tmp, '.backup_state')
        assert mv.state_root_for({}, tmp) == os.path.join(tmp, '.backup_state')
        # STATE_DIR задан — независимый каталог
        sd = os.path.join(tmp, 'state')
        assert mv.state_root_for({'STATE_DIR': sd}, tmp) == sd
        assert mv.state_root_for({'STATE_DIR': sd + ' '}, tmp) == sd
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print('OK test_stage4_state_root_compat')


def test_stage4_state_migration():
    old_root = tempfile.mkdtemp()
    new_root = tempfile.mkdtemp()
    try:
        old_dir = os.path.join(old_root, '.backup_state')
        os.makedirs(old_dir)
        with open(os.path.join(old_dir, 'user_x.json'), 'w') as fh:
            fh.write('{"INBOX": {"last_uid": 5}}')
        with open(os.path.join(old_dir, 'user_x.json.bak'), 'w') as fh:
            fh.write('{"INBOX": {}}')
        with open(os.path.join(old_dir, 'user_y.json'), 'w') as fh:
            fh.write('{}')
        # в новом месте уже есть user_y.json — не перезаписывается
        with open(os.path.join(new_root, 'user_y.json'), 'w') as fh:
            fh.write('{"NEW": 1}')
        logs = []
        n = mv.migrate_state(old_dir, new_root, logs.append)
        assert n == 2, n
        with open(os.path.join(new_root, 'user_x.json')) as fh:
            assert json.load(fh)['INBOX']['last_uid'] == 5
        assert os.path.exists(os.path.join(new_root, 'user_x.json.bak'))
        with open(os.path.join(new_root, 'user_y.json')) as fh:
            assert json.load(fh) == {'NEW': 1}
        # оригиналы остаются (резерв)
        assert os.path.exists(os.path.join(old_dir, 'user_x.json'))
        # идемпотентно
        assert mv.migrate_state(old_dir, new_root, logs.append) == 0
        # тот же каталог — no-op
        assert mv.migrate_state(old_dir, old_dir, logs.append) == 0
    finally:
        shutil.rmtree(old_root, ignore_errors=True)
        shutil.rmtree(new_root, ignore_errors=True)
    print('OK test_stage4_state_migration')


def test_stage4_placement_and_resolve():
    a = tempfile.mkdtemp()
    b = tempfile.mkdtemp()
    sr = tempfile.mkdtemp()
    keep_df = mv.disk_free_bytes
    try:
        cfg = {'BACKUP_DIR': a + ';' + b, 'VAULT_MIN_FREE_GB': '0'}
        # новый ящик уходит в первый доступный том (A)
        d, err = mv.resolve_mailbox_dir('n@example.com', cfg, a, {})
        assert d == a and err == '', (d, err)
        # ящик уже в B — закрепляется за B
        os.makedirs(os.path.join(b, 'e@example.com'))
        d, err = mv.resolve_mailbox_dir('e@example.com', cfg, a, {})
        assert d == b and err == '', (d, err)
        # закрепление: том недоступен (нет в BACKUP_DIR) — перенос НЕ выполняется
        d, err = mv.resolve_mailbox_dir('p@example.com', cfg, a,
                                        {'p@example.com': os.path.join(b, 'no-such-vol')})
        assert d is None and 'unavailable' in err, (d, err)
        # закреплённый доступный том — возвращается как есть
        d, err = mv.resolve_mailbox_dir('p2@example.com', cfg, a,
                                        {'p2@example.com': b})
        assert d == b and err == '', (d, err)
        # архивы на двух томах — ручной разбор
        os.makedirs(os.path.join(a, 'dup@example.com'))
        os.makedirs(os.path.join(b, 'dup@example.com'))
        d, err = mv.resolve_mailbox_dir('dup@example.com', cfg, a, {})
        assert d is None and 'multiple volumes' in err, (d, err)
        # новый ящик при нехватке места на всех томах — без тома
        mv.disk_free_bytes = lambda p: 0
        cfg1 = dict(cfg, VAULT_MIN_FREE_GB='1')
        d, err = mv.resolve_mailbox_dir('full@example.com', cfg1, a, {})
        assert d is None and 'free' in err, (d, err)
        mv.disk_free_bytes = keep_df
        # реестр сохраняется и читается обратно
        pl = {'x@example.com': a}
        mv.save_placement(sr, pl)
        assert mv.load_placement(sr) == pl
        # битый файл — {} (места считаются заново)
        with open(mv.placement_path_for(sr), 'w') as fh:
            fh.write('not json')
        assert mv.load_placement(sr) == {}
    finally:
        mv.disk_free_bytes = keep_df
        shutil.rmtree(a, ignore_errors=True)
        shutil.rmtree(b, ignore_errors=True)
        shutil.rmtree(sr, ignore_errors=True)
    print('OK test_stage4_placement_and_resolve')


def test_stage4_space_before():
    tmp = tempfile.mkdtemp()
    try:
        sr = os.path.join(tmp, 'state')
        os.makedirs(sr)
        calls = {'n': 0}
        def fake_connect(tm, login, cfg):
            calls['n'] += 1
            return FakeConn(3)
        saved_cy = mv.connect_yandex
        saved_df = mv.disk_free_bytes
        mv.connect_yandex = fake_connect
        mv.disk_free_bytes = lambda p: 0
        try:
            status, rows = mv.backup_user(
                'u@example.com',
                {'VAULT_MIN_FREE_GB': '1', 'VAULT_FULL_RESCAN_H': '24'},
                None, tmp, sr, lambda m: None)
        finally:
            mv.connect_yandex = saved_cy
            mv.disk_free_bytes = saved_df
        # том без резерва не используется: ящик пропущен до подключения
        assert status == 'skipped', (status, rows)
        assert rows == [], rows
        assert calls['n'] == 0, calls
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print('OK test_stage4_space_before')


def test_stage4_space_during():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        cfg = {'FETCH_CHUNK': '2', 'BATCH_RETRIES': '3', 'RECONNECT_DELAY': '0',
               'VAULT_FULL_RESCAN_H': '24', 'VAULT_SPACE_CHECK_EVERY': '1',
               'VAULT_MIN_FREE_GB': '1'}
        # первый вызов — места достаточно, второй — том заполнен
        calls = {'n': 0}
        def fake_df(path):
            calls['n'] += 1
            return 10 ** 12 if calls['n'] <= 1 else 0
        saved_df = mv.disk_free_bytes
        mv.disk_free_bytes = fake_df
        errs = ListErrors()
        try:
            r = run_folder(FakeConn(6), 'INBOX', p, st, cfg, errlog=errs)
        finally:
            mv.disk_free_bytes = saved_df
        # копирование остановлено между батчами корректно
        assert r['error'] and 'insufficient free space' in r['error'], r
        assert r['copied'] == 4, r
        assert mbox_uid_list(p) == [1, 2, 3, 4], mbox_uid_list(p)
        assert st['last_uid'] == 4, st
        assert st['size'] == os.path.getsize(p)
        assert calls['n'] == 2, calls
        # событие в журнале ошибок
        assert any('insufficient-space' in e[4] for e in errs), list(errs)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print('OK test_stage4_space_during')


def test_stage4_folder_names():
    # замены недопустимых символов -> хеш-суффикс, разные папки не collide
    h1 = mv.folder_file_name('INBOX/a|b')
    h2 = mv.folder_file_name('INBOX/a?b')
    assert h1.startswith(os.path.join('INBOX', 'a_b-')), h1
    assert h2.startswith(os.path.join('INBOX', 'a_b-')), h2
    assert h1 != h2, (h1, h2)
    # стабильность
    assert mv.folder_file_name('INBOX/a|b') == h1
    # чистое имя — без хеша (совместимость)
    assert mv.folder_file_name('INBOX/Отправленные') == os.path.join('INBOX', 'Отправленные')
    # зарезервированные имена -> хеш
    con = mv.folder_file_name('INBOX/CON')
    assert con != os.path.join('INBOX', 'CON_')
    assert '-' in os.path.basename(con), con
    # обрезка длинного сегмента -> хеш
    long_name = 'INBOX/' + 'X' * 150
    fn = mv.folder_file_name(long_name)
    assert len(os.path.basename(fn)) <= 100 + 9, fn
    assert os.path.basename(fn).startswith('X'), fn
    # длинный полный путь: итог укладывается в max_path_len
    deep = '/'.join(['K' * 90] * 3)
    fn2 = mv.folder_file_name(deep, max_path_len=60, path_prefix='C:/arch')
    full = os.path.join('C:/arch', fn2)
    assert len(full) <= 60, (len(full), fn2)
    print('OK test_stage4_folder_names')


def test_stage4_path_registry():
    out_user = tempfile.mkdtemp()
    sr = tempfile.mkdtemp()
    try:
        pmap = {}
        # новая папка — закрепляется как есть
        rel, pin = mv.resolve_mbox_relpath('INBOX', out_user, pmap)
        assert (rel, pin) == ('INBOX.mbox', True), (rel, pin)
        pmap['INBOX'] = rel
        # существующий файл прежних версий (v1.33 style) продолжается
        # (не переименовывается)
        os.makedirs(os.path.join(out_user, 'INBOX'), exist_ok=True)
        with open(os.path.join(out_user, 'a_b.mbox'), 'wb') as fh:
            fh.write(b'')
        rel2, pin2 = mv.resolve_mbox_relpath('a|b', out_user, pmap)
        assert rel2 == 'a_b.mbox' and pin2, (rel2, pin2)
        pmap['a|b'] = rel2
        # коллизия: занят другой папкой реестра -> хеш оригинала
        rel3, pin3 = mv.resolve_mbox_relpath('a?b', out_user, pmap)
        assert rel3 != rel2 and rel3.startswith('a_b-'), (rel3, rel2)
        assert rel3.endswith('.mbox')
        pmap['a?b'] = rel3
        # коллизия регистра: и Inbox, и inbox конфликтуют с закреплённым
        # INBOX.mbox — оба получают свои хеш-варианты (уникальность)
        rel4, _ = mv.resolve_mbox_relpath('Inbox', out_user, pmap)
        rel5, _ = mv.resolve_mbox_relpath('inbox', out_user, pmap)
        assert rel5 != rel4, (rel4, rel5)
        assert rel4 != 'Inbox.mbox' and rel5 != 'inbox.mbox', (rel4, rel5)
        # реестр в файле: сохранение и повторная загрузка
        mv.save_paths(sr, 'u@example.com', pmap)
        pmap2 = mv.load_paths(sr, 'u@example.com')
        assert pmap2 == pmap, (pmap2, pmap)
        # повторное сохранение создаёт .bak предыдущей версии
        prev = dict(pmap)
        pmap['EXTRA/x'] = 'EXTRA_x.mbox'
        mv.save_paths(sr, 'u@example.com', pmap)
        assert os.path.exists(mv.paths_path_for(sr, 'u@example.com') + '.bak')
        # битый файл — восстановление из .bak (предыдущая версия)
        with open(mv.paths_path_for(sr, 'u@example.com'), 'w') as fh:
            fh.write('broken')
        assert mv.load_paths(sr, 'u@example.com') == prev
        # закреплённый путь возвращается без пересчёта
        rel6, pin6 = mv.resolve_mbox_relpath('a|b', out_user, pmap)
        assert rel6 == 'a_b.mbox' and not pin6, (rel6, pin6)
    finally:
        shutil.rmtree(out_user, ignore_errors=True)
        shutil.rmtree(sr, ignore_errors=True)
    print('OK test_stage4_path_registry')


def test_stage4_lock_shared_state_dir():
    s1 = tempfile.mkdtemp()
    s2 = tempfile.mkdtemp()
    try:
        # живой чужой процесс держит lock: второй экземпляр не проходит,
        # lock-файл живого владельца не удаляется
        holder = subprocess.Popen(
            [sys.executable, '-c',
             'import sys, time; sys.path.insert(0, "."); '
             'import y360_mail_vault as mv; print(mv.acquire_lock(sys.argv[1]), flush=True); '
             'time.sleep(6)', s1],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            line = holder.stdout.readline().decode()
            assert s1 in line, line
            assert acquire_lock(s1) is None
            assert os.path.exists(os.path.join(s1, 'vault.lock'))
        finally:
            holder.wait()
        # мёртвый владелец — снимается автоматически, lock берётся заново
        p = acquire_lock(s1)
        assert p is not None, p
        # чужой lock другого STATE_DIR — независимая блокировка
        with open(os.path.join(s2, 'vault.lock'), 'w') as fh:
            fh.write(str(holder.pid))
        assert acquire_lock(s2) is not None
        os.remove(os.path.join(s2, 'vault.lock'))
        release_lock(p)
        # после release снова можно взять
        p3 = acquire_lock(s1)
        assert p3 is not None
        release_lock(p3)
    finally:
        shutil.rmtree(s1, ignore_errors=True)
        shutil.rmtree(s2, ignore_errors=True)
    print('OK test_stage4_lock_shared_state_dir')


class PmapConn(ListConn):
    """Две папки: INBOX и имя с недопустимым для Windows символом."""
    def list(self):
        return 'OK', [
            b'(\\\\HasNoChildren) "/" INBOX',
            '(\\\\HasNoChildren) "/" '
            + imap_quote(imap_utf7_encode('INBOX/Спам-мимик|1')),
        ]


def test_stage4_backup_user_path_map():
    tmp = tempfile.mkdtemp()
    try:
        sr = os.path.join(tmp, 'state')
        os.makedirs(sr)
        cfg = {'BATCH_RETRIES': '3', 'RECONNECT_DELAY': '0',
               'VAULT_FULL_RESCAN_H': '24', 'VAULT_MIN_FREE_GB': '0'}
        conns = []
        def fake_connect(tm, login, c):
            conn = PmapConn(4)
            conns.append(conn)
            return conn
        saved_cy = mv.connect_yandex
        mv.connect_yandex = fake_connect
        try:
            status, rows = mv.backup_user('u@example.com', cfg, None, tmp, sr,
                                          lambda m: None)
            # mbox-файлы на месте
            assert os.path.exists(os.path.join(tmp, 'u@example.com', 'INBOX.mbox'))
            # реестр путей создан и содержит закрепления
            pmap = mv.load_paths(sr, 'u@example.com')
            assert 'INBOX' in pmap and 'INBOX/Спам-мимик|1' in pmap, pmap
            assert pmap['INBOX'] == 'INBOX.mbox', pmap
            # хеш-суффикс у имени с заменой
            assert '-' in os.path.basename(pmap['INBOX/Спам-мимик|1']), pmap
            # повторный прогон: реестр закреплён, путь тот же (не переименовано)
            status2, rows2 = mv.backup_user('u@example.com', cfg, None, tmp, sr,
                                            lambda m: None)
            pmap2 = mv.load_paths(sr, 'u@example.com')
            assert pmap2 == pmap, (pmap2, pmap)
        finally:
            mv.connect_yandex = saved_cy
        assert len(conns) == 2, len(conns)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print('OK test_stage4_backup_user_path_map')

# ==================== v1.35: этап 5 — список ящиков ====================

class _Resp(object):
    def __init__(self, obj):
        self._b = json.dumps(obj).encode('utf-8')
    def read(self):
        return self._b
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


def _mk_user(i, **kw):
    d = {'id': 100 + i, 'nickname': 'user%d' % i,
         'email': 'user%d@example.com' % i, 'is_robot': False,
         'is_enabled': True, 'is_dismissed': False}
    d.update(kw)
    return d


def _users_urlopen_mock(items):
    """Фабрика подмены mv.urllib.request.urlopen: пагинация limit/offset."""
    calls = []

    def handler(req, timeout=60):
        url = req.full_url
        q = mv.urllib.parse.parse_qs(mv.urllib.parse.urlparse(url).query)
        offset = int(q['offset'][0])
        lim = int(q['limit'][0])
        calls.append((offset, lim))
        page = items[offset:offset + lim]
        return _Resp({'limit': lim, 'offset': offset,
                      'total': len(items), 'items': page})

    return handler, calls


def test_stage5_api_pagination():
    items = [_mk_user(i) for i in range(5)]
    handler, calls = _users_urlopen_mock(items)
    saved_uo = mv.urllib.request.urlopen
    saved_sleep = mv.time.sleep
    mv.urllib.request.urlopen = handler
    mv.time.sleep = lambda s: None
    try:
        users, total, complete, notes = mv.api_fetch_users_v2('123', 'tok', limit=2)
        assert complete and total == 5, (complete, total)
        assert len(users) == 5, users
        assert calls == [(0, 2), (2, 2), (4, 2)], calls
        assert 'user2@example.com' in users
        assert users['user3@example.com']['id'] == '103'
        # роботы и записи без email — пропущены
        items2 = [_mk_user(0), _mk_user(1, is_robot=True),
                  _mk_user(2, email='')]
        handler2, _ = _users_urlopen_mock(items2)
        mv.urllib.request.urlopen = handler2
        users2, total2, complete2, notes2 = mv.api_fetch_users_v2('123', 'tok', limit=10)
        assert list(users2) == ['user0@example.com'], users2
        assert notes2 and 'without email' in notes2[-1], notes2
    finally:
        mv.urllib.request.urlopen = saved_uo
        mv.time.sleep = saved_sleep
    print('OK test_stage5_api_pagination')


def test_stage5_api_errors_and_422_retry():
    calls = []
    saved_uo = mv.urllib.request.urlopen
    saved_sleep = mv.time.sleep
    mv.time.sleep = lambda s: None

    class _State:
        n = 0

    def handler(req, timeout=60):
        url = req.full_url
        q = mv.urllib.parse.parse_qs(mv.urllib.parse.urlparse(url).query)
        offset = int(q['offset'][0])
        lim = int(q['limit'][0])
        calls.append((offset, lim))
        _State.n += 1
        if _State.n == 1:
            raise mv.urllib.error.HTTPError(url, 422, 'Unprocessable', None, None)
        items = [_mk_user(i) for i in range(3)]
        return _Resp({'limit': lim, 'offset': offset,
                      'total': 3, 'items': items[offset:offset + lim]})

    mv.urllib.request.urlopen = handler
    try:
        users, total, complete, notes = mv.api_fetch_users_v2('123', 'tok', limit=1000)
        assert complete and len(users) == 3
        assert calls[0] == (0, 1000) and calls[1] == (0, 100), calls
        assert any('limit=1000' in n for n in notes), notes
        # 403 — без ретрая
        def handler403(req, timeout=60):
            raise mv.urllib.error.HTTPError(req.full_url, 403, 'Forbidden', None, None)
        mv.urllib.request.urlopen = handler403
        try:
            mv.api_fetch_users_v2('123', 'tok', limit=10)
            assert False, 'expected RuntimeError'
        except RuntimeError as e:
            assert 'HTTP 403' in str(e), e
        # 429 x3 — исчерпание ретраев
        calls.clear()
        def handler429(req, timeout=60):
            raise mv.urllib.error.HTTPError(req.full_url, 429, 'Too Many', None, None)
        mv.urllib.request.urlopen = handler429
        try:
            mv.api_fetch_users_v2('123', 'tok', limit=10)
            assert False, 'expected retry error'
        except RuntimeError as e:
            assert 'HTTP 429' in str(e) or 'retry' in str(e), e
    finally:
        mv.urllib.request.urlopen = saved_uo
        mv.time.sleep = saved_sleep
    print('OK test_stage5_api_errors_and_422_retry')


def test_stage5_merge_new_and_exclude():
    users = {
        'a@example.com': {'id': '1', 'blocked': False, 'dismissed': False},
        'b@example.com': {'id': '2', 'blocked': False, 'dismissed': False},
        'c@example.com': {'id': '3', 'blocked': False, 'dismissed': False},
    }
    rows = [{'email': 'b@example.com', 'include': False, 'uid': '2', 'status': ''}]
    merged = mv.merge_users(rows, users, total=3, complete=True)
    new_rows, rep = merged
    assert rep['added'] == ['a@example.com', 'c@example.com'], rep
    assert rep['excluded'] == ['b@example.com'], rep
    b = [r for r in new_rows if r['email'] == 'b@example.com'][0]
    assert b['include'] is False and b['status'] == ''
    a = [r for r in new_rows if r['email'] == 'a@example.com'][0]
    assert a['include'] is True and a['uid'] == '1'
    # повторное слияние — без дублей
    merged2 = mv.merge_users(new_rows, users, total=3, complete=True)
    new_rows2, rep2 = merged2
    assert rep2['added'] == [] and len(new_rows2) == 3
    print('OK test_stage5_merge_new_and_exclude')


def test_stage5_merge_rename_and_status():
    # смена email по стабильному id
    rows = [{'email': 'old@example.com', 'include': True, 'uid': '111', 'status': ''}]
    users = {'new@example.com': {'id': '111', 'blocked': False, 'dismissed': False}}
    new_rows, rep = mv.merge_users(rows, users, total=1, complete=True)
    assert rep['renamed'] == [('old@example.com', 'new@example.com')], rep
    assert new_rows[0]['email'] == 'new@example.com' and new_rows[0]['uid'] == '111'
    # конфликт: новый email занят другой записью
    rows2 = [{'email': 'old@example.com', 'include': True, 'uid': '111', 'status': ''},
             {'email': 'new@example.com', 'include': True, 'uid': '222', 'status': ''}]
    new_rows2, rep2 = mv.merge_users(rows2, users, total=1, complete=True)
    assert rep2['conflicts'], rep2
    old = [r for r in new_rows2 if r['uid'] == '111'][0]
    assert old['email'] == 'old@example.com', old
    # blocked/dismissed из API
    users3 = {
        'x@example.com': {'id': '5', 'blocked': True, 'dismissed': False},
        'y@example.com': {'id': '6', 'blocked': False, 'dismissed': True},
        'z@example.com': {'id': '7', 'blocked': False, 'dismissed': False},
    }
    rows3 = []
    new_rows3, rep3 = mv.merge_users(rows3, users3, total=3, complete=True)
    st = {r['email']: r['status'] for r in new_rows3}
    assert st['x@example.com'] == 'blocked' and st['y@example.com'] == 'dismissed'
    assert st['z@example.com'] == ''
    assert rep3['blocked'] == ['x@example.com'] and rep3['dismissed'] == ['y@example.com']
    print('OK test_stage5_merge_rename_and_status')


def test_stage5_merge_gone_and_incomplete():
    # пользователь с id, которого нет в API — gone; архивы не удаляются
    rows = [{'email': 'old@example.com', 'include': True, 'uid': '999', 'status': ''},
            {'email': 'manual@example.com', 'include': True, 'uid': '', 'status': ''}]
    users = {'new@example.com': {'id': '111', 'blocked': False, 'dismissed': False}}
    new_rows, rep = mv.merge_users(rows, users, total=1, complete=True)
    st = {r['email']: r['status'] for r in new_rows}
    assert st['old@example.com'] == 'gone', st
    # запись без id и без email в API — не изменяется
    assert st['manual@example.com'] == '', st
    assert rep['gone'] == ['old@example.com'], rep
    # неполный ответ — слияние не выполняется
    assert mv.merge_users(rows, users, total=50, complete=False) is None
    # список ящиков: blocked/dismissed/gone не попадают в бэкап
    rows4 = [{'email': 'a@x.com', 'include': True, 'uid': '', 'status': ''},
             {'email': 'b@x.com', 'include': True, 'uid': '', 'status': 'blocked'},
             {'email': 'c@x.com', 'include': False, 'uid': '', 'status': ''}]
    assert mv.mailboxes_from_rows(rows4) == ['a@x.com']
    print('OK test_stage5_merge_gone_and_incomplete')


def test_stage5_csv_roundtrip():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'users.csv')
        rows = [{'email': 'a@example.com', 'include': True, 'uid': '1', 'status': ''},
                {'email': 'b@example.com', 'include': False, 'uid': '2',
                 'status': 'blocked'}]
        n = mv.write_users_csv(p, rows, domain='example.com')
        assert n == 2
        with open(p, encoding='utf-8-sig') as fh:
            content = fh.read()
        assert 'nickname;include;id;status' in content, content
        assert 'a;true;1;' in content, content
        assert 'b;false;2;blocked' in content, content
        assert os.path.exists(p + '.bak') is False  # первое сохранение без .bak
        rows2 = [{'email': 'c@example.com', 'include': True, 'uid': '3', 'status': ''}]
        mv.write_users_csv(p, rows2, domain='example.com')
        assert os.path.exists(p + '.bak')  # второе сохранение создаёт .bak
        # старый 2-колоночный формат читается
        p2 = os.path.join(tmp, 'old.csv')
        with open(p2, 'w', encoding='utf-8-sig') as fh:
            fh.write('login;include\nu.one@example.com;true\nu.two@example.com;false\n')
        rows3 = mv.read_users_csv(p2)
        assert rows3[0]['email'] == 'u.one@example.com' and rows3[0]['include']
        assert rows3[1]['include'] is False
        assert rows3[0]['uid'] == '' and rows3[0]['status'] == ''
        # nickname-колонка с доменом-заглушкой
        rows4 = mv.read_users_csv(p, domain='example.com')
        assert [r['email'] for r in rows4] == ['c@example.com']
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print('OK test_stage5_csv_roundtrip')


def test_stage5_refresh_dry_and_report():
    tmp = tempfile.mkdtemp()
    try:
        ufile = os.path.join(tmp, 'users.csv')
        items = [_mk_user(0), _mk_user(1, is_enabled=False),
                 _mk_user(2, is_dismissed=True)]
        handler, _ = _users_urlopen_mock(items)
        saved_uo = mv.urllib.request.urlopen
        mv.urllib.request.urlopen = handler
        try:
            cfg = {'Y360_ORG_ID': '123', 'Y360_API_TOKEN': 'tok'}
            rep = mv.refresh_users(cfg, ufile, lambda m: None, dry=True)
            assert rep is not None and rep.get('dry') is True, rep
            # CSV не создан
            assert not os.path.isfile(ufile)
            lines = mv.report_users_refresh(rep)
            joined = '\n'.join(lines)
            assert 'API total=3' in joined, joined
            # CSV ещё нет — все три добавлены как новые
            assert 'added 3' in joined and 'blocked: 1' in joined, joined
            assert 'dismissed: 1' in joined
            assert 'dry-run' in joined
            # реальный прогон пишет CSV
            rep2 = mv.refresh_users(cfg, ufile, lambda m: None, dry=False)
            assert rep2 is not None and rep2.get('written') == 3, rep2
            assert os.path.isfile(ufile)
            rows = mv.read_users_csv(ufile)
            st = {r['email']: r['status'] for r in rows}
            assert st == {'user0@example.com': '',
                          'user1@example.com': 'blocked',
                          'user2@example.com': 'dismissed'}, st
        finally:
            mv.urllib.request.urlopen = saved_uo
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print('OK test_stage5_refresh_dry_and_report')


def test_stage5_refresh_failure_keeps_csv():
    tmp = tempfile.mkdtemp()
    try:
        ufile = os.path.join(tmp, 'users.csv')
        with open(ufile, 'w', encoding='utf-8-sig') as fh:
            fh.write('nickname;include;id;status\nold@x.com;true;9;\n')
        saved_fetch = mv.api_fetch_users_v2
        logs = []
        # сбой сети — CSV не заменяется
        def failing(*a, **kw):
            raise RuntimeError('API 360 HTTP 500')
        mv.api_fetch_users_v2 = failing
        try:
            rep = mv.refresh_users({'Y360_ORG_ID': '1', 'Y360_API_TOKEN': 't'},
                                   ufile, logs.append)
            assert rep is None, rep
            with open(ufile, encoding='utf-8-sig') as fh:
                assert 'old@x.com' in fh.read()
            assert any('ERROR' in l for l in logs), logs
            # неполный ответ — CSV не заменяется
            mv.api_fetch_users_v2 = lambda *a, **kw: (
                {'n@x.com': {'id': '1', 'blocked': False, 'dismissed': False}},
                50, False, [])
            logs2 = []
            rep2 = mv.refresh_users({'Y360_ORG_ID': '1', 'Y360_API_TOKEN': 't'},
                                    ufile, logs2.append)
            assert rep2 is None, rep2
            with open(ufile, encoding='utf-8-sig') as fh:
                assert 'old@x.com' in fh.read()
            assert any('incomplete' in l for l in logs2), logs2
        finally:
            mv.api_fetch_users_v2 = saved_fetch
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print('OK test_stage5_refresh_failure_keeps_csv')


def test_stage5_cli_refresh_users():
    tmp = tempfile.mkdtemp()
    try:
        ufile = os.path.join(tmp, 'users.csv')
        env = os.path.join(tmp, 'test.env')
        with open(env, 'w', encoding='utf-8') as fh:
            fh.write('BACKUP_DIR=%s\n' % tmp)
            fh.write('LOG_FILE=%s\n' % os.path.join(tmp, 'run.log'))
            fh.write('Y360_ORG_ID=123\nY360_API_TOKEN=tok\n')
        # CLI без сети: нет реквизитов — понятная ошибка, rc=2
        env2 = os.path.join(tmp, 'noauth.env')
        with open(env2, 'w', encoding='utf-8') as fh:
            fh.write('BACKUP_DIR=%s\n' % tmp)
            fh.write('LOG_FILE=%s\n' % os.path.join(tmp, 'run.log'))
        r = subprocess.run(
            [sys.executable, 'y360_mail_vault.py', '--refresh-users',
             '--env', env2, '--users-file', ufile],
            capture_output=True, text=True, timeout=60)
        assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
        assert 'Y360_ORG_ID' in r.stdout and 'Y360_API_TOKEN' in r.stdout, r.stdout
        # CLI в-процессе с подменой urlopen: dry-run не пишет, обычный пишет
        items = [_mk_user(0), _mk_user(1)]
        handler, _ = _users_urlopen_mock(items)
        saved_uo = mv.urllib.request.urlopen
        saved_argv = sys.argv
        mv.urllib.request.urlopen = handler
        try:
            sys.argv = ['y360_mail_vault.py', '--refresh-users', '--dry-run',
                        '--env', env, '--users-file', ufile]
            rc = mv.main()
            assert rc == 0, rc
            assert not os.path.isfile(ufile)
            sys.argv = ['y360_mail_vault.py', '--refresh-users',
                        '--env', env, '--users-file', ufile]
            rc = mv.main()
            assert rc == 0, rc
            assert os.path.isfile(ufile)
            rows = mv.read_users_csv(ufile)
            assert len(rows) == 2 and rows[0]['email'] == 'user0@example.com'
        finally:
            mv.urllib.request.urlopen = saved_uo
            sys.argv = saved_argv
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print('OK test_stage5_cli_refresh_users')


def test_stage5_auto_refresh_gate():
    # USERS_AUTO_REFRESH: CSV свежий и младше окна — обновление не вызывается
    tmp = tempfile.mkdtemp()
    try:
        ufile = os.path.join(tmp, 'users.csv')
        with open(ufile, 'w', encoding='utf-8-sig') as fh:
            fh.write('nickname;include;id;status\nold@x.com;true;9;\n')
        called = []

        def fake_refresh(cfg, f, log, dry=False):
            called.append(f)
            return None

        saved = mv.refresh_users
        mv.refresh_users = fake_refresh
        try:
            saved_argv = sys.argv
            env = os.path.join(tmp, 'test.env')
            with open(env, 'w', encoding='utf-8') as fh:
                fh.write('BACKUP_DIR=%s\n' % tmp)
                fh.write('LOG_FILE=%s\n' % os.path.join(tmp, 'run.log'))
                fh.write('USERS_AUTO_REFRESH=1\nUSERS_REFRESH_H=24\n')
            sys.argv = ['y360_mail_vault.py', '--list', '--env', env,
                        '--users-file', ufile]
            try:
                rc = mv.main()
                assert rc == 0, rc
                assert called == [], called  # CSV свежий — refresh не звался
                # старый CSV — обновление вызывается
                os.utime(ufile, (time.time() - 48 * 3600, time.time() - 48 * 3600))
                rc = mv.main()
                assert rc == 0, rc
                assert called == [ufile], called
            finally:
                sys.argv = saved_argv
        finally:
            mv.refresh_users = saved
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print('OK test_stage5_auto_refresh_gate')



# ================================================================== #
# Этап 5.1 (v1.35.1): регрессионные тесты                           #
# ================================================================== #

class _RawResp(object):
    def __init__(self, data):
        self._b = data if isinstance(data, bytes) else data.encode('utf-8')
    def read(self):
        return self._b
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


def _page_seq(seq):
    """handler urlopen: seq — список ответов (dict | bytes | Exception),
    последний повторяется."""
    state = {'n': 0}

    def handler(req, timeout=60):
        i = state['n']
        state['n'] += 1
        item = seq[min(i, len(seq) - 1)]
        if isinstance(item, Exception):
            raise item
        if isinstance(item, (bytes, str)):
            return _RawResp(item)
        return _Resp(item)
    return handler, state


def _mbox_add(path, raw, uid=None, uv=None, headers=True):
    mb = mailbox.mbox(path)
    try:
        mb.add(mbox_message(raw, '', '', folder_label='INBOX',
                            add_header=headers, uid=uid, uidvalidity=uv))
    finally:
        mb.close()


def test_stage51_1_journal_probe():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        open(p, 'wb').close()
        assert mv.journal_probe(p) == ('none', None), mv.journal_probe(p)
        mv.write_journal(p, {'file': 'INBOX.mbox', 'offset': 5,
                             'uidvalidity': '777', 'uids': [1], 'seq': 1})
        st, data = mv.journal_probe(p)
        assert st == 'ok' and isinstance(data, dict) and data['offset'] == 5, (st, data)
        # не-словарь JSON — corrupt (null — валидный JSON, но не словарь)
        with open(mv.journal_path(p), 'w', encoding='utf-8') as fh:
            fh.write('null')
        assert mv.journal_probe(p) == ('corrupt', None), mv.journal_probe(p)
        with open(mv.journal_path(p), 'w', encoding='utf-8') as fh:
            fh.write('{broken')
        assert mv.journal_probe(p) == ('corrupt', None), mv.journal_probe(p)
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage51_1_journal_probe')


def test_stage51_2_journal_recover_corrupt_blocks():
    log = lambda s: None
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        _mbox_add(p, b'From: a@x\r\n\r\nbody\r\n')
        size0 = os.path.getsize(p)
        fs = {'uidvalidity': '777', 'size': size0, 'seq': 2}
        with open(mv.journal_path(p), 'w', encoding='utf-8') as fh:
            fh.write('{broken')
        blocks = []
        real = mv.journal_recover(p, fs, '777', log, None, 'u@example.com',
                                  'INBOX', block=blocks)
        assert real == size0 and len(blocks) == 1, (real, blocks)
        assert 'corrupt' in blocks[0].lower(), blocks
        # журнал сохранён — ручной разбор, не молчаливое удаление
        assert os.path.isfile(mv.journal_path(p))
        assert os.path.getsize(p) == size0
        # dry тоже репортит блок
        with open(mv.journal_path(p), 'w', encoding='utf-8') as fh:
            fh.write('[')
        blocks2 = []
        mv.journal_recover(p, fs, '777', log, None, 'u@example.com',
                           'INBOX', block=blocks2, dry=True)
        assert len(blocks2) == 1 and os.path.isfile(mv.journal_path(p))
        # block=None — блок только в логе, файл не тронут
        with open(mv.journal_path(p), 'w', encoding='utf-8') as fh:
            fh.write('!')
        real2 = mv.journal_recover(p, fs, '777', log, None, 'u@example.com', 'INBOX')
        assert real2 == size0 and os.path.getsize(p) == size0
        assert os.path.isfile(mv.journal_path(p))
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage51_2_journal_recover_corrupt_blocks')


def test_stage51_3_journal_recover_foreign_blocks():
    log = lambda s: None
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        _mbox_add(p, b'From: a@x\r\n\r\nbody\r\n')
        size0 = os.path.getsize(p)
        fs = {'uidvalidity': '777', 'size': size0, 'seq': 2}
        cases = [
            # чужой файл
            {'file': 'OTHER.mbox', 'offset': size0, 'uidvalidity': '777',
             'uids': [1], 'seq': 1},
            # чужой uidvalidity
            {'file': 'INBOX.mbox', 'offset': size0, 'uidvalidity': '555',
             'uids': [1], 'seq': 1},
            # offset вне файла
            {'file': 'INBOX.mbox', 'offset': size0 + 500, 'uidvalidity': '777',
             'uids': [1], 'seq': 1},
        ]
        for j in cases:
            mv.write_journal(p, j)
            blocks = []
            real = mv.journal_recover(p, fs, '777', log, None, 'u@example.com',
                                      'INBOX', block=blocks)
            assert len(blocks) == 1, (j, blocks)
            # журнал сохранён, файл не усечён
            assert os.path.isfile(mv.journal_path(p))
            assert os.path.getsize(p) == size0
            os.remove(mv.journal_path(p))
        # j_off не-число (offset=-1 после except) — тоже блок
        mv.write_journal(p, {'file': 'INBOX.mbox', 'offset': 'xx',
                             'uidvalidity': '777', 'uids': [1], 'seq': 1})
        blocks = []
        mv.journal_recover(p, fs, '777', log, None, 'u@example.com',
                           'INBOX', block=blocks)
        assert len(blocks) == 1 and os.path.isfile(mv.journal_path(p))
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage51_3_journal_recover_foreign_blocks')


def test_stage51_4_journal_recover_dry_no_touch():
    log = lambda s: None
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        _mbox_add(p, b'From: a@x\r\n\r\nbody\r\n')
        size0 = os.path.getsize(p)
        # неподтверждённый хвост: письмо uid=7, journal не закрыт (seq == j.seq)
        _mbox_add(p, b'From: b@x\r\n\r\nbody2\r\n', uid=7, uv='777')
        size1 = os.path.getsize(p)
        assert size1 > size0
        fs = {'uidvalidity': '777', 'size': size0, 'seq': 1}
        # 1) confirmed (seq вырос): журнал закрывается, хвост сохраняется;
        #    dry — журнал остаётся
        mv.write_journal(p, {'file': 'INBOX.mbox', 'offset': size0,
                             'uidvalidity': '777', 'uids': [7], 'seq': 1})
        fs_conf = dict(fs, seq=5)
        real = mv.journal_recover(p, fs_conf, '777', log, None, 'u@example.com',
                                  'INBOX', dry=True)
        assert real == size1 and os.path.isfile(mv.journal_path(p))
        assert os.path.getsize(p) == size1
        # без dry — журнал удалён, хвост подтверждён не усечён
        real = mv.journal_recover(p, fs_conf, '777', log, None, 'u@example.com',
                                  'INBOX')
        assert real == size1 and not os.path.exists(mv.journal_path(p))
        assert os.path.getsize(p) == size1
        # 2) unconfirmed: dry — ничего не усекается, репортит «would be»
        _mbox_add(p, b'From: c@x\r\n\r\nbody3\r\n', uid=8, uv='777')
        size2 = os.path.getsize(p)
        mv.write_journal(p, {'file': 'INBOX.mbox', 'offset': size1,
                             'uidvalidity': '777', 'uids': [8], 'seq': 9})
        fs_unc = dict(fs, seq=9)
        real = mv.journal_recover(p, fs_unc, '777', log, None, 'u@example.com',
                                  'INBOX', dry=True)
        assert real == size2 and os.path.getsize(p) == size2
        assert os.path.isfile(mv.journal_path(p))
        # без dry — усечение до offset + закрытие журнала
        real = mv.journal_recover(p, fs_unc, '777', log, None, 'u@example.com',
                                  'INBOX')
        assert real == size1 and os.path.getsize(p) == size1
        assert not os.path.exists(mv.journal_path(p))
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage51_4_journal_recover_dry_no_touch')


def test_stage51_5_rotate_generation_guards():
    log = lambda s: None
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        _mbox_add(p, b'From: a@x\r\n\r\nbody\r\n')
        fs = {'uidvalidity': '777', 'seq': 1}
        with open(mv.journal_path(p), 'w', encoding='utf-8') as fh:
            fh.write('nope{')
        dest, err = mv.rotate_generation(p, 'uv555', log, 'u@example.com',
                                         'INBOX', fstate=fs)
        assert dest is None and err and 'corrupt' in err.lower(), (dest, err)
        assert os.path.isfile(p) and os.path.isfile(mv.journal_path(p))
        # чужой uidvalidity
        mv.write_journal(p, {'file': 'INBOX.mbox',
                             'offset': os.path.getsize(p),
                             'uidvalidity': '555', 'uids': [1], 'seq': 0})
        dest, err = mv.rotate_generation(p, 'uv555', log, 'u@example.com',
                                         'INBOX', fstate=fs)
        assert dest is None and 'generation' in (err or '').lower() \
            and os.path.isfile(mv.journal_path(p))
        os.remove(mv.journal_path(p))
        # чужой файл
        mv.write_journal(p, {'file': 'OTHER.mbox',
                             'offset': os.path.getsize(p),
                             'uidvalidity': '777', 'uids': [1], 'seq': 0})
        dest, err = mv.rotate_generation(p, 'uv555', log, 'u@example.com',
                                         'INBOX', fstate=fs)
        assert dest is None and err and os.path.isfile(mv.journal_path(p))
        os.remove(mv.journal_path(p))
        # чистый журнал: rotate успешен, журнал закрыт после rename
        mv.write_journal(p, {'file': 'INBOX.mbox',
                             'offset': os.path.getsize(p),
                             'uidvalidity': '777', 'uids': [1], 'seq': 0})
        dest, err = mv.rotate_generation(p, 'uv777', log, 'u@example.com',
                                         'INBOX', fstate=fs)
        assert dest == os.path.join(tmp, 'INBOX.uv777.mbox') and err is None, (dest, err)
        assert not os.path.exists(mv.journal_path(p)) and not os.path.exists(p)
        os.remove(dest)
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage51_5_rotate_generation_guards')


def test_stage51_6_rotate_generation_confirmed_tail():
    log = lambda s: None
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        _mbox_add(p, b'From: a@x\r\n\r\nbody\r\n')
        size0 = os.path.getsize(p)
        _mbox_add(p, b'From: b@x\r\n\r\nbody2\r\n', uid=7, uv='777')
        size1 = os.path.getsize(p)
        # подтверждённый хвост: seq вырос — усечение запрещено
        mv.write_journal(p, {'file': 'INBOX.mbox', 'offset': size0,
                             'uidvalidity': '777', 'uids': [7], 'seq': 1})
        fs = {'uidvalidity': '777', 'seq': 5}
        dest, err = mv.rotate_generation(p, 'uv777', log, 'u@example.com',
                                         'INBOX', fstate=fs)
        assert dest and err is None, (dest, err)
        assert os.path.getsize(dest) == size1, os.path.getsize(dest)
        assert not os.path.exists(mv.journal_path(p))
        os.remove(dest)
        # неподтверждённый хвост: усечение до offset; dest занят -> суффикс
        p2 = os.path.join(tmp, 'SENT.mbox')
        _mbox_add(p2, b'From: a@x\r\n\r\nbody\r\n')
        s20 = os.path.getsize(p2)
        _mbox_add(p2, b'From: b@x\r\n\r\nbody2\r\n', uid=9, uv='777')
        s21 = os.path.getsize(p2)
        mv.write_journal(p2, {'file': 'SENT.mbox', 'offset': s20,
                              'uidvalidity': '777', 'uids': [9], 'seq': 3})
        fs2 = {'uidvalidity': '777', 'seq': 3}
        busy = os.path.join(tmp, 'SENT.uv777.mbox')
        shutil.copyfile(p2, busy)
        dest2, err2 = mv.rotate_generation(p2, 'uv777', log, 'u@example.com',
                                           'SENT', fstate=fs2)
        assert dest2 and dest2 != busy and err2 is None, (dest2, err2)
        assert '-uv777-' in os.path.basename(dest2) or \
            os.path.basename(dest2).startswith('SENT.uv777'), dest2
        assert os.path.getsize(dest2) == s20, (dest2, os.path.getsize(dest2))
        # исходник переименован в генерацию
        assert not os.path.exists(p2)
        assert not os.path.exists(mv.journal_path(p2))
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage51_6_rotate_generation_confirmed_tail')


def test_stage51_7_backup_folder_journal_block_early():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        open(p, 'wb').close()
        with open(mv.journal_path(p), 'w', encoding='utf-8') as fh:
            fh.write('zzz{')
        st = {'uidvalidity': '777'}
        res = run_folder(FakeConn(uids=5), 'INBOX', p, st, dict(CFG_S2))
        assert res['copied'] == 0 and res['error'] \
            and 'corrupt' in res['error'].lower(), res
        # журнал сохранён, mbox не тронут
        assert os.path.isfile(mv.journal_path(p))
        mb = mailbox.mbox(p)
        try:
            assert len(mb) == 0
        finally:
            mb.close()
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage51_7_backup_folder_journal_block_early')


def test_stage51_8_backup_folder_blocks_before_rotate():
    # corrupt журнал блокирует recreate/vchanged ДО rotate — прежний
    # архив не переименовывается в новую генерацию
    tmp = tempfile.mkdtemp()
    try:
        for mode in ('recreate', 'vchanged'):
            p = os.path.join(tmp, '%s.mbox' % mode)
            _mbox_add(p, b'From: a@x\r\n\r\nbody\r\n')
            with open(mv.journal_path(p), 'w', encoding='utf-8') as fh:
                fh.write('!!')
            st = {'uidvalidity': '777', 'size': os.path.getsize(p), 'seq': 1}
            conn = FakeConn(uids=2, uidvalidity='555'
                            if mode == 'vchanged' else '777')
            res = run_folder(conn, mode, p, st, dict(CFG_S2),
                             recreate=(mode == 'recreate'))
            assert res['copied'] == 0 and res['error'] \
                and 'corrupt' in res['error'].lower(), (mode, res)
            # ни одного переименования/создания новой генерации
            assert sorted(glob.glob(os.path.join(tmp, mode + '.*'))) == \
                [p, p + '.journal'], (mode, glob.glob(os.path.join(tmp, mode + '.*')))
            assert os.path.isfile(p) and os.path.isfile(mv.journal_path(p))
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage51_8_backup_folder_blocks_before_rotate')


def test_stage51_9_api_network_and_json():
    saved_uo, saved_sleep = mv.urllib.request.urlopen, mv.time.sleep
    try:
        # 1) сетевой сбой: 3 попытки, затем RuntimeError
        cnt = {'n': 0}

        def handler(req, timeout=60):
            cnt['n'] += 1
            raise mv.urllib.error.URLError('conn refused')
        mv.urllib.request.urlopen = handler
        mv.time.sleep = lambda s: None
        try:
            mv.api_fetch_users_v2('123', 'tok', limit=10)
            assert False, 'expected RuntimeError'
        except RuntimeError as e:
            assert 'network error' in str(e) and 'offset=0' in str(e), e
        assert cnt['n'] == 3, cnt['n']
        # 2) невалидный JSON
        handler2, st2 = _page_seq([b'{no json'])
        mv.urllib.request.urlopen = handler2
        try:
            mv.api_fetch_users_v2('123', 'tok', limit=10)
            assert False, 'expected RuntimeError'
        except RuntimeError as e:
            assert 'invalid JSON' in str(e) and 'offset=0' in str(e), e
        assert st2['n'] == 1, st2
    finally:
        mv.urllib.request.urlopen, mv.time.sleep = saved_uo, saved_sleep
    print('OK test_stage51_9_api_network_and_json')


def test_stage51_10_api_validation():
    saved_uo, saved_sleep = mv.urllib.request.urlopen, mv.time.sleep
    try:
        def check(seq, substr):
            handler, st = _page_seq(seq)
            mv.urllib.request.urlopen = handler
            mv.time.sleep = lambda s: None
            try:
                mv.api_fetch_users_v2('123', 'tok', limit=2)
                assert False, 'expected RuntimeError: %r' % substr
            except RuntimeError as e:
                assert substr in str(e), (substr, str(e))
        # обязательный total
        check([{'offset': 0, 'items': []}], 'missing integer total')
        # обязательный offset
        check([{'total': 5, 'items': []}], 'missing integer offset')
        # не-целые значения отклоняются так же
        check([{'total': '5', 'offset': 0, 'items': []}], 'missing integer total')
        # offset повторённой страницы
        check([{'total': 10, 'offset': 0, 'items': [_mk_user(1), _mk_user(2)]},
               {'total': 10, 'offset': 0, 'items': []}],
              'possible repeated page')
        # items не список
        check([{'total': 5, 'offset': 0, 'items': 'x'}],
              'response without items list')
        # total изменился между страницами
        check([{'total': 10, 'offset': 0, 'items': [_mk_user(1), _mk_user(2)]},
               {'total': 9, 'offset': 2, 'items': []}],
              'total changed between pages (9 != 10)')
    finally:
        mv.urllib.request.urlopen, mv.time.sleep = saved_uo, saved_sleep
    print('OK test_stage51_10_api_validation')


def test_stage51_11_api_duplicates_and_shortfall():
    saved_uo, saved_sleep = mv.urllib.request.urlopen, mv.time.sleep
    try:
        # дубликат id: данные недостоверны -> complete=False
        u = _mk_user(1)
        u_dup = dict(u)  # тот же id, другой email
        u_dup['email'] = 'twin@example.com'
        handler, _st = _page_seq([{'total': 2, 'offset': 0,
                                   'items': [u, u_dup]}])
        mv.urllib.request.urlopen = handler
        mv.time.sleep = lambda s: None
        users, total, complete, notes = mv.api_fetch_users_v2('123', 'tok', limit=2)
        assert total == 2 and complete is False, (total, complete)
        assert any('duplicate user id' in n for n in notes), notes
        # недобор raw_count < total
        handler, _st = _page_seq([
            {'total': 5, 'offset': 0, 'items': [_mk_user(1), _mk_user(2)]},
            {'total': 5, 'offset': 2, 'items': [_mk_user(3)]}])
        mv.urllib.request.urlopen = handler
        users, total, complete, notes = mv.api_fetch_users_v2('123', 'tok', limit=2)
        assert total == 5 and complete is False and len(users) == 3, (total, complete, len(users))
        assert any('raw entries 3 < total 5' in n for n in notes), notes
        # полный набор: complete=True
        handler, _st = _page_seq([
            {'total': 3, 'offset': 0, 'items': [_mk_user(1), _mk_user(2)]},
            {'total': 3, 'offset': 2, 'items': [_mk_user(3)]}])
        mv.urllib.request.urlopen = handler
        users, total, complete, notes = mv.api_fetch_users_v2('123', 'tok', limit=2)
        assert total == 3 and complete is True and len(users) == 3, (total, complete, len(users))
    finally:
        mv.urllib.request.urlopen, mv.time.sleep = saved_uo, saved_sleep
    print('OK test_stage51_11_api_duplicates_and_shortfall')


def test_stage51_12_dedup_mailboxes():
    log = lambda s: None
    errlog = ListErrors()
    rows = [
        {'email': 'a@example.org', 'include': True, 'uid': '101', 'status': ''},
        {'email': 'a@example.org', 'include': True, 'uid': '101', 'status': ''},
        {'email': 'B@EXAMPLE.ORG', 'include': True, 'uid': '102', 'status': ''},
        {'email': 'b@example.org', 'include': True, 'uid': '103', 'status': ''},
        {'email': 'c@example.org', 'include': False, 'uid': '', 'status': ''},
        {'email': 'c@example.org', 'include': True, 'uid': '', 'status': ''},
        {'email': 'd@example.org', 'include': False, 'uid': '104', 'status': ''},
    ]
    mailboxes, uid_by_email, conflicts = mv.dedup_mailboxes(rows, log, errlog)
    # точные дубли схлопываются; конфликтные ящики исключены; исключённые
    # не попадают в бэкап
    assert mailboxes == ['a@example.org'], mailboxes
    assert uid_by_email == {'a@example.org': '101'}, uid_by_email
    assert conflicts == ['b@example.org', 'c@example.org'], conflicts
    joined = ' | '.join(r[4] for r in errlog.items)
    assert 'list-conflict' in joined and 'b@example.org' in joined \
        and 'c@example.org' in joined, errlog.items
    # пустые rows — пустой результат без конфликтов
    assert mv.dedup_mailboxes([], log, errlog) == ([], {}, [])
    print('OK test_stage51_12_dedup_mailboxes')


def test_stage51_13_owner_id_mismatch():
    tmp = tempfile.mkdtemp()
    saved_conn = mv.connect_yandex
    try:
        conn = FakeConn(uids=1)
        conn.list = lambda *a, **k: ('OK', [b'(\\HasNoChildren) "/" INBOX'])
        mv.connect_yandex = lambda tm, login, cfg: conn
        out_root = os.path.join(tmp, 'out')
        state_root = os.path.join(tmp, 'st')
        log = lambda s: None
        cfg = {'VAULT_FULL_RESCAN_H': '24', 'VAULT_MIN_FREE_GB': '0'}
        # state принадлежит другому uid -> blocked
        # owner_id хранится на верхнем уровне state (не внутри папки)
        mv.save_state(state_root, 'box@example.com',
                      {'owner_id': '999',
                       'INBOX': {'uidvalidity': '777', 'last_uid': 1,
                                 'size': 10, 'seq': 1}})
        status, rows = mv.backup_user('box@example.com', cfg, None,
                                      out_root, state_root, log,
                                      owner_uid='101')
        assert status == 'blocked', (status, rows)
        assert any('owner-id-mismatch' in (r[5] or '') for r in rows), rows
        assert mv.load_state(state_root, 'box@example.com').get('owner_id') \
            == '999'
        # пустой owner в state — присваивается из списка
        # v1.39: checkpoint требует реального mbox (иначе integrity-блокировка)
        os.makedirs(os.path.join(out_root, 'box@example.com'), exist_ok=True)
        _mbox_add(os.path.join(out_root, 'box@example.com', 'INBOX.mbox'),
                  b'From: a@x\r\n\r\nbody\r\n', uid=1, uv='777')
        mbp = os.path.join(out_root, 'box@example.com', 'INBOX.mbox')
        mv.save_state(state_root, 'box@example.com',
                      {'owner_id': '',
                       'INBOX': {'uidvalidity': '777', 'last_uid': 1,
                                 'size': os.path.getsize(mbp), 'seq': 1}})
        status2, rows2 = mv.backup_user('box@example.com', cfg, None,
                                        out_root, state_root, log,
                                        owner_uid='101')
        assert status2 in ('ok', 'partial'), (status2, rows2)
        st3 = mv.load_state(state_root, 'box@example.com')
        # owner_id на верхнем уровне state, не внутри папки
        assert st3.get('owner_id') == '101', st3.get('owner_id')
    finally:
        mv.connect_yandex = saved_conn
        shutil.rmtree(tmp)
    print('OK test_stage51_13_owner_id_mismatch')


def test_stage51_14_read_mbox_uids_info():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        _mbox_add(p, b'From: a@x\r\n\r\nbody\r\n', uid=1, uv='777')
        # legacy: письмо без заголовков (старая версия архива)
        _mbox_add(p, b'From: b@x\r\n\r\nbody\r\n')
        # чужой uv — из сверки исключается
        _mbox_add(p, b'From: c@x\r\n\r\nbody\r\n', uid=2, uv='555')
        # дубль uid=1 (ambiguous)
        _mbox_add(p, b'From: d@x\r\n\r\nbody\r\n', uid=1, uv='777')
        uids, legacy, mism, amb = mv.read_mbox_uids_info(p, uv='777')
        assert uids == {1} and legacy == 1 and mism == 1 and amb == 1, \
            (uids, legacy, mism, amb)
        # без uv все заголовки валидны
        uids, legacy, mism, amb = mv.read_mbox_uids_info(p)
        assert uids == {1, 2} and legacy == 1 and mism == 0 and amb == 1, \
            (uids, legacy, mism, amb)
        assert mv.read_mbox_uids(p) == uids
        # файл без единого заголовка: uids=None
        p2 = os.path.join(tmp, 'LEGACY.mbox')
        _mbox_add(p2, b'From: a@x\r\n\r\nbody\r\n', headers=False)
        uids, legacy, mism, amb = mv.read_mbox_uids_info(p2, uv='777')
        assert uids is None and legacy == 1 and mism == 0 and amb == 0, \
            (uids, legacy, mism, amb)
        # отсутствующий файл: не исключение, (None, 0, 0, 0);
        # caller в backup_folder проверяет os.path.exists до вызова
        uids, legacy, mism, amb = mv.read_mbox_uids_info(
            os.path.join(tmp, 'NOPE.mbox'))
        assert uids is None and legacy == 0 and mism == 0 and amb == 0, \
            (uids, legacy, mism, amb)
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage51_14_read_mbox_uids_info')


def test_stage51_15_mixed_archive_full():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        # архив: legacy-письмо (без заголовков) + письмо с заголовками uid=1
        _mbox_add(p, b'From: old@x\r\n\r\nlegacy\r\n', headers=False)
        _mbox_add(p, b'From: a@x\r\n\r\nbody\r\n', uid=1, uv='777')
        st = {'uidvalidity': '777', 'last_uid': 5, 'size': os.path.getsize(p),
              'seq': 1, 'count': 1}
        errlog = ListErrors()
        lines = []
        res = run_folder(FakeConn(uids=7, uidvalidity='777'), 'INBOX', p, st,
                         dict(CFG_S2), full=True, errlog=errlog,
                         log=lambda s: lines.append(s))
        # todo = u>5 and u not in have={1} -> 6,7
        assert res['copied'] == 2 and res['error'] is None, res
        assert st.get('legacy_without_uid') == 1, st
        assert st.get('reconcile_partial') is True, st
        assert any('mixed-archive' in (r[4] or '') for r in errlog.items), \
            errlog.items
        assert any('mixed archive' in s for s in lines), lines[-3:]
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage51_15_mixed_archive_full')


def test_stage51_16_skipped_requeue_full():
    # сервер отдаёт uids 1..2: uid 2 (same-uv skipped) докачивается,
    # uid 3 (чужая генерация, отсутствует на сервере) остаётся пропущенным
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        _mbox_add(p, b'From: a@x\r\n\r\nbody\r\n', uid=1, uv='777')
        st = {'uidvalidity': '777', 'last_uid': 4, 'size': os.path.getsize(p),
              'seq': 2, 'count': 1,
              'skipped_uids': {
                  '2': {'attempts': 5, 'ts': '2026-01-01 00:00:00',
                        'uidvalidity': '777'},
                  '3': {'attempts': 5, 'ts': '2026-01-01 00:00:00',
                        'uidvalidity': '999'}}}
        res = run_folder(FakeConn(uids=2, uidvalidity='777'), 'INBOX', p, st,
                         dict(CFG_S2), full=True)
        assert res['copied'] == 1, res  # только uid 2
        sk = st.get('skipped_uids') or {}
        # '2' вычищен после успешной записи; '3' остаётся на учёте
        assert '2' not in sk and '3' in sk, sk
        assert res['incomplete'] is True, res  # '3' окончательно пропущен
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage51_16_skipped_requeue_full')


def test_stage51_17_mbox_message_header_dedup():
    raw = (b'From: a@x\r\nX-Y360-UID: 999\r\nX-Y360-Folder: OLD\r\n'
           b'X-Y360-UIDVALIDITY: 555\r\nX-Y360-Internaldate: junk\r\n'
           b'\r\nbody\r\n')
    msg = mbox_message(raw, '\\Seen', '05-Jan-2023 10:00:00 +0300',
                       folder_label='INBOX', uid=5, uidvalidity='777')
    assert msg.get_all('X-Y360-UID') == ['5'], msg.get_all('X-Y360-UID')
    assert len(msg.get_all('X-Y360-Folder', [])) == 1, msg.get_all('X-Y360-Folder')
    assert msg.get_all('X-Y360-UIDVALIDITY') == ['777'], \
        msg.get_all('X-Y360-UIDVALIDITY')
    assert len(msg.get_all('X-Y360-Internaldate', [])) == 1
    # без add_header служебные заголовки не добавляются вовсе
    msg2 = mbox_message(raw, '', '', folder_label=None, add_header=False)
    assert msg2.get('X-Y360-UID') == '999'  # сырой заголовок сохранён
    print('OK test_stage51_17_mbox_message_header_dedup')


def test_stage51_18_registries_and_incomplete():
    tmp = tempfile.mkdtemp()
    try:
        # 1) load_placement_ex: оба файла битые -> corrupt
        sr = tempfile.mkdtemp()
        with open(os.path.join(sr, 'placement.json'), 'w') as fh:
            fh.write('bad{')
        data, corrupt = mv.load_placement_ex(sr)
        assert corrupt is True and data == {}, (data, corrupt)
        # валидный файл — не corrupt
        mv.save_placement(sr, {'a@example.com': 'D1'})
        data, corrupt = mv.load_placement_ex(sr)
        assert corrupt is False and data == {'a@example.com': 'D1'}, \
            (data, corrupt)
        # файлов нет — не corrupt
        data, corrupt = mv.load_placement_ex(tempfile.mkdtemp())
        assert corrupt is False and data == {}, (data, corrupt)
        shutil.rmtree(sr)
        # 2) save_paths создаёт каталог STATE_DIR при записи
        sr2 = os.path.join(tmp, 'state', 'sub')
        mv.save_paths(sr2, 'u@example.com', {'INBOX': 'INBOX.mbox'})
        assert os.path.isfile(os.path.join(sr2, 'u_example.com.paths.json')), \
            os.listdir(sr2)
        # 3) incomplete при пустом todo: skipped_uids не обнулен -> папка
        #    не «успешна» (v1.35.1)
        p = os.path.join(tmp, 'INBOX.mbox')
        _mbox_add(p, b'From: a@x\r\n\r\nbody\r\n', uid=1, uv='777')
        _mbox_add(p, b'From: b@x\r\n\r\nbody\r\n', uid=2, uv='777')
        st = {'uidvalidity': '777', 'last_uid': 2, 'size': os.path.getsize(p),
              'seq': 2, 'count': 2,
              'skipped_uids': {'2': {'attempts': 5, 'ts': 'x',
                                     'uidvalidity': '777'}}}
        res = run_folder(FakeConn(uids=2, uidvalidity='777'), 'INBOX', p, st,
                         dict(CFG_S2), full=True)
        assert res['copied'] == 0 and res['error'] is None, res
        assert res.get('incomplete') is True, res
    finally:
        shutil.rmtree(tmp)
    print('OK test_stage51_18_registries_and_incomplete')



# ================================================================== #
# Этап 6 (v1.36): статусы, CSV-отчёт, сводка, логирование, dry-run  #
# ================================================================== #

def test_stage6_folder_status_codes():
    # v1.36: стабильные машиночитаемые коды статуса папки
    assert mv.folder_status({'copied': 2, 'error': None}) == 'ok'
    assert mv.folder_status({'copied': 0, 'error': 'disk full'}) == 'error'
    assert mv.folder_status(
        {'copied': 1, 'error': 'interrupted by user'}) == 'interrupted'
    assert mv.folder_status(
        {'copied': 0, 'error': None, 'incomplete': True}) == 'incomplete'
    assert mv.folder_status(
        {'copied': 0, 'error': None, 'skipped': True}) == 'skipped'
    assert set(mv.STATUS_CODES) == set(mv.STATUS_LABELS), mv.STATUS_CODES
    for code in mv.STATUS_CODES:
        assert mv.STATUS_LABELS[code]
    print('OK test_stage6_folder_status_codes')


import csv


def _fk(uids=2, **kw):
    conn = FakeConn(uids, **kw)
    conn.list = lambda *a, **k: ('OK', [b'(\\HasNoChildren) "/" INBOX'])
    return conn


def test_stage6_backup_user_status_codes():
    # ok / incomplete / error; interrupted — через prog, выставляющий stop
    import threading
    tmp = tempfile.mkdtemp()
    saved = mv.connect_yandex
    try:
        conn = _fk(2)
        mv.connect_yandex = lambda tm, login, cfg: conn
        log = lambda s_: None
        out = os.path.join(tmp, 'out')
        st = os.path.join(tmp, 'st')
        # ok
        status, rows = mv.backup_user('a@x.com', {'VAULT_FULL_RESCAN_H': '24'},
                                      None, out, st, log)
        assert status == 'ok', (status, rows)
        assert rows[0][6] == 'ok' and rows[0][7] == '', rows[0]
        assert rows[0][8] == 0 and rows[0][9] == 0, rows[0]
        assert rows[0][13].endswith('INBOX.mbox'), rows[0]
        # incomplete: сбойное письмо остаётся в очереди (без ошибок записи)
        out2 = os.path.join(tmp, 'out2')
        conn2 = FlakyConn(uids=6, fail_uids=(2,))
        conn2.list = conn.list
        mv.connect_yandex = lambda tm, login, cfg: conn2
        st2, rows2 = mv.backup_user('b@x.com',
                                    {'VAULT_FULL_RESCAN_H': '24',
                                     'BATCH_RETRIES': '1', 'RECONNECT_DELAY': '0',
                                     'VAULT_FAIL_ATT': '2',
                                     'FETCH_CHUNK': '1'},
                                    None, out2, st, log)
        assert st2 in ('incomplete', 'partial'), st2
        assert any(r[6] in ('incomplete', 'error') for r in rows2), rows2
        assert any(r[8] > 0 or r[9] > 0 for r in rows2), rows2
        # error: обе папки падают при select, скопировано 0
        out3 = os.path.join(tmp, 'out3')
        conn3 = ListConn(uids=3, fail_folders=('INBOX', 'Archive'))
        mv.connect_yandex = lambda tm, login, cfg: conn3
        status3, rows3 = mv.backup_user(
            'c@x.com', {'BATCH_RETRIES': '1', 'RECONNECT_DELAY': '0'},
            None, out3, st, log)
        assert status3 == 'error', (status3, rows3)
        assert all(r[6] == 'error' for r in rows3), rows3
        # interrupted: prog выставляет stop после первой папки
        out4 = os.path.join(tmp, 'out4')
        conn4 = _fk(2)
        mv.connect_yandex = lambda tm, login, cfg: conn4
        ev = threading.Event()
        def prog(login_, folder_, done_, total_, nbytes_, rate_, final=False,
                 status=''):
            if final:
                ev.set()
        status4, rows4 = mv.backup_user('d@x.com',
                                        {'VAULT_FULL_RESCAN_H': '24',
                                         'VAULT_MIN_FREE_GB': '0'},
                                        None, out4, st, log,
                                        prog=prog, stop=ev)
        assert status4 == 'interrupted', (status4, rows4)
    finally:
        mv.connect_yandex = saved
        shutil.rmtree(tmp, ignore_errors=True)
    print('OK test_stage6_backup_user_status_codes')


def _stage6_main_env(tmp, extra=''):
    env = os.path.join(tmp, 'test.env')
    logs = os.path.join(tmp, 'logs')
    os.makedirs(logs, exist_ok=True)
    with open(env, 'w', encoding='utf-8') as fh:
        fh.write('BACKUP_DIR=%s\n' % os.path.join(tmp, 'out'))
        fh.write('LOG_FILE=%s\n' % os.path.join(logs, 'run.log'))
        fh.write('STATE_DIR=%s\n' % os.path.join(tmp, 'state'))
        fh.write('VAULT_THREADS=1\nUSER_DELAY_MS=0\nVAULT_MIN_FREE_GB=0\n')
        if extra:
            fh.write(extra)
    return env, logs


def test_stage6_report_csv_and_summary():
    # v1.36: CSV-отчёт с фиксированной структурой 15 полей + сводка прогона
    tmp = tempfile.mkdtemp()
    saved_cy = mv.connect_yandex
    saved_argv = sys.argv
    try:
        conn = FakeConn(uids=2)
        mv.connect_yandex = lambda tm, login, cfg: _fk(2)
        env, logs = _stage6_main_env(tmp)
        sys.argv = ['y360_mail_vault.py', '--only', 'u@example.com',
                    '--env', env]
        rc = mv.main()
        assert rc == 0, rc
        reports = glob.glob(os.path.join(tmp, 'out', 'vault_report_*.csv'))
        assert len(reports) == 1, reports
        with open(reports[0], encoding='utf-8-sig') as fh:
            lines = list(csv.reader(fh, delimiter=';'))
        header = lines[0]
        assert header == ['run', 'login', 'employee_id', 'folder', 'status',
                          'folder_total', 'copied', 'retried', 'queued_uids',
                          'skipped_uids', 'data_mb', 'duration_s',
                          'last_success', 'storage', 'error'], header
        assert len(lines) == 2, lines  # заголовок + 1 строка папки
        row = lines[1]
        assert len(row) == 15, row
        assert row[1] == 'u@example.com' and row[3] == 'INBOX', row
        assert row[4] == 'ok' and row[5] == '2' and row[6] == '2', row
        assert row[10].replace('.', '').isdigit(), row  # data_mb
        assert row[11].replace('.', '').isdigit(), row  # duration_s
        assert 'INBOX.mbox' in row[13], row
        assert row[14] == '', row
        # сводка в журнале
        with open(os.path.join(logs, 'run.log'), encoding='utf-8-sig') as fh:
            logtext = fh.read()
        assert '==== Summary ====' in logtext, logtext
        assert 'STATUS ok=1' in logtext and 'total=1' in logtext, logtext
        assert 'Успешно 1' in logtext, logtext
        assert 'Свободное место' in logtext, logtext
        assert 'В очереди повторной обработки' in logtext, logtext
    finally:
        mv.connect_yandex = saved_cy
        sys.argv = saved_argv
        shutil.rmtree(tmp, ignore_errors=True)
    print('OK test_stage6_report_csv_and_summary')


def test_stage6_exit_codes_storage_and_config():
    # v1.36: 5 — все ящики пропущены (нет места/том недоступен);
    # 1 — ошибка конфигурации (пустой список)
    tmp = tempfile.mkdtemp()
    saved_cy = mv.connect_yandex
    saved_dfb = mv.disk_free_bytes
    saved_argv = sys.argv
    try:
        mv.connect_yandex = lambda tm, login, cfg: _fk(2)
        mv.disk_free_bytes = lambda p: 0
        env, logs = _stage6_main_env(tmp, 'VAULT_MIN_FREE_GB=100\n')
        sys.argv = ['y360_mail_vault.py', '--only', 'a@x.com,b@x.com',
                    '--env', env]
        rc = mv.main()
        assert rc == 5, rc
        reports = glob.glob(os.path.join(tmp, 'out', 'vault_report_*.csv'))
        assert len(reports) == 1, reports
        with open(reports[0], encoding='utf-8-sig') as fh:
            lines = list(csv.reader(fh, delimiter=';'))
        assert len(lines) == 3, lines  # заголовок + 2 пропущенных ящика
        assert all(r[4] == 'skipped' and r[3] == '-' for r in lines[1:]), lines
        assert all(r[1] in ('a@x.com', 'b@x.com') for r in lines[1:]), lines
        # пустой список (все include=false) — конфигурация -> 1
        ufile = os.path.join(tmp, 'users.csv')
        with open(ufile, 'w', encoding='utf-8-sig') as fh:
            fh.write('nickname;include\nu@x.com;false\n')
        env2, _ = _stage6_main_env(tmp)
        sys.argv = ['y360_mail_vault.py', '--env', env2,
                    '--users-file', ufile]
        rc2 = mv.main()
        assert rc2 == 1, rc2
    finally:
        mv.connect_yandex = saved_cy
        mv.disk_free_bytes = saved_dfb
        sys.argv = saved_argv
        shutil.rmtree(tmp, ignore_errors=True)
    print('OK test_stage6_exit_codes_storage_and_config')


def test_stage6_log_rotation_and_debug():
    # v1.36: RotatingFileHandler + DEBUG-режим
    import logging.handlers
    tmp = tempfile.mkdtemp()
    try:
        f1 = os.path.join(tmp, 'info.log')
        log1 = mv.make_logger(f1, level='INFO', max_mb=1, backups=2)
        mv.log_debug('debug detail line')
        with open(f1, encoding='utf-8-sig') as fh:
            assert 'DEBUG' not in fh.read()
        f2 = os.path.join(tmp, 'debug.log')
        log2 = mv.make_logger(f2, level='DEBUG', max_mb=0.01, backups=3)
        log2('info line')
        mv.log_debug('debug detail line')
        with open(f2, encoding='utf-8-sig') as fh:
            content = fh.read()
        assert 'debug detail line' in content and '[DEBUG]' in content, content
        logger = logging.getLogger('y360_mail_vault')
        handlers = [h for h in logger.handlers
                    if isinstance(h, logging.handlers.RotatingFileHandler)]
        assert len(handlers) == 1, logger.handlers
        # ротация: превышение ~10 КБ порождает .1
        for i in range(400):
            log2('x' * 30)
        assert os.path.exists(f2 + '.1'), os.listdir(tmp)
    finally:
        logging.getLogger('y360_mail_vault').handlers = []
        shutil.rmtree(tmp, ignore_errors=True)
    print('OK test_stage6_log_rotation_and_debug')


def test_stage6_dry_run_no_changes():
    # v1.36: --dry-run не меняет mbox/state/реестры/CSV, пишет отдельный журнал
    tmp = tempfile.mkdtemp()
    saved_cy = mv.connect_yandex
    saved_argv = sys.argv
    try:
        conn = FakeConn(uids=5)
        mv.connect_yandex = lambda tm, login, cfg: _fk(5)
        env, logs = _stage6_main_env(tmp)
        sys.argv = ['y360_mail_vault.py', '--only', 'u@example.com',
                    '--env', env, '--dry-run']
        rc = mv.main()
        assert rc == 0, rc
        out = os.path.join(tmp, 'out')
        mboxes = glob.glob(os.path.join(out, '**', '*.mbox'), recursive=True)
        assert not mboxes, mboxes
        state = os.path.join(tmp, 'state')
        assert not glob.glob(os.path.join(state, '*.json')), os.listdir(state)
        assert not os.path.exists(os.path.join(state, 'placement.json'))
        assert not os.path.exists(os.path.join(out, 'vault_errors.csv'))
        assert not glob.glob(os.path.join(out, 'vault_report_*.csv'))
        # отдельный dry-run журнал вместо run.log
        assert not os.path.exists(os.path.join(logs, 'run.log'))
        dry_logs = glob.glob(os.path.join(logs, 'vault_dry_run_*.log'))
        assert len(dry_logs) == 1, dry_logs
        with open(dry_logs[0], encoding='utf-8-sig') as fh:
            dl = fh.read()
        assert 'dry-run' in dl and '==== Summary ====' in dl, dl
    finally:
        mv.connect_yandex = saved_cy
        sys.argv = saved_argv
        shutil.rmtree(tmp, ignore_errors=True)
    print('OK test_stage6_dry_run_no_changes')


def test_stage6_dry_run_full_no_last_full():
    # v1.36: --full --dry-run не ставит last_full и не сохраняет checkpoint
    tmp = tempfile.mkdtemp()
    saved_cy = mv.connect_yandex
    try:
        conn = FakeConn(uids=9, uidvalidity='777')
        conn.list = lambda *a, **k: ('OK', [b'(\\HasNoChildren) "/" INBOX'])
        mv.connect_yandex = lambda tm, login, cfg: conn
        out = os.path.join(tmp, 'out')
        st = os.path.join(tmp, 'st')
        os.makedirs(st, exist_ok=True)
        mv.save_state(st, 'u@example.com',
                      {'INBOX': {'uidvalidity': '777', 'last_uid': 1,
                                 'size': 10, 'seq': 1}})
        before = open(mv.state_path_for(st, 'u@example.com'),
                         encoding='utf-8').read()
        status, rows = mv.backup_user(
            'u@example.com', {'VAULT_FULL_RESCAN_H': '0',
                              'VAULT_MIN_FREE_GB': '0'},
            None, out, st, lambda s_: None, full=True, dry=True)
        assert status in ('ok', 'incomplete'), (status, rows)
        after = open(mv.state_path_for(st, 'u@example.com'),
                        encoding='utf-8').read()
        assert before == after, (before, after)
        assert 'last_full' not in after, after
        assert not glob.glob(os.path.join(out, '**', '*.mbox'),
                             recursive=True)
    finally:
        mv.connect_yandex = saved_cy
        shutil.rmtree(tmp, ignore_errors=True)
    print('OK test_stage6_dry_run_full_no_last_full')


def test_stage6_scheduler_scripts():
    # v1.36: run_vault.bat передаёт exit code и выбирает py -3;
    # install_task.ps1 — настраиваемый лимит, запрет параллельных, SecureString
    with open('run_vault.bat', encoding='utf-8') as fh:
        bat = fh.read()
    assert 'exit /b %ERRORLEVEL%' in bat, bat
    assert 'py -3 y360_mail_vault.py --yes' in bat, bat
    assert '104857600' in bat, bat  # ротация > 100 МБ
    with open('install_task.ps1', encoding='utf-8') as fh:
        ps = fh.read()
    assert 'ExecutionTimeLimit' in ps and 'LimitDays' in ps, ps
    assert 'IgnoreNew' in ps, ps
    assert 'SecureString' in ps, ps
    assert 'UNC' in ps, ps
    assert "[string]$Password" not in ps, ps  # пароль не как открытая строка
    print('OK test_stage6_scheduler_scripts')


# ---------- Этап 7: tools/verify_backup.py ----------

def _stage7_env(tmp):
    envp = os.path.join(tmp, '.env')
    outd = os.path.join(tmp, 'out')
    sd = os.path.join(tmp, 'state')
    os.makedirs(outd, exist_ok=True)
    os.makedirs(sd, exist_ok=True)
    with open(envp, 'w', encoding='utf-8') as fh:
        fh.write('BACKUP_DIR=%s\nSTATE_DIR=%s\n' % (outd, sd))
    return outd, sd, envp


def _stage7_mbox(path, uids, bad_tail=False, with_uid=True):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as fh:
        for i, uid in enumerate(uids):
            fh.write('From MAILER-DAEMON Thu Dec 24 10:00:00 2026\n')
            fh.write('Message-ID: <%d@test>\n' % i)
            if with_uid:
                fh.write('X-Y360-UID: %d\n' % uid)
            fh.write('X-Y360-UIDVALIDITY: 111\n')
            fh.write('Subject: m%d\n\nbody%d\n\n' % (i, i))
    if bad_tail:
        with open(path, 'ab') as fh:
            fh.write(b'From MAILER-DAEMON Thu Dec 24 11:00:00 2026\n'
                     b'Subject: cut\npartial body no newline')
    return path


def _stage7_setup(tmp, login='u@example.com', folder='INBOX', uids=(1, 2, 3),
                  bad_tail=False, with_uid=True):
    outd, sd, envp = _stage7_env(tmp)
    rel = folder + '.mbox'
    fpath = os.path.join(outd, login, rel)
    _stage7_mbox(fpath, uids, bad_tail=bad_tail, with_uid=with_uid)
    with open(os.path.join(sd, login.replace('@', '_') + '.paths.json'),
              'w', encoding='utf-8') as fh:
        json.dump({folder: rel}, fh)
    with open(os.path.join(sd, 'placement.json'),
              'w', encoding='utf-8') as fh:
        json.dump({login: outd}, fh)
    with open(os.path.join(sd, login.replace('@', '_') + '.json'),
              'w', encoding='utf-8') as fh:
        json.dump({'owner_id': '101', folder: {
            'uidvalidity': '111', 'last_uid': max(uids) if uids else 0,
            'size': os.path.getsize(fpath)}}, fh, ensure_ascii=False)
    return outd, sd, envp, fpath


def _stage7_report(sd):
    import glob
    import csv as _csv
    reps = sorted(glob.glob(os.path.join(sd, 'verify_report_*.csv')))
    assert reps
    with open(reps[-1], encoding='utf-8-sig') as fh:
        return list(_csv.reader(fh, delimiter=';'))


def test_stage7_verify_quick_ok_missing():
    from tools import verify_backup as vb
    with tempfile.TemporaryDirectory() as tmp:
        outd, sd, envp, fpath = _stage7_setup(tmp)
        assert vb.main(['--env', envp]) == 0
        rows = _stage7_report(sd)
        assert len(rows[0]) == 12, rows[0]
        assert rows[1][3] == 'ok', rows
        os.remove(fpath)
        assert vb.main(['--env', envp]) == 2
        rows = _stage7_report(sd)
        assert rows[1][3] == 'error' and 'mbox missing' in rows[1][4], rows
    print('OK test_stage7_verify_quick_ok_missing')


def test_stage7_verify_state_corrupt():
    from tools import verify_backup as vb
    with tempfile.TemporaryDirectory() as tmp:
        outd, sd, envp, fpath = _stage7_setup(tmp)
        spath = os.path.join(sd, 'u_example.com.json')
        with open(spath, 'w', encoding='utf-8') as fh:
            fh.write('{"broken": ')
        assert vb.main(['--env', envp]) == 2
        rows = _stage7_report(sd)
        assert any('state unreadable' in r[4] and 'bak: no' in r[4]
                   for r in rows), rows
        with open(spath + '.bak', 'w', encoding='utf-8') as fh:
            fh.write('{}')
        vb.main(['--env', envp])
        rows = _stage7_report(sd)
        assert any('bak: yes' in r[4] for r in rows), rows
    print('OK test_stage7_verify_state_corrupt')


def test_stage7_verify_deep_dups_tail_mixed():
    from tools import verify_backup as vb
    with tempfile.TemporaryDirectory() as tmp:
        _stage7_setup(tmp, uids=(1, 1, 2))
        assert vb.main(['--env', os.path.join(tmp, '.env'), '--deep']) == 2
        rows = _stage7_report(os.path.join(tmp, 'state'))
        assert any('duplicate' in r[4] for r in rows), rows
    with tempfile.TemporaryDirectory() as tmp:
        _stage7_setup(tmp, uids=(1, 2), bad_tail=True)
        assert vb.main(['--env', os.path.join(tmp, '.env'), '--deep']) == 2
        rows = _stage7_report(os.path.join(tmp, 'state'))
        assert any('damaged tail' in r[4] for r in rows), rows
    with tempfile.TemporaryDirectory() as tmp:
        # исторические письма без X-Y360-UID — НЕ ошибка (mixed-архив)
        _stage7_setup(tmp, uids=(1, 2), with_uid=False)
        assert vb.main(['--env', os.path.join(tmp, '.env'), '--deep']) == 3
        rows = _stage7_report(os.path.join(tmp, 'state'))
        assert any('mixed-legacy' in r[3] for r in rows), rows
    print('OK test_stage7_verify_deep_dups_tail_mixed')


def test_stage7_verify_journal_orphans():
    from tools import verify_backup as vb
    with tempfile.TemporaryDirectory() as tmp:
        outd, sd, envp, fpath = _stage7_setup(tmp)
        with open(fpath + '.journal', 'w', encoding='utf-8') as fh:
            fh.write('{"op": 1}')
        shutil.copy(fpath, fpath.replace('.mbox', '.uv99.mbox'))
        assert vb.main(['--env', envp]) == 3
        rows = _stage7_report(sd)
        assert any('uncommitted journal' in r[4] for r in rows), rows
        assert any('old generation' in r[4] for r in rows), rows
    print('OK test_stage7_verify_journal_orphans')


def test_stage7_verify_config_and_only():
    from tools import verify_backup as vb
    with tempfile.TemporaryDirectory() as tmp:
        outd, sd, envp, fpath = _stage7_setup(tmp)
        with open(os.path.join(tmp, 'empty.env'), 'w', encoding='utf-8') as fh:
            fh.write('')
        assert vb.main(['--env', os.path.join(tmp, 'empty.env')]) == 1
        with tempfile.TemporaryDirectory() as tmp2:
            outd2, sd2, envp2 = _stage7_env(tmp2)
            assert vb.main(['--env', envp2]) == 1
        _stage7_setup(tmp, login='v@example.org', folder='INBOX', uids=(4,))
        assert vb.main(['--env', envp, '--only', 'v@']) == 0
        rows = _stage7_report(sd)
        logins = [r[0] for r in rows[1:]]
        assert logins and all('v@example.org' in l for l in logins), logins
        assert vb.main(['--env', envp, '--limit', '1']) == 0
        rows = _stage7_report(sd)
        assert len(rows) == 2, rows  # limit=1: один пользователь, одна папка
    print('OK test_stage7_verify_config_and_only')



# ---------- Этап 7: tools/retry_failed.py ----------

def _stage7_retry_setup(tmp, journal='', skipped=None):
    outd, sd, envp = _stage7_env(tmp)
    login = 'u@example.com'
    sname = login.replace('@', '_') + '.json'
    st = {'owner_id': '101', 'INBOX': {
        'uidvalidity': '111', 'last_uid': 10,
        'skipped_uids': skipped or {}}}
    spath = os.path.join(sd, sname)
    with open(spath, 'w', encoding='utf-8') as fh:
        json.dump(st, fh, ensure_ascii=False)
    if journal:
        with open(os.path.join(sd, 'vault_errors.csv'), 'w',
                  encoding='utf-8') as fh:
            fh.write(journal)
    return outd, sd, envp, spath


def _stage7_state_of(spath):
    with open(spath, encoding='utf-8') as fh:
        return json.load(fh)


def test_stage7_retry_journal_restore_and_dry():
    from tools import retry_failed as rf
    journal = ('2026-12-24 10:00:00;u@example.com;INBOX;7;'
               'skipped-permanent;111\n')
    with tempfile.TemporaryDirectory() as tmp:
        outd, sd, envp, spath = _stage7_retry_setup(
            tmp, journal=journal, skipped={'7': '111'})
        st0 = _stage7_state_of(spath)
        assert rf.main(['--env', envp, '--dry-run']) == 0
        assert _stage7_state_of(spath) == st0       # dry-run ничего не меняет
        assert rf.main(['--env', envp]) == 0
        st = _stage7_state_of(spath)
        assert st['INBOX']['failed_uids'] == [7]
        assert st['INBOX']['failed_attempts'] == {'7': 1}
        assert 'skipped_uids' not in st['INBOX']
        assert os.path.isfile(spath + '.bak')
        import glob
        reps = glob.glob(os.path.join(sd, 'retry_report_*.csv'))
        assert reps
    print('OK test_stage7_retry_journal_restore_and_dry')


def test_stage7_retry_stale_and_filters():
    from tools import retry_failed as rf
    journal = ('t;u@example.com;INBOX;5;skipped-permanent;111\n'
               't;u@example.com;INBOX;9;skipped-permanent;111\n'
               't;u@example.com;INBOX;3;skipped-permanent;222\n')
    with tempfile.TemporaryDirectory() as tmp:
        outd, sd, envp, spath = _stage7_retry_setup(
            tmp, journal=journal,
            skipped={'5': '111', '9': '111', '3': '222'})
        # --uid 3: письмо из другого поколения (222 vs 111) — не возвращается
        assert rf.main(['--env', envp, '--uid', '3']) == 0
        st = _stage7_state_of(spath)
        assert not st['INBOX'].get('failed_uids'), st
        assert st['INBOX']['skipped_uids'] == {'5': '111', '9': '111',
                                               '3': '222'}
        # --uid 9: актуальная запись возвращается
        assert rf.main(['--env', envp, '--uid', '9']) == 0
        st = _stage7_state_of(spath)
        assert st['INBOX']['failed_uids'] == [9]
        assert '9' not in st['INBOX']['skipped_uids']
        assert '5' in st['INBOX']['skipped_uids']
        assert '3' in st['INBOX']['skipped_uids']
        # полный прогон: 5 возвращается, 3 (stale) — нет
        assert rf.main(['--env', envp, '--yes']) == 0
        st = _stage7_state_of(spath)
        assert st['INBOX']['failed_uids'] == [5, 9]
        assert st['INBOX']['skipped_uids'] == {'3': '222'}
    print('OK test_stage7_retry_stale_and_filters')


def test_stage7_retry_lock_confirm():
    from tools import retry_failed as rf
    with tempfile.TemporaryDirectory() as tmp:
        outd, sd, envp, spath = _stage7_retry_setup(tmp)
        holder = subprocess.Popen(
            [sys.executable, '-c', 'import time; time.sleep(60)'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            with open(os.path.join(sd, 'vault.lock'), 'w') as fh:
                fh.write(str(holder.pid))       # живой процесс — блокировка
            assert rf.main(['--env', envp]) == 4
        finally:
            holder.terminate()
        os.remove(os.path.join(sd, 'vault.lock'))
    with tempfile.TemporaryDirectory() as tmp:
        journal = ''.join(
            't;u@example.com;INBOX;%d;skipped-permanent;111\n' % u
            for u in range(100, 125))
        outd, sd, envp, spath = _stage7_retry_setup(
            tmp, journal=journal,
            skipped={str(u): '111' for u in range(100, 125)})
        # массовая обработка (25 > 20) без --yes: отказ в input — state не трогается
        r = subprocess.run(
            [sys.executable, '-c',
             'import sys; sys.path.insert(0, "."); '
             'from tools import retry_failed; '
             'sys.exit(retry_failed.main(sys.argv[1:]))',
             '--env', envp],
            input='no\n', capture_output=True, text=True, cwd=os.getcwd())
        assert r.returncode == 0, r.stdout + r.stderr
        assert 'failed_uids' not in _stage7_state_of(spath)['INBOX']
        # --yes — безусловное применение
        assert rf.main(['--env', envp, '--yes']) == 0
        st = _stage7_state_of(spath)
        assert st['INBOX']['failed_uids'] == list(range(100, 125))
    print('OK test_stage7_retry_lock_confirm')



# ---------- v1.39: исправления по итогам эксплуатационного теста v1.38 ----------

def test_v139_sk_queue_survives_fsync_failure():
    # Потеря письма: UID удалялся из skipped_uids до подтверждения fsync
    tmp = tempfile.mkdtemp()
    saved_fs = mv.mbox_fsync
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        r1 = run_folder(FakeConn(uids=1), 'INBOX', p, st,
                        {'VAULT_FULL_RESCAN_H': '0'})
        assert r1['copied'] == 1 and r1['error'] is None, r1
        st['skipped_uids'] = {
            '2': {'attempts': 5, 'ts': 'x', 'uidvalidity': '777'}}
        st['last_uid'] = 2
        def boom(mb):
            raise OSError('simulated fsync failure')
        mv.mbox_fsync = boom
        try:
            r2 = run_folder(FakeConn(uids=2), 'INBOX', p, st,
                            {'VAULT_FULL_RESCAN_H': '0'}, full=True)
        finally:
            mv.mbox_fsync = saved_fs
        assert r2['error'] and 'flush/fsync failed' in r2['error'], r2
        # v1.38: UID вычёркивался из очереди до отката -> письмо потеряно
        assert st.get('skipped_uids') == {
            '2': {'attempts': 5, 'ts': 'x', 'uidvalidity': '777'}}, st
        # следующий прогон: журнал откатывает запись, письмо копируется
        r3 = run_folder(FakeConn(uids=2), 'INBOX', p, st,
                        {'VAULT_FULL_RESCAN_H': '0'}, full=True)
        assert r3['copied'] == 1 and r3['error'] is None, r3
        assert 'skipped_uids' not in st, st
        mb = mailbox.mbox(p); n = len(mb); mb.close()
        assert n == 2, n
    finally:
        shutil.rmtree(tmp)
    print('OK test_v139_sk_queue_survives_fsync_failure')


def test_v139_new_old_dated_mail_not_lost():
    # Пропуск нового письма со старой INTERNALDATE при SINCE-рескане
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        r1 = run_folder(DatedConn(fresh_uids=(1,), total=1), 'INBOX', p, st,
                        {'MAIL_SYNC_DAYS': '90', 'VAULT_FULL_RESCAN_H': '0'})
        assert r1['copied'] == 1 and r1['error'] is None, r1
        # новое письмо со СТАРОЙ датой: SINCE-окно его не видит
        conn2 = DatedConn(fresh_uids=(), total=2)
        r2 = run_folder(conn2, 'INBOX', p, st,
                        {'MAIL_SYNC_DAYS': '90', 'VAULT_FULL_RESCAN_H': '0'})
        # v1.38: copied == 0, last_uid двигался и письмо навсегда терялось
        assert r2['copied'] == 1, r2
        assert st['last_uid'] == 2, st
        mb = mailbox.mbox(p); n = len(mb); mb.close()
        assert n == 2, n
    finally:
        shutil.rmtree(tmp)
    print('OK test_v139_new_old_dated_mail_not_lost')


def test_v139_mbox_missing_blocks_no_state_reset():
    # Исчезновение mbox при непустом checkpoint: блокировка, не сброс
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        r1 = run_folder(FakeConn(uids=3), 'INBOX', p, st,
                        {'VAULT_FULL_RESCAN_H': '0'})
        assert r1['copied'] == 3
        os.remove(p)
        r2 = run_folder(FakeConn(uids=1), 'INBOX', p, st,
                        {'VAULT_FULL_RESCAN_H': '0'})
        # v1.38: checkpoint сбрасывался и тихо создавался новый mbox
        assert r2['error'] and 'folder locked' in r2['error'], r2
        assert st['last_uid'] == 3, st
        assert not os.path.exists(p)
    finally:
        shutil.rmtree(tmp)
    print('OK test_v139_mbox_missing_blocks_no_state_reset')


def test_v139_full_reconciles_with_fresh_rescan():
    # --full сверяет окно, даже если плановый рескан ещё не истёк
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        r1 = run_folder(FakeConn(uids=1), 'INBOX', p, st,
                        {'VAULT_FULL_RESCAN_H': '24'})
        assert r1['copied'] == 1
        # checkpoint ушёл вперёд, но письмо UID 2 в архиве отсутствует
        st['last_uid'] = 2
        st['count'] = 1
        r2 = run_folder(FakeConn(uids=2), 'INBOX', p, st,
                        {'VAULT_FULL_RESCAN_H': '24'}, full=True)
        # v1.38: full_search=False (last_full свежий) -> UID 2 не находится
        assert r2['copied'] == 1, r2
        mb = mailbox.mbox(p); n = len(mb); mb.close()
        assert n == 2, n
    finally:
        shutil.rmtree(tmp)
    print('OK test_v139_full_reconciles_with_fresh_rescan')


def test_v139_retry_stale_from_state():
    from tools import retry_failed as rf
    # v1.39.1: фактический формат основного приложения — словарь
    # {'attempts': .., 'uidvalidity': 'NNN'}; строка (v1.35) тоже валидна.
    # Запись пропуска из ДРУГОГО поколения не возвращается в очередь.
    with tempfile.TemporaryDirectory() as tmp:
        outd, sd, envp, spath = _stage7_retry_setup(tmp, skipped={
            '8': {'attempts': 5, 'ts': 'x', 'uidvalidity': '777'},
            '9': '777'})
        st0 = _stage7_state_of(spath)
        assert rf.main(['--env', envp, '--yes']) == 0
        st = _stage7_state_of(spath)
        assert st == st0, st                    # v1.39: словарь == stale всегда
        assert not st['INBOX'].get('failed_uids'), st
    # актуальная запись (совпадает поколение), обе структуры — возвращается
    with tempfile.TemporaryDirectory() as tmp:
        outd, sd, envp, spath = _stage7_retry_setup(tmp, skipped={
            '8': {'attempts': 5, 'ts': 'x', 'uidvalidity': '111'},
            '9': '111'})
        assert rf.main(['--env', envp, '--yes']) == 0
        st = _stage7_state_of(spath)
        assert sorted(st['INBOX']['failed_uids']) == [8, 9], st
        assert 'skipped_uids' not in st['INBOX'], st
    print('OK test_v139_retry_stale_from_state')


def test_v1391_abort_confirms_batch():
    # FAIL_ABORT не откатывает подтверждённые письма и очередь:
    # вычёркивание из skipped_uids происходит вместе с checkpoint, abort —
    # после закрытия журнала; UID 2 подтверждён, UID 3 в очереди повторов
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {}
        r0 = run_folder(FakeConn(uids=1), 'INBOX', p, st,
                        {'VAULT_FULL_RESCAN_H': '0'})
        assert r0['copied'] == 1, r0
        st['skipped_uids'] = {'2': {'attempts': 5, 'ts': 'x',
                                    'uidvalidity': '777'}}
        r1 = run_folder(FlakyConn(uids=3, fail_uids=(3,)), 'INBOX', p, st,
                        {'VAULT_FULL_RESCAN_H': '0', 'VAULT_FAIL_ABORT': '1',
                         'VAULT_FAIL_ATT': '5'})
        assert r1['error'] and 'слишком много сбоев подряд' in r1['error'], r1
        assert r1['copied'] == 1, r1
        # батч UID 2 подтверждён целиком: checkpoint сохранён, журнал закрыт
        assert 'skipped_uids' not in st, st
        assert st['last_uid'] == 3, st
        assert st['failed_uids'] == [3], st
        assert st['failed_attempts'] == {'3': 1}, st
        assert not os.path.exists(p + '.journal'), 'journal не закрыт'
        mb = mailbox.mbox(p); n = len(mb); mb.close()
        assert n == 2, n
        # следующий прогон: UID 3 докапывается из очереди повторов —
        # ни один UID не потерян
        r2 = run_folder(FakeConn(uids=3), 'INBOX', p, st,
                        {'VAULT_FULL_RESCAN_H': '0'})
        assert r2['copied'] == 1 and r2['retried'] == 1, r2
        assert not st.get('failed_uids'), st
        mb = mailbox.mbox(p); n = len(mb); mb.close()
        assert n == 3, n
    finally:
        shutil.rmtree(tmp)
    print('OK test_v1391_abort_confirms_batch')


def test_v1391_only_owner_unresolved():
    # --only: архив закреплён за числовым ID сотрудника, а владельца
    # установить не удалось (CSV/API) — копирование не начинается
    tmp = tempfile.mkdtemp()
    saved_cy = mv.connect_yandex
    saved_argv = sys.argv
    try:
        mv.connect_yandex = lambda tm, login, cfg: _fk(2)
        env, logs = _stage6_main_env(tmp)
        ufile = os.path.join(tmp, 'users.csv')
        with open(ufile, 'w', encoding='utf-8-sig') as fh:
            fh.write('nickname;include;id;status\nu@example.com;true;\n')
        sd = os.path.join(tmp, 'state')
        os.makedirs(sd, exist_ok=True)
        with open(os.path.join(sd, 'u_example.com.json'), 'w',
                  encoding='utf-8') as fh:
            json.dump({'owner_id': '999', 'INBOX': {
                'uidvalidity': '777', 'last_uid': 5, 'count': 5,
                'max_size': 100}}, fh, ensure_ascii=False)
        sys.argv = ['y360_mail_vault.py', '--only', 'u@example.com',
                    '--env', env, '--users-file', ufile]
        rc = mv.main()
        reports = glob.glob(os.path.join(tmp, 'out', 'vault_report_*.csv'))
        assert reports, 'отчёт не создан (rc=%s)' % rc
        with open(reports[0], encoding='utf-8-sig') as fh:
            rows = list(csv.reader(fh, delimiter=';'))
        assert rows[1][4] == 'error', rows
        assert 'owner-id-unresolved' in rows[1][14], rows
        assert not glob.glob(os.path.join(tmp, 'out', '*.mbox')), \
            'не должен копировать без подтверждения владельца'
    finally:
        mv.connect_yandex = saved_cy
        sys.argv = saved_argv
        shutil.rmtree(tmp)
    print('OK test_v1391_only_owner_unresolved')


def test_v139_only_owner_id_check():
    # --only берёт id владельца из CSV: конфликт owner_id блокирует ящик
    tmp = tempfile.mkdtemp()
    saved_cy = mv.connect_yandex
    saved_argv = sys.argv
    try:
        mv.connect_yandex = lambda tm, login, cfg: _fk(2)
        env, logs = _stage6_main_env(tmp)
        ufile = os.path.join(tmp, 'users.csv')
        with open(ufile, 'w', encoding='utf-8-sig') as fh:
            fh.write('nickname;include;id;status\nu@example.com;true;101;\n')
        sd = os.path.join(tmp, 'state')
        os.makedirs(sd, exist_ok=True)
        with open(os.path.join(sd, 'u_example.com.json'), 'w',
                  encoding='utf-8') as fh:
            json.dump({'owner_id': '999', 'INBOX': {
                'uidvalidity': '777', 'last_uid': 5, 'count': 5,
                'max_size': 100}}, fh, ensure_ascii=False)
        sys.argv = ['y360_mail_vault.py', '--only', 'u@example.com',
                    '--env', env, '--users-file', ufile]
        rc = mv.main()
        reports = glob.glob(os.path.join(tmp, 'out', 'vault_report_*.csv'))
        assert reports, 'отчёт не создан (rc=%s, logs=%r)' % (rc, logs[:5] if logs else None)
        with open(reports[0], encoding='utf-8-sig') as fh:
            rows = list(csv.reader(fh, delimiter=';'))
        # v1.38: id не передавался, проверка обходилась -> ящик копировался
        assert rows[1][4] == 'error', rows
        assert 'owner-id-mismatch' in rows[1][14], rows
        assert not glob.glob(os.path.join(tmp, 'out', '*.mbox')), 'не должен копировать'
    finally:
        mv.connect_yandex = saved_cy
        sys.argv = saved_argv
        shutil.rmtree(tmp)
    print('OK test_v139_only_owner_id_check')


if __name__ == '__main__':
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            fn()
    print('\nALL TESTS PASSED')
