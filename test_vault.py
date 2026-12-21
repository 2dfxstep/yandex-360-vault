# -*- coding: utf-8 -*-
import os, sys, shutil, tempfile, mailbox, re, time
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

def run_folder(conn, folder, path, st, cfg, log=None, full=False, dry=False,
               errlog=None, login='u@example.com', box=None, reconnect=None,
               prog=None, stop=None, save_cb=None):
    box = box if box is not None else {'imap': conn}
    reconnect = reconnect or (lambda: conn)
    res = backup_folder(box, reconnect, folder, path, st,
                        cfg or {}, log or (lambda m: None),
                        full=full, dry=dry, errlog=errlog, login=login,
                        prog=prog, stop=stop, save_cb=save_cb)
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
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, 'INBOX.mbox')
        st = {'uidvalidity': '777', 'last_uid': 10, 'count': 10,
              'window_total': 12, 'max_size': 100, 'last_full': time.time(),
              'failed_uids': [5, 6], 'failed_attempts': {'5': '5', '6': '4'}}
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
    finally:
        shutil.rmtree(a, ignore_errors=True)
        shutil.rmtree(b, ignore_errors=True)
    print('OK test_dir_for_mailbox')


if __name__ == '__main__':
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            fn()
    print('\nALL TESTS PASSED')
