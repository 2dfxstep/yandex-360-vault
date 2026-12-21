#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
y360_mail_vault.py — инкрементальный бэкап почтовых ящиков Яндекс 360 в mbox.

Среда: сервер Windows без Docker; выгрузка на SMB-ресурс (UNC-путь).
Логика доступа взята из mailsync (репликация в VK) — общий механизм:
  token-exchange сервисного приложения (токен на 1 ч на ящик) ->
  IMAP XOAUTH2 imap.yandex.ru (с обязательным IMAP ID до аутентификации) ->
  инкрементальная докачка по UID -> <BACKUP_DIR>\<email>\<папки>.mbox.

Свойства:
  - письма байт-в-байт (RFC822), флаги R/A/F/D/T, INTERNALDATE
    (в From_-строке — UTC, точное значение с поясом — в X-Y360-Internaldate);
  - иерархия папок; исходная папка письма — в заголовке X-Y360-Folder;
  - ящики не помечаются прочитанными (FETCH BODY.PEEK);
  - инкремент по UID, контроль UIDVALIDITY (смена — папка перекачивается);
  - удалённые/переименованные письма не отслеживаются (append-only — для
    бэкапа "что было" это фича);
  - только стандартная библиотека Python 3.8+.

Запуск:  python y360_mail_vault.py [--dry-run] [--limit N] [--only a@x,b@y]
         [--users-file y360_users.csv] [--full] [--threads 4]
"""

import argparse
import calendar
import csv
import base64
import json
import os
import shutil
import random
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import mailbox
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import atexit
import imaplib

# ------------------------------------------------------------------ .env ----

def load_env_file(path):
    env = {}
    if not os.path.isfile(path):
        return env
    with open(path, 'r', encoding='utf-8-sig') as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, _, value = line.partition('=')
            value = value.strip()
            if value[:1] in ('"', "'"):
                q = value[0]
                end = value.find(q, 1)
                if end != -1:
                    value = value[1:end]
            elif ' #' in value:
                value = value.split(' #', 1)[0].rstrip()
            if value:
                env[key.strip()] = value
    return env


DEFAULTS = {
    # Яндекс 360 (сервисное приложение, token-exchange, токен на 1 ч)
    'YANDEX_SERVICE_APP_ID': '',
    'YANDEX_SERVICE_APP_SECRET': '',
    'YANDEX_MAIL_TOKEN': '',   # отладочный статический токен для пилота
    # IMAP
    'YANDEX_IMAP_HOST': 'imap.yandex.ru',
    'YANDEX_IMAP_HOST_ALT': 'imap.yandex.com',
    'YANDEX_IMAP_PORT': '993',
    'SOCKET_TIMEOUT': '120',
    # Список ящиков
    'MAIL_DOMAIN': 'example.com',           # домен для логинов из CSV без @
    'Y360_ORG_ID': '',                 # если CSV нет — взять список из API 360
    # Глубина первичной заливки и полных ресканов, дней: 90 = только последние
    # 90 дней (быстрый старт), 0 = вся история (медленно). Инкремент от водяного
    # знака копирует ВСЁ новое независимо от окна. Изменение глубины — только
    # через --full (перезаписывает mbox содержимым текущего окна).
    'MAIL_SYNC_DAYS': '90',
    # Куда писать (UNC сетевого ресурса)
    'BACKUP_DIR': r'\\fileserver\share\y360_mail',
    # Папки-исключения (leaf-имя или полный путь, без регистра; подпапки тоже)
    'EXCLUDE_FOLDERS': 'Корзина,Спам,Trash,Junk,Spam,Deleted,Deleted Messages,Deleted Items',
    # Поточность и объём выборок
    'VAULT_THREADS': '4',              # параллельных ящиков
    'FETCH_CHUNK': '16',               # тел писем в памяти на один FETCH (верхняя граница)
    'FETCH_CHUNK_MIN': '4',            # мин. размер адаптивного батча
    'CHUNK_MAX_BYTES': '33554432',     # предел суммарного объёма тел батча, байт (32 МБ)
    'BATCH_RETRIES': '3',              # ретраи батча при транспортном сбое (с переподключением)
    'VAULT_FULL_RESCAN_H': '24',       # полный SEARCH по папке раз в N часов; 0 = всегда полный
    'VAULT_SKIP_H': '0',               # пропуск чистых папок при повторных прогонах (0 = выкл)
    'VAULT_MIN_FREE_GB': '100',        # порог свободного места на каталоге (для новых ящиков)
    'VAULT_FAIL_ATT': '5',             # попыток на сбойное письмо, потом skip-permanent
    'RECONNECT_DELAY': '5',            # сек паузы между попытками переподключения
    'VAULT_FAIL_ABORT': '50',          # сбоев писем подряд — папка уходит в ретрай
    'FOLDER_DELAY_MS': '100',          # пауза между папками (отстрел Яндекса)
    'USER_DELAY_MS': '500',            # пауза между ящиками в нити
    # Служебные заголовки X-Y360-Folder / X-Y360-Internaldate
    'ADD_FOLDER_HEADER': '1',
    # Лог-файл рядом со скриптом (пусто — только консоль)
    'LOG_FILE': '',
}


# ------------------------------------------------------------------ лог ----

_prog = {'lock': threading.Lock(), 'last': '', 'enabled': False,
         'out': sys.stdout}


def prog_writer(enabled):
    """Консольная перезаписываемая строка прогресса (только при
    VAULT_THREADS=1 — при нескольких потоках строки бы перепутались)."""
    with _prog['lock']:
        _prog['enabled'] = bool(enabled)
        _prog['last'] = ''


def prog_line(login, folder, done, total, nbytes, rate, final=False, status=''):
    """Консольный индикатор: перезапись строки через \\r; финальная строка
    (done/fail) печатается с переводом строки и остаётся на экране.
    В лог-файл прогресс не пишется — там машиночитаемый формат."""
    if not _prog['enabled']:
        return
    if final:
        tail = '' if rate <= 0 else ', %.1f msg/s' % rate
        text = '%s · %s · %s — %d/%d, %.1f MB%s' % (
            login, folder, status or 'done', done, total,
            nbytes / 1048576.0, tail)
    else:
        pct = (100 * done // max(total, 1)) if total else 0
        text = '%s · %s · %d/%d (%d%%) · %.1f MB · %.1f msg/s' % (
            login, folder, done, total, pct, nbytes / 1048576.0, rate)
    with _prog['lock']:
        out = _prog['out']
        if _prog['last']:
            out.write('\r' + ' ' * len(_prog['last']) + '\r')
        out.write('\r' + text + ('\n' if final else ''))
        out.flush()
        _prog['last'] = '' if final else text


def make_logger(log_file=None):
    def log(msg):
        line = '[%s] %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), str(msg))
        with _prog['lock']:
            if _prog['last']:
                # стереть прогресс-строку перед обычной строкой лога
                _prog['out'].write('\r' + ' ' * len(_prog['last']) + '\r')
                _prog['last'] = ''
        print(line, flush=True)
        if log_file:
            try:
                with open(log_file, 'a', encoding='utf-8-sig') as fh:
                    # utf-8-sig ставит BOM один раз (при создании файла),
                    # дальше — обычный UTF-8; PowerShell увидит кодировку
                    fh.write(line + '\n')
            except OSError:
                pass
    return log


log = lambda msg: print(msg, flush=True)


# ------------------------------------------------------------ IMAP UTF-7 ----

MONTHS = {'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'may': 5, 'jun': 6,
          'jul': 7, 'aug': 8, 'sep': 9, 'oct': 10, 'nov': 11, 'dec': 12}


def imap_utf7_decode(name):
    # RFC 3501 modified UTF-7 -> unicode (сверено с imapclient.imap_utf7)
    if '&' not in name:
        return name
    out, i = [], 0
    while i < len(name):
        if name[i] != '&':
            out.append(name[i])
            i += 1
            continue
        j = name.find('-', i + 1)
        if j == -1:
            out.append(name[i:])
            break
        b64 = name[i + 1:j]
        if not b64:
            out.append('&')
        else:
            try:
                raw = base64.b64decode(b64.replace(',', '/') + '=' * (-len(b64) % 4))
                out.append(raw.decode('utf-16-be'))
            except (ValueError, UnicodeDecodeError):
                out.append(name[i:j + 1])
        i = j + 1
    return ''.join(out)


def imap_utf7_encode(s):
    # unicode -> RFC 3501 modified UTF-7 (обратное к imap_utf7_decode)
    if '&' not in s and all(0x20 <= ord(c) <= 0x7e for c in s):
        return s
    out, buf = [], []

    def flush():
        if not buf:
            return
        b64 = base64.b64encode(''.join(buf).encode('utf-16-be')).decode('ascii').rstrip('=')
        out.append('&' + b64.replace('/', ',') + '-')
        del buf[:]

    for ch in s:
        if 0x20 <= ord(ch) <= 0x7e:
            flush()
            out.append('&-' if ch == '&' else ch)
        else:
            buf.append(ch)
    flush()
    return ''.join(out)


# ---------------------------------------------------------------- токены ----

class TokenManager:
    """OAuth-токен ящика: token-exchange сервисного приложения (1 ч), кэш в памяти.
    Потокобезопасен. Без client_id/secret используется YANDEX_MAIL_TOKEN."""

    def __init__(self, client_id, client_secret, fallback_token=None):
        self.client_id = client_id
        self.client_secret = client_secret
        self.fallback = fallback_token
        self._cache = {}
        self._lock = threading.Lock()

    def get(self, login):
        if self.fallback:
            return self.fallback
        now = time.time()
        with self._lock:
            cached = self._cache.get(login)
            if cached and cached[0] > now:
                return cached[1]
        token, expires = self._exchange(login)
        with self._lock:
            self._cache[login] = (now + max(60, expires - 300), token)
        return token

    def invalidate(self, login):
        with self._lock:
            self._cache.pop(login, None)

    def _exchange(self, login):
        if not (self.client_id and self.client_secret):
            raise RuntimeError('Не заданы YANDEX_SERVICE_APP_ID/YANDEX_SERVICE_APP_SECRET '
                               '(или YANDEX_MAIL_TOKEN для отладочного токена)')
        if not login:
            raise RuntimeError('token-exchange: пустой логин — token-exchange '
                               'выдаёт токен конкретного ящика; для API 360 '
                               'используется статический Y360_API_TOKEN')
        data = urllib.parse.urlencode({
            'grant_type': 'urn:ietf:params:oauth:grant-type:token-exchange',
            'client_id': self.client_id,
            'client_secret': self.client_secret,
            'subject_token': login,
            'subject_token_type': 'urn:yandex:params:oauth:token-type:email',
        }).encode()
        req = urllib.request.Request('https://oauth.yandex.ru/token', data=data,
                                     headers={'Content-Type': 'application/x-www-form-urlencoded'})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    body = json.loads(resp.read().decode())
                if 'access_token' not in body:
                    raise RuntimeError('token-exchange отклонён: %r' % (body.get('error'),))
                return body['access_token'], int(body.get('expires_in', 3600))
            except urllib.error.HTTPError as e:
                detail = ''
                try:
                    detail = e.read().decode('utf-8', 'replace')[:300]
                except Exception:
                    pass
                raise RuntimeError('token-exchange HTTP %s: %s' % (e.code, detail)) from None
            except RuntimeError:
                raise
            except Exception as e:
                if attempt == 2:
                    raise RuntimeError('token-exchange %s: %s' % (login, e)) from None
                time.sleep(2 * (attempt + 1))


# ------------------------------------------------------------ подключение ----

def _imap_id(imap):
    # ID (RFC 2971) до аутентификации — Яндекс требует от сторонних клиентов,
    # иначе возможны UNAVAILABLE/internal server error
    try:
        tag = imap._new_tag().decode()
        imap.send(('%s ID ("name" "y360-mail-vault" "version" "%s")\r\n'
                    % (tag, VAULT_VERSION)).encode())
        while True:
            line = imap.readline().decode('ascii', 'replace').strip()
            if not line or line.startswith(tag + ' '):
                break
    except Exception:
        pass


def _xoauth2_continuation(imap, auth_b64):
    # AUTHENTICATE XOAUTH2 по приглашению '+' (без SASL-IR) — на случай,
    # когда XOAUTH2 не объявлен в CAPABILITY (Яндекс так и делает)
    tag = imap._new_tag().decode()
    imap.send(('%s AUTHENTICATE XOAUTH2\r\n' % tag).encode())
    sent = False
    empties = 0
    while True:
        line = imap.readline().decode('ascii', 'replace').strip()
        if line.startswith('+'):
            imap.send((auth_b64 + '\r\n').encode() if not sent else b'\r\n')
            sent = True
            empties = 0
            continue
        if line.startswith(tag + ' '):
            parts = line.split()
            typ = parts[1].upper() if len(parts) > 1 else ''
            if typ == 'OK':
                return None
            raise imaplib.IMAP4.error('XOAUTH2: %s' % line)
        if line.startswith('*') or not line:
            # гладкий EOF сервера крутит readline без блокировки —
            # после 3 пустых строк подряд фиксируем разрыв
            empties = empties + 1 if not line else 0
            if not line and empties >= 3:
                raise imaplib.IMAP4.abort('XOAUTH2: EOF during auth (3 empty lines)')
            continue
        empties = 0
        raise imaplib.IMAP4.error('XOAUTH2: неожиданный ответ: %s' % line)


_LOCK_NAME = 'vault.lock'


def pid_alive(pid):
    # жив ли процесс (Windows: OpenProcess; доступ может быть запрещён
    # даже у живого процесса — ERROR_ACCESS_DENIED тоже признак жизни)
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
    except OSError:
        return False


def acquire_lock(dirpath):
    """vault.lock (O_CREAT|O_EXCL) — защита от двух экземпляров.
    Возвращает путь или None (занято живым чужим процессом).
    Внутри PID: мёртвый владелец (краш/выключение) снимается автоматически."""
    path = os.path.join(dirpath, _LOCK_NAME)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return path
    except FileExistsError:
        pass
    except OSError:
        return None
    try:
        with open(path) as fh:
            pid = int(fh.read().strip() or '-1')
    except (OSError, ValueError):
        pid = -1
    if pid > 0 and pid != os.getpid() and pid_alive(pid):
        return None
    # мёртвый владелец или битый файл — снимаем и повторяем
    try:
        os.remove(path)
    except OSError:
        return None
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return path
    except OSError:
        return None


def release_lock(path):
    if not path:
        return
    try:
        with open(path) as fh:
            if int(fh.read().strip() or '-1') != os.getpid():
                return  # lock уже не наш — не трогаем
    except (OSError, ValueError):
        return
    try:
        os.remove(path)
    except OSError:
        pass


def xoauth_connect(host, port, login, token, timeout):
    imap = imaplib.IMAP4_SSL(host, int(port), timeout=int(timeout))
    _imap_id(imap)
    auth_plain = ('user=%s\x01auth=Bearer %s\x01\x01' % (login, token)).encode()
    caps = {c.decode() if isinstance(c, bytes) else str(c) for c in imap.capabilities}
    if 'AUTH=XOAUTH2' in caps:
        imap.authenticate('XOAUTH2', lambda x: auth_plain)
    else:
        _xoauth2_continuation(imap, base64.b64encode(auth_plain).decode())
        imap.state = 'AUTH'
    return imap


def connect_yandex(tm, login, cfg):
    """Основной хост x 2 попытки, затем альтернативный хост, затем LOGIN
    с токеном в роли пароля. При отказе токен инвалидируется."""
    hosts = [cfg['YANDEX_IMAP_HOST']]
    alt = (cfg.get('YANDEX_IMAP_HOST_ALT') or '').strip()
    if alt and alt not in hosts:
        hosts.append(alt)
    delays = (0, 3)
    last = None
    for host in hosts:
        for d in delays:
            if d:
                time.sleep(d)
            token = tm.get(login)  # конфигурационная ошибка — сразу наружу
            try:
                return xoauth_connect(host, cfg['YANDEX_IMAP_PORT'], login, token,
                                      cfg['SOCKET_TIMEOUT'])
            except Exception as e:  # noqa: BLE001
                last = e
                tm.invalidate(login)
    for host in hosts:
        token = tm.get(login)
        try:
            imap = imaplib.IMAP4_SSL(host, int(cfg['YANDEX_IMAP_PORT']),
                                     timeout=int(cfg['SOCKET_TIMEOUT']))
            _imap_id(imap)
            imap.login(login, token)
            log('[WARN] %s: XOAUTH2 failed, fell back to LOGIN (%s)'
                % (login, host))
            return imap
        except Exception as e:  # noqa: BLE001
            last = e
    msg = 'Яндекс (XOAUTH2): %s' % last
    low = str(last).lower()
    if 'unavailable' in low or 'internal server error' in low:
        msg += (' [подсказка] проверьте: 1) у сервисного приложения право '
                'mail:imap_ro (и оно зарегистрировано в org как сервисное); '
                '2) протоколы IMAP включены в настройках Почты организации; '
                '3) код sc=... из ошибки пригодится поддержке Яндекса')
    raise imaplib.IMAP4.error(msg)


CONN_ERR_MARKS = ("socket error", "problems with connection", "closed connection",
                  "eof", "aborted", "timed out", "bye", "ssl", "connection reset",
                  "broken pipe", "connection refused", "unavailable",
                  "bad length", "too many bad commands",
                  "overloaded", "throttle", "rate limit", "try again later",
                  "temporarily unavailable", "server busy",
                  "10053", "10054", "10060", "winerror")


def errstr(e):
    """Строка ошибки без байтового мусора: imaplib кладёт bytes в args,
    str(e) выглядит как "(b'[UNAVAILABLE] ...')" — декодируем."""
    args = getattr(e, 'args', None)
    if args:
        parts = [a.decode('utf-8', 'replace') if isinstance(a, (bytes, bytearray))
                 else str(a) for a in args]
        s = ', '.join(parts)
        if s:
            return s
    return str(e)


def is_conn_err(err):
    # ошибка транспорта (переподключиться и повторить), а не данных
    if not err:
        return False
    low = str(err).lower()
    return any(m in low for m in CONN_ERR_MARKS)


MONTH_NAMES = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
               'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']


def since_str(days):
    """'10-Aug-2026' — граница окна MAIL_SYNC_DAYS (по INTERNALDATE, UTC)."""
    try:
        n = int(str(days))
    except (TypeError, ValueError):
        n = 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=n)
    return '%02d-%s-%d' % (cutoff.day, MONTH_NAMES[cutoff.month - 1], cutoff.year)


# ------------------------------------------------------------ папки/письма ----

LIST_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.*)$')


def _resp_as_bytes(item):
    if isinstance(item, tuple):
        return b''.join(p for p in item if isinstance(p, bytes))
    if isinstance(item, bytes):
        return item
    return str(item).encode('ascii', 'replace')


def imap_quote(name):
    # кавычки вокруг имени с экранированием " (ломало SELECT для имён вида
    # «ТПК "ПЕГАС"»); обратный слэш не трогаем: удвоение ломает \Sent
    return '"%s"' % name.replace('"', '\\"')


def list_folders(imap):
    # [(name_mutf7, {flags}, delim), ...]
    typ, data = imap.list()
    if typ != 'OK':
        raise imaplib.IMAP4.error('LIST: %r' % (data,))
    out = []
    for line in data or []:
        if not line:
            continue
        m = LIST_RE.match(_resp_as_bytes(line).decode('ascii', 'replace'))
        if not m:
            continue
        flags = set(m.group('flags').split())
        delim = m.group('delim')
        delim = None if delim == 'NIL' else delim.strip('"')
        name = m.group('name')
        # Яндекс отдаёт имена с префиксом-литералом: (\HasNoChildren) "/" {96}aТПК "ПЕГАС"
        name = re.sub(r'^\{\d+\}', '', name)
        if name.startswith('"') and name.endswith('"'):
            name = name[1:-1].replace('\\"', '"')
        out.append((name, flags, delim))
    return out


def select_with_validity(imap, folder_mutf7):
    # SELECT EXAMINE (только чтение) -> (ok, exists, uidvalidity_str)
    typ, dat = imap.select(imap_quote(folder_mutf7), readonly=True)
    if typ != 'OK':
        return False, 0, ''
    try:
        exists = int(dat[0])
    except (TypeError, ValueError, IndexError):
        exists = 0
    uv = None
    typ2, uv2 = imap.response('UIDVALIDITY')
    if isinstance(uv2, (list, tuple)):
        uv2 = uv2[0] if uv2 else None
    if uv2:
        uv = uv2
    if isinstance(uv, bytes):
        uv = uv.decode('ascii', 'replace').strip()
    return True, exists, str(uv or '')


def parse_internaldate(s):
    # '05-Jan-2023 10:00:00 +0300' -> aware datetime (без локали)
    m = re.match(r'(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d{1,2}):(\d{2}):(\d{2}) '
                 r'([+-])(\d{2})(\d{2})', (s or '').strip())
    if not m:
        return None
    d, mon, y, hh, mm, ss, sign, oh, om = m.groups()
    mon = MONTHS.get(mon.lower())
    if not mon:
        return None
    off = timedelta(hours=int(oh), minutes=int(om))
    if sign == '-':
        off = -off
    try:
        return datetime(int(y), mon, int(d), int(hh), int(mm), int(ss), tzinfo=timezone(off))
    except ValueError:
        return None


def uids_from_search(data):
    # ответ SEARCH -> sorted [int]
    uids = set()

    def walk(chunk):
        if not chunk:
            return
        if isinstance(chunk, (list, tuple)):
            for c in chunk:
                walk(c)
        else:
            text = chunk.decode('ascii', 'replace') if isinstance(chunk, bytes) else str(chunk)
            for tok in text.split():
                if tok.isdigit():
                    uids.add(int(tok))
    walk(data)
    return sorted(uids)


def build_uid_set(uids):
    # [1,2,3,7,10,11] -> '1:3,7,10:11'
    if not uids:
        return ''
    ranges = []
    start = prev = uids[0]
    for u in uids[1:]:
        if u == prev + 1:
            prev = u
        else:
            ranges.append((start, prev))
            start = prev = u
    ranges.append((start, prev))
    return ','.join(str(a) if a == b else '%d:%d' % (a, b) for a, b in ranges)


def fetch_peek_batch(imap, uids):
    # UID FETCH тел с BODY.PEEK (не ставит \Seen) + FLAGS + INTERNALDATE
    # -> [(uid, flags_str, internaldate, raw_bytes), ...]
    typ, data = imap.uid('FETCH', build_uid_set(uids),
                         '(UID FLAGS INTERNALDATE BODY.PEEK[])')
    if typ != 'OK':
        raise imaplib.IMAP4.error('UID FETCH: %r' % (data,))
    out = []
    for item in data:
        if not isinstance(item, tuple) or len(item) < 2:
            continue
        header, raw = item[0], item[1]
        h = header.decode('ascii', 'replace') if isinstance(header, bytes) else str(header)
        mu = re.search(r'UID (\d+)', h)
        if not mu:
            sys.stderr.write('unparsed FETCH header: %.200s\n' % h)
            continue
        fm = re.search(r'FLAGS \(([^)]*)\)', h)
        dm = re.search(r'INTERNALDATE "([^"]+)"', h)
        out.append((int(mu.group(1)), fm.group(1) if fm else '',
                    dm.group(1) if dm else None, raw or b''))
    return out


def search_uids_gt(imap, last_uid):
    """UID SEARCH UID (last_uid+1):* — только UID больше водяного знака
    (из mailsync v2_17): инкрементальный проход без перебора всей папки."""
    typ, data = imap.uid("SEARCH", None, "UID", "%d:*" % (last_uid + 1))
    if typ != "OK":
        raise imaplib.IMAP4.error("UID SEARCH: %r" % (data,))
    out = []
    if data and data[0]:
        out = sorted(int(x) for x in _resp_as_bytes(data[0]).split())
    return [u for u in out if u > last_uid]


# ---------------------------------------------------------------- mbox ----

FLAG_MAP = {'\\seen': 'R', '\\answered': 'A', '\\flagged': 'F',
            '\\deleted': 'D', '\\draft': 'T'}


def flags_to_mbox(flags_str):
    return ''.join(sorted(FLAG_MAP.get(f.strip().lower(), '') for f in flags_str.split()))


def mbox_message(raw, flags_str, internaldate, folder_label=None, add_header=True):
    # RFC822 bytes -> mailbox.mboxMessage (флаги, From_ = INTERNALDATE в UTC)
    msg = mailbox.mboxMessage(raw)
    msg.set_flags(flags_to_mbox(flags_str))
    dt = parse_internaldate(internaldate or '')
    if dt is not None:
        msg.set_from('MAILER-DAEMON', time.gmtime(calendar.timegm(dt.utctimetuple())))
    if add_header:
        from email.header import Header
        if folder_label is not None:
            try:
                msg['X-Y360-Folder'] = Header(folder_label, 'utf-8').encode()
            except Exception:
                pass
        if internaldate:
            try:
                msg['X-Y360-Internaldate'] = internaldate
            except Exception:
                pass
    return msg


WIN_RESERVED = {'CON', 'PRN', 'AUX', 'NUL',
                'COM1', 'COM2', 'COM3', 'COM4', 'COM5', 'COM6', 'COM7',
                'COM8', 'COM9', 'LPT1', 'LPT2', 'LPT3', 'LPT4', 'LPT5',
                'LPT6', 'LPT7', 'LPT8', 'LPT9'}


def folder_safe_path(name, max_len=100):
    # имя IMAP-папки (юникод) -> безопасный путь по сегментам '/'
    parts = []
    for seg in name.split('/'):
        seg = seg.replace('\\', '_').replace('/', '_')
        seg = re.sub(r'[<>:"|?*\x00-\x1f]', '_', seg)
        seg = seg.strip().rstrip('.')
        # зарезервированные имена Windows (CON.mbox создать нельзя):
        # проверяем базу до первой точки и префиксные совпадения (CON1)
        base = seg.split('.')[0].upper()
        if base in WIN_RESERVED or (base[:3] in ('COM', 'LPT')
                                    and base[3:].isdigit()):
            # '_' перед первой точкой: база до точки должна перестать быть
            # зарезервированной (con.2025 -> con_.2025)
            dot = seg.find('.')
            seg = seg[:dot] + '_' + seg[dot:] if dot >= 0 else seg + '_'
        if len(seg) > max_len:
            seg = seg[:max_len]
        parts.append(seg or '_')
    return os.path.join(*parts)


DEFAULT_EXCLUDE = {'trash', 'junk', 'spam', 'корзина', 'спам',
                   'deleted messages', 'deleted items'}


def folder_excluded(decoded_name, extra):
    # исключение по leaf-имени или полному пути (без регистра)
    norm = decoded_name.strip().lower()
    leaf = norm.split('/')[-1].strip()
    if norm in DEFAULT_EXCLUDE or leaf in DEFAULT_EXCLUDE:
        return True
    for ex in extra:
        exl = ex.strip().lower()
        if exl and (exl == leaf or exl == norm or norm.startswith(exl + '/')):
            return True
    return False


# ------------------------------------------------------------ состояние ----

def state_path_for(state_root, login):
    return os.path.join(state_root, '%s.json' % login.replace('@', '_'))


def load_state(state_root, login):
    path = state_path_for(state_root, login)
    if os.path.isfile(path):
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                return json.load(fh)
        except (OSError, ValueError):
            pass
    return {}


VAULT_VERSION = 'v1.30'


def save_state(state_root, login, data):
    os.makedirs(state_root, exist_ok=True)
    path = state_path_for(state_root, login)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
        fh.flush()
        os.fsync(fh.fileno())  # checkpoint переживает жёсткое прерывание процесса
    # на SMB os.replace может упасть Access denied, если файл на миг занят
    # другим процессом или антивирусом: 3 попытки с паузами
    for attempt in range(3):
        try:
            os.replace(tmp, path)
            break
        except OSError as e:
            if attempt == 2:
                raise
            time.sleep([0.5, 1.0][attempt])


class ErrorsLog:
    """Список-совместимый журнал ошибок: каждая строка сразу на диск (append+flush
    под локом). Идея из mailsync v2_14: CSV, собранный в памяти и записанный в
    конце прогона, терялся при прерывании процесса."""

    def __init__(self, path=None):
        self.path = path
        self.lock = threading.Lock()
        self.rows = 0
        self._header = False
        if path:
            try:
                os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
                self._header = os.path.isfile(path) and os.path.getsize(path) > 0
            except OSError:
                self._header = False

    def append(self, row):
        with self.lock:
            self.rows += 1
            if not self.path:
                return
            try:
                new_file = not self._header
                with open(self.path, 'a', encoding='utf-8-sig', newline='') as fh:
                    w = csv.writer(fh, delimiter=';')
                    if new_file:
                        w.writerow(['time', 'login', 'folder', 'uid', 'error'])
                        self._header = True
                    w.writerow(row)
                    fh.flush()
            except OSError:
                pass


# ------------------------------------------------------------ выгрузка ----

def backup_folder(conn_box, reconnect, folder_mutf7, out_path, fstate, cfg, log,
                  full=False, dry=False, errlog=None, login='', prog=None,
                  save_cb=None, stop=None):
    """Копирует одну папку (v1.2 — механика из mailsync v2_17):
    инкрементальный UID-поиск, периодический полный рескан, ретраи батча
    с переподключением, адаптивный размер батча по байтам, failed_uids.
    conn_box — {'imap': conn}; reconnect() переподключает и пишет в conn_box.
    Возвращает dict(copied, exists, vchanged, retried, error, msg)."""
    res = {'copied': 0, 'exists': 0, 'vchanged': False, 'retried': 0,
           'error': None, 'msg': ''}

    # v1.27: пропуск «чистых» папок при частых повторных прогонах.
    # Папка чистая, если прошлый прогон завершился без ошибок и с докопанным
    # окном (fill_mode=False); чистый дольше VAULT_SKIP_H часов — пропускаем
    # без SELECT/SEARCH. Полный рескан (VAULT_FULL_RESCAN_H) и --full/--dry
    # всегда игнорируют пропуск. Новые письма в пропущенных папках докопаются
    # после истечения окна (или ночным прогоном).
    skip_h = int(cfg.get('VAULT_SKIP_H', 0) or 0)
    clean_ts = fstate.get('clean_ts')
    rescan_h_s = int(cfg.get('VAULT_FULL_RESCAN_H', 24))
    full_due = (rescan_h_s > 0
                and (time.time() - (fstate.get('last_full') or 0)
                     >= rescan_h_s * 3600))
    if (skip_h > 0 and not full and not dry and clean_ts and not full_due
            and time.time() - clean_ts < skip_h * 3600):
        res['skipped'] = True
        log('%s | %s | skip (clean %.1fh ago)'
            % (login, imap_utf7_decode(folder_mutf7),
               (time.time() - clean_ts) / 3600.0))
        return res

    def cur():
        return conn_box['imap']

    ok, exists, uv = select_with_validity(cur(), folder_mutf7)
    if not ok:
        res['error'] = 'SELECT не удался'
        return res
    res['exists'] = exists

    decoded = imap_utf7_decode(folder_mutf7)
    prev_uv = fstate.get('uidvalidity')
    res['vchanged'] = bool(prev_uv and uv and prev_uv != uv)

    if res['vchanged'] or full:
        if res['vchanged']:
            log('    %s: UIDVALIDITY %s -> %s, recopying folder'
                % (decoded, prev_uv, uv))
        fstate.clear()
        if os.path.exists(out_path):
            open(out_path, 'wb').close()

    last_uid = int(fstate.get('last_uid', 0))
    existing_count = int(fstate.get('count', 0))
    failed = {int(u) for u in fstate.get('failed_uids', [])
              if isinstance(u, (int, float)) and int(u) > 0}
    # v1.28: счётчик попыток на сбойное письмо; исчерпал VAULT_FAIL_ATT —
    # письмо уходит из очереди навсегда (skip-permanent в vault_errors.csv)
    atts = {str(int(k)): int(v)
            for k, v in (fstate.get('failed_attempts') or {}).items()
            if str(k).lstrip('-').isdigit()}
    fail_att = int(cfg.get('VAULT_FAIL_ATT', 5) or 5)
    permanent = {int(s) for s, a in atts.items() if a >= fail_att}
    failed -= permanent

    # reconcile: mbox-файл удалили/опустошили при непустом checkpoint —
    # сбрасываем и пересканируем папку целиком
    if last_uid > 0 and (not os.path.exists(out_path)
                         or os.path.getsize(out_path) == 0):
        log('    %s: mbox missing/empty with non-empty checkpoint — full rescan'
            % decoded)
        fstate.clear()
        last_uid = 0
        existing_count = 0
        failed = set()

    rescan_h = int(cfg.get('VAULT_FULL_RESCAN_H', 24))
    full_search = (last_uid <= 0 or rescan_h <= 0
                   or (time.time() - (fstate.get('last_full') or 0)
                       > rescan_h * 3600))

    todo = []
    sync_days = int(cfg.get('MAIL_SYNC_DAYS', 0))
    if full_search:
        if sync_days > 0:
            # быстрый старт: только последние MAIL_SYNC_DAYS дней (по INTERNALDATE)
            typ, data = cur().uid('SEARCH', None, 'SINCE', since_str(sync_days))
            if typ != 'OK':
                res['error'] = 'SEARCH SINCE failed: %r' % (data,)
                return res
        else:
            typ, data = cur().uid('SEARCH', None, 'ALL')
            if typ != 'OK':
                res['error'] = 'SEARCH failed: %r' % (data,)
                return res
        in_window = uids_from_search(data)
        todo = [u for u in in_window if u > last_uid]
        fstate['last_full'] = time.time()
        fstate['window_days'] = sync_days
        fstate['server_total'] = exists          # полный счётчик папки (EXISTS)
        if sync_days > 0:
            fstate['window_total'] = len(in_window)  # счётчик в окне
    else:
        todo = search_uids_gt(cur(), last_uid)
    if failed:
        todo = sorted(set(todo) | failed)

    if dry:
        res['msg'] = 'новых к копированию: %d' % len(todo)
        return res

    batch_retries = max(1, int(cfg.get('BATCH_RETRIES', 3)))
    recon_delay = max(0, int(cfg.get('RECONNECT_DELAY', 5)))
    fail_abort = max(1, int(cfg.get('VAULT_FAIL_ABORT', 50)))
    chunk_bytes_limit = max(1, int(cfg.get('CHUNK_MAX_BYTES', 33554432)))
    chunk_min = max(1, int(cfg.get('FETCH_CHUNK_MIN', 4)))
    msz = int(fstate.get('max_size') or 0)
    # граница по самому крупному известному письму папки:
    # 16 x 25 МБ в памяти недопустимо — батч сжимается
    ceiling = chunk_size = int(cfg.get('FETCH_CHUNK', 16))
    if msz:
        ceiling = chunk_size = max(1, min(chunk_size, chunk_bytes_limit // msz))
    # после reconnect не начинаем заново с 1: продолжаем с сохранённого
    saved_chunk = int(fstate.get('chunk') or 0)
    if saved_chunk:
        chunk_size = max(1, min(saved_chunk, ceiling))

    if not todo:
        # пустая папка (или всё уже скопировано): файл не создаём (v1.15)
        fstate.update({'uidvalidity': uv, 'last_uid': last_uid,
                       'count': existing_count, 'server_total': exists,
                       'updated': datetime.now().isoformat(timespec='seconds')})
        if failed:
            fstate['failed_uids'] = sorted(failed)
        # v1.27: окно докопано и ошибок нет — метка чистой папки для skip
        _wt = int(fstate.get('window_total', 0) or 0)
        if ((not _wt or existing_count >= _wt) and not failed
                and (stop is None or not stop.is_set())):
            fstate['clean_ts'] = time.time()
            if save_cb is not None:
                save_cb()
        return res

    res['total'] = len(todo)
    res['processed'] = 0
    res['bytes'] = 0
    # два режима отображения (v1.19): заливка — от полного объёма окна
    # (N = count в mbox + скопировано, M = window_total), инкремент
    # (окно докопано) — только изменения этого прогона
    wt = int(fstate.get('window_total', 0) or 0)
    fill_mode = wt > 0 and existing_count < wt
    disp_total = wt if fill_mode else len(todo)
    # весь путь до листа (INBOX/2026/09/...): папку юзера создаёт
    # backup_user, но вложенные уровни нужны до открытия mbox (v1.26)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    mb = mailbox.mbox(out_path)
    consec_fail = 0
    # индикатор прогресса (v1.7): раз в VAULT_PROGRESS_EVERY писем и не чаще
    # VAULT_PROGRESS_SEC секунд — чтобы большие папки не молчали по полчаса
    prog_every = max(1, int(cfg.get('VAULT_PROGRESS_EVERY', 500)))
    prog_sec = max(1, int(cfg.get('VAULT_PROGRESS_SEC', 60)))
    prog_bytes = 0
    prog_t0 = time.time()
    prog_next_n = prog_every
    prog_next_t = prog_t0 + prog_sec
    show_prog = len(todo) >= prog_every
    try:
        i = 0
        while i < len(todo):
            if stop is not None and stop.is_set():
                # прерывание: state уже сохранён после прошлого батча,
                # поэтому перезапуск продолжит ровно с этой точки
                res['error'] = 'interrupted by user (processed %d/%d)' % (
                    i, len(todo))
                mb.flush()
                return res
            chunk = todo[i:i + chunk_size]
            fetched = {}
            batch_failed = set()
            attempt = 0
            while True:
                try:
                    for uid, flags_s, idate, raw in fetch_peek_batch(cur(), chunk):
                        fetched[uid] = (flags_s, idate, raw)
                    break
                except (imaplib.IMAP4.abort, OSError) as e:
                    if is_conn_err(e):
                        # ретрай батча: переподключение только источника,
                        # повтор этого же батча (адаптивный backoff)
                        attempt += 1
                        if attempt > batch_retries:
                            for uid in chunk:
                                if uid not in fetched:
                                    failed.add(uid)
                                    batch_failed.add(uid)
                            res['msg'] = 'try %d/%d' % (batch_retries, batch_retries)
                            res['error'] = ('FETCH %s: %s (gave up after %d'
                                            ' attempts, %d queued)'
                                            % (decoded, e, batch_retries, len(failed)))
                            mb.flush()
                            return res
                        log('%s | %s | retry: batch FETCH failed (%s) '
                            '(try %d/%d) (%d/%d messages), %.1f MB'
                            % (login, decoded, errstr(e)[:80], attempt,
                               batch_retries, i, len(todo),
                               prog_bytes / 1048576.0))
                        reconnect()
                        ok2, _n, _v = select_with_validity(cur(), folder_mutf7)
                        if ok2:
                            time.sleep(recon_delay * attempt)
                        continue
                    # не транспорт (проблемное письмо/сервер) — по одному:
                    conn_dead = False
                    for uid in chunk:
                        if conn_dead:
                            failed.add(uid)
                            batch_failed.add(uid)
                            continue
                        try:
                            got = fetch_peek_batch(cur(), [uid])
                            if got:
                                fetched[uid] = (got[0][1], got[0][2], got[0][3])
                        except (imaplib.IMAP4.abort, OSError) as e2:
                            if isinstance(e2, imaplib.IMAP4.abort):
                                conn_dead = True
                            failed.add(uid)
                            batch_failed.add(uid)
                            log('    [WARN] %s uid=%d: will retry on next run (%s)'
                                % (decoded, uid, e2))
                            if errlog is not None:
                                errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'),
                                               login, decoded, uid, str(e2)[:200]))
                    if not fetched:
                        res['msg'] = 'try 1/%d' % batch_retries
                        res['error'] = 'FETCH %s: %s (%d queued)' % (
                            decoded, e, len(failed))
                        mb.flush()
                        return res
                    break  # частичный успех fallback — продолжаем с fetched
            chunk_bytes = 0
            for uid in chunk:
                if uid not in fetched:
                    if uid not in batch_failed:
                        failed.discard(uid)  # письма нет на сервере — забыть
                    continue
                flags_s, idate, raw = fetched[uid]
                chunk_bytes += len(raw)
                if not raw.strip():
                    failed.discard(uid)
                    continue
                try:
                    mb.add(mbox_message(raw, flags_s, idate,
                                        folder_label=decoded, add_header=True))
                except (OSError, ValueError) as e:
                    failed.add(uid)
                    batch_failed.add(uid)
                    log('    [WARN] %s uid=%d: not written to mbox (%s)' % (decoded, uid, e))
                    if errlog is not None:
                        errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'),
                                       login, decoded, uid, errstr(e)[:200]))
                    continue
                res['copied'] += 1
                if uid in failed:
                    res['retried'] += 1
                    failed.discard(uid)
                if len(raw) > msz:
                    msz = len(raw)
                    fstate['max_size'] = msz
            if len(failed) and failed != batch_failed and not batch_failed:
                consec_fail = 0
            if batch_failed:
                consec_fail += 1
                # счётчик подряд идущих батчей со сбоями: отсечка
                # fail_abort // chunk_size батчей (при chunk 16 — 3 батчей)
                if consec_fail >= fail_abort // max(1, chunk_size):
                    fstate['err'] = 'сбои писем: %d, остаток не выжжен' % len(failed)
                    fstate['err_ts'] = datetime.now().isoformat(timespec='seconds')
                    res['error'] = ('FETCH %s: слишком много сбоев подряд (%d),'
                                    ' остаток папки — на следующий прогон'
                                    % (decoded, len(failed)))
                    mb.flush()
                    return res
            else:
                consec_fail = 0
            fstate['last_uid'] = chunk[-1]
            fstate['count'] = existing_count + res['copied']
            fstate['uidvalidity'] = uv
            fstate['server_total'] = exists
            fstate['updated'] = datetime.now().isoformat(timespec='seconds')
            if failed:
                died = set()
                for u in sorted(failed):
                    a = atts.get(str(u), 0) + 1
                    if a >= fail_att:
                        died.add(u)
                        atts.pop(str(u), None)
                        log('%s | %s | skip-permanent: uid=%d (gave up after %d attempts)'
                            % (login, decoded, u, fail_att))
                        if errlog is not None:
                            errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'),
                                           login, decoded, str(u),
                                           'skipped-permanent'))
                    else:
                        atts[str(u)] = a
                if failed - died:
                    fstate['failed_uids'] = sorted(failed - died)
                    fstate['failed_attempts'] = {
                        s: a for s, a in atts.items()
                        if int(s) in failed and int(s) not in died}
                elif 'failed_uids' in fstate:
                    fstate.pop('failed_uids', None)
                    fstate.pop('failed_attempts', None)
            elif 'failed_uids' in fstate:
                fstate.pop('failed_uids', None)
            mb.flush()
            prog_bytes += chunk_bytes
            if show_prog and (i + len(chunk) >= prog_next_n
                              or time.time() >= prog_next_t):
                elapsed = max(time.time() - prog_t0, 0.1)
                if prog is not None:
                    d = i + len(chunk)
                    prog(login, decoded,
                         existing_count + d if fill_mode else d, disp_total,
                         prog_bytes, d / elapsed)
                else:
                    # фоллбек при VAULT_THREADS>1: с email и папкой
                    d = i + len(chunk)
                    n = existing_count + d if fill_mode else d
                    log('%s | %s | %d/%d messages (%d%%), %.1f MB, %.1f msg/s'
                        % (login, decoded, n, disp_total,
                           100 * n // max(disp_total, 1),
                           prog_bytes / 1048576.0,
                           d / elapsed))
                prog_next_n = i + len(chunk) + prog_every
                prog_next_t = time.time() + prog_sec
            # водяной знак на диске после каждого батча (v1.9): прерывание
            # в любой момент не даёт дублей и не теряет прогресс
            fstate['chunk'] = chunk_size
            if save_cb is not None:
                save_cb()
            # адаптивный размер батча по объёму тел прошлого батча
            if chunk_bytes > chunk_bytes_limit and chunk_size > chunk_min:
                chunk_size = max(chunk_min, chunk_size // 2)
            elif chunk_bytes < chunk_bytes_limit // 8 and chunk_size < ceiling:
                chunk_size = min(ceiling, chunk_size * 2)
            delay = int(cfg.get('FOLDER_DELAY_MS', 0))
            if delay and i + chunk_size < len(todo):
                time.sleep(delay / 1000.0)
            i += len(chunk)
            res['processed'] = i
            res['bytes'] = prog_bytes
            res['sec'] = max(time.time() - prog_t0, 0.1)
        # финальная строка папки — всегда, независимо от таймера (v1.15)
        if res['total']:
            d = res['processed']
            n = existing_count + d if fill_mode else d
            if res['error']:
                tryinfo = ' (%s)' % res['msg'] if res.get('msg') else ''
                log('%s | %s | fail: %s%s (%d/%d messages), %.1f MB'
                    % (login, decoded, str(res['error'])[:60], tryinfo,
                       n, disp_total, res['bytes'] / 1048576.0))
            else:
                log('%s | %s | %d/%d messages (done), %.1f MB'
                    % (login, decoded, n, disp_total,
                       res['bytes'] / 1048576.0))
        # v1.27: чистая папка (без ошибок и недокачки) — метка для skip;
        # save_cb сразу, чтобы clean_ts попал в state на диске
        if (not res['error'] and not failed and not fill_mode
                and (stop is None or not stop.is_set())):
            fstate['clean_ts'] = time.time()
            if save_cb is not None:
                save_cb()
        else:
            fstate.pop('clean_ts', None)
    finally:
        try:
            mb.close()
        except Exception:
            pass
    return res


def vault_dirs(cfg):
    """Список каталогов выгрузки: BACKUP_DIR — один путь или несколько
    через ';'. Первый элемент — основной (state, журнал ошибок)."""
    raw = cfg.get('_VAULT_DIRS') or cfg.get('BACKUP_DIR') or ''
    dirs = []
    for d in str(raw).split(';'):
        d = d.strip().rstrip('\\/')
        if d and d not in dirs:
            dirs.append(d)
    return dirs


def dir_for_mailbox(login, cfg, default_root):
    """Каталог выгрузки для ящика (v1.30, два и более томов в BACKUP_DIR):
    1) каталог, где уже есть папка этого ящика (append-only продолжается там же);
    2) первый каталог со свободным местом >= VAULT_MIN_FREE_GB;
    3) fallback — основной каталог. Так новые ящики уходят на второй том,
    а существующие продолжают писаться на своих местах без переноса."""
    dirs = vault_dirs(cfg) or [default_root]
    if len(dirs) <= 1:
        return default_root
    for d in dirs:
        if os.path.isdir(os.path.join(d, login)):
            return d
    min_free = int(cfg.get('VAULT_MIN_FREE_GB', 100) or 0)
    for d in dirs:
        try:
            if shutil.disk_usage(d).free >= min_free * (1024 ** 3):
                return d
        except OSError:
            continue
    return dirs[0] or default_root


def backup_user(login, cfg, tm, out_root, state_root, log, full=False, dry=False,
                errlog=None, prog=None, stop=None):
    # выгружает один ящик; возвращает (status, rows)
    if stop is not None and stop.is_set():
        return ('skipped', [])
    conn_box = {'imap': connect_yandex(tm, login, cfg)}

    def reconnect():
        old = conn_box['imap']
        if old is not None:
            try:
                old.logout()
            except Exception:
                pass
        conn_box['imap'] = connect_yandex(tm, login, cfg)
        return conn_box['imap']

    batch_retries = max(1, int(cfg.get('BATCH_RETRIES', 3) or 3))
    try:
        # LIST тоже может упасть на мёртвом соединении — ретрай с reconnect
        folders = None
        for lattempt in range(batch_retries):
            try:
                folders = list_folders(conn_box['imap'])
                break
            except (imaplib.IMAP4.abort, OSError) as le:
                if lattempt == batch_retries - 1 or not is_conn_err(le):
                    raise
                log('%s | retry: LIST failed (%s); reconnecting, attempt %d/%d'
                    % (login, errstr(le)[:60], lattempt + 1, batch_retries))
                try:
                    reconnect()
                except Exception as e2:  # noqa: BLE001
                    log('%s | reconnect failed: %s' % (login, str(e2)[:80]))
                time.sleep(max(1, int(cfg.get('RECONNECT_DELAY', 5))) * (lattempt + 1))
        if folders is None:
            folders = []
        log('%s: %d folders' % (login, len(folders)))
        exclude = [x.strip() for x in str(cfg.get('EXCLUDE_FOLDERS', '')).split(',')
                   if x.strip()]
        keep = []
        for name, flags, _delim in folders:
            dec = imap_utf7_decode(name)
            if '\\Noselect' in flags:
                continue
            # страховка к флагам: дети системных папок не наследуют \Trash/\Junk,
            # но сервер может отдать мусорную папку без флага — режем и по имени
            if {'\\Trash', '\\Junk'} & flags:
                continue
            if folder_excluded(dec, exclude):
                continue
            # на сервер имя уходит в mUTF-7 (v1.6): imaplib принимает только
            # ASCII, кириллица в декодированном виде падает UnicodeEncodeError
            keep.append((name, dec))
        if dry:
            for _n, dec in keep:
                log('    folder: %s' % dec)
            return 'ok', [(dec, 0, 0, 0, 0, '') for _n, dec in keep]

        out_user = os.path.join(out_root, login)
        os.makedirs(out_user, exist_ok=True)
        st = load_state(state_root, login)
        rows = []
        ok_all = True

        def save_cb():
            save_state(state_root, login, st)

        for name, dec in keep:
            if stop is not None and stop.is_set():
                break
            out_path = os.path.join(out_user, folder_safe_path(dec)) + '.mbox'
            fstate = st.setdefault(dec, {})
            fattempt = 0
            while True:
                try:
                    res = backup_folder(conn_box, reconnect, name, out_path, fstate,
                                        cfg, log, full=full, errlog=errlog, login=login,
                                        prog=prog, save_cb=save_cb, stop=stop)
                    break
                except (imaplib.IMAP4.error, imaplib.IMAP4.abort, OSError) as e:
                    # соединение умерло (SELECT/RESPONSE), а не ошибка данных:
                    # переподключаемся и перепробуем папку (state не пострадал)
                    if is_conn_err(e) and fattempt < batch_retries:
                        fattempt += 1
                        log('%s | %s | retry: connection died (%s); '
                            'reconnecting, attempt %d/%d'
                            % (login, dec, errstr(e)[:80], fattempt,
                               batch_retries))
                        try:
                            reconnect()
                        except Exception as e2:  # noqa: BLE001
                            log('%s | %s | reconnect failed: %s'
                                % (login, dec, str(e2)[:80]))
                        time.sleep(max(1, int(cfg.get('RECONNECT_DELAY', 5))) * fattempt)
                        continue
                    log('%s | %s | fail: %s' % (login, dec, errstr(e)[:100]))
                    rows.append((dec, 0, '', '', 0, errstr(e)[:120]))
                    if prog is not None:
                        prog(login, dec, 0, 0, 0, 0, final=True,
                             status='fail: %s' % errstr(e)[:40])
                    ok_all = False
                    if errlog is not None:
                        errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'),
                                       login, dec, '', errstr(e)[:200]))
                    break
            rows.append((dec, res['copied'], res['exists'],
                         int(res['vchanged']), res['retried'],
                         res['error'] or ''))
            if res['error']:
                ok_all = False
            if prog is not None:
                processed = res.get('processed', res['copied'])
                total = res.get('total', processed) or processed
                rate = processed / max(res.get('sec', 0.1), 0.1) if processed else 0
                if res['error']:
                    prog(login, dec, processed, total, res.get('bytes', 0), 0,
                         final=True, status='fail: %s' % str(res['error'])[:40])
                else:
                    prog(login, dec, processed, total, res.get('bytes', 0), rate,
                         final=True, status='done')
            # папки в консоли не перечисляем (только количество в заголовке
            # ящика); движения видны в прогресс-строках, полный список — в CSV
            save_cb()
        save_state(state_root, login, st)
        return ('ok' if ok_all else 'partial'), rows
    finally:
        try:
            conn_box['imap'].logout()
        except Exception:
            pass


# --------------------------------------------------------------- списки ----

def save_mailboxes_csv(path, emails, domain):
    # Список ящиков в формате users_sync (y360_users.csv): заголовок
    # 'nickname;include', логин без домена (если домен совпадает), иначе
    # полный email. Дальнейшие прогоны берут список из файла.
    import csv as _csv
    seen, rows = set(), []
    for email in emails:
        email = (email or '').strip().lower()
        if not email or '@' not in email or email in seen:
            continue
        seen.add(email)
        nick = email.split('@')[0] if email.endswith('@' + domain) else email
        rows.append((nick, 'true'))
    rows.sort()
    with open(path, 'w', encoding='utf-8-sig', newline='') as fh:
        w = _csv.writer(fh, delimiter=';')
        w.writerow(['nickname', 'include'])
        w.writerows(rows)
    return len(rows)


def mailboxes_from_csv(path, domain):
    # список email из CSV вида y360_users.csv (login|email[,include])
    out = {}

    def add(key, inc):
        if not inc or not key:
            return
        key = key.strip().lower()
        if not key:
            return
        out[key if '@' in key else '%s@%s' % (key, domain)] = True

    with open(path, 'r', encoding='utf-8-sig', newline='') as fh:
        sample = fh.read(4096)
        fh.seek(0)
        delim = ';' if sample.count(';') > sample.count(',') else ','
        i_login = i_inc = i_email = None
        for row in csv.reader(fh, delimiter=delim):
            cells = [c.strip() for c in row]
            if not any(cells):
                continue
            low = [c.lower() for c in cells]
            if i_login is None:
                if 'login' in low or 'email' in low or 'nickname' in low:
                    i_login = next((i for i, c in enumerate(low)
                                    if c in ('login', 'email', 'nickname', 'username',
                                             'samaccountname', 'userprincipalname')), None)
                    i_email = next((i for i, c in enumerate(low) if c == 'email'), None)
                    i_inc = next((i for i, c in enumerate(low) if c == 'include'), None)
                    if i_login is None:
                        raise RuntimeError('CSV: не найдена колонка login/email/nickname: %s' % path)
                    continue
                i_login, i_inc = 0, 1 if len(cells) > 1 else None
            login = cells[i_login] if i_login is not None and i_login < len(cells) else ''
            inc = True
            if i_inc is not None and i_inc < len(cells):
                inc = cells[i_inc].lower() in ('true', '1', 'yes', 'да', '')
            add(login, inc)
            if i_email is not None and i_email < len(cells):
                add(cells[i_email], inc)
    return sorted(out)


def mailboxes_from_api(org_id, api_token, save_csv=None, domain='example.com'):
    # API 360: GET directory/v1/org/<id>/users (пагинация page/perPage).
    # Токен: статический с правом directory:read_users (Y360_API_TOKEN);
    # подойдёт и YANDEX_MAIL_TOKEN, если у него есть право на directory.
    # save_csv — сохранить список в y360_users.csv (формат users_sync):
    # скрипт самостоятельный, дальнейшие прогоны идут по файлу.
    _domain = [domain]
    if not org_id:
        raise RuntimeError('не задан Y360_ORG_ID (нужен для списка из API 360)')
    if not api_token:
        raise RuntimeError('не задан Y360_API_TOKEN — статический OAuth-токен '
                           'с правом directory:read_users. Либо задай его, '
                           'либо положи y360_users.csv рядом со скриптом')
    base = 'https://api360.yandex.net/directory/v1/org/%s/users' % org_id
    out = []
    page = 1
    while True:
        url = base + '?' + urllib.parse.urlencode({'page': page, 'perPage': 1000})
        body = None
        for attempt in range(3):  # 429/5xx — временные, ретраи с паузой
            req = urllib.request.Request(url)
            req.add_header('Authorization', 'OAuth %s' % api_token)
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    body = json.loads(resp.read().decode('utf-8'))
                break
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(2 + 3 * attempt)
                    continue
                raise RuntimeError('API 360 HTTP %s: %s' % (e.code, e.reason)) from None
        for u in body.get('users') or []:
            email = (u.get('email') or '').strip().lower()
            if not email or '@' not in email:
                continue
            if u.get('isRobot') in (True, 'true', 1):
                continue
            out.append(email)
        if len(body.get('users') or []) < 1000:
            break
        page += 1
    if save_csv:
        n = save_mailboxes_csv(save_csv, out, _domain[0])
        out.append('__SAVED__%s' % save_csv)
        out.append('__SAVED_COUNT__%d' % n)
    return out


# ------------------------------------------------------------------ CLI ----

def int_opt(cfg, key, default):
    try:
        return int(str(cfg.get(key, default)))
    except (TypeError, ValueError):
        return int(default)


def main():
    ap = argparse.ArgumentParser(
        description='Инкрементальный бэкап ящиков Яндекс 360 в mbox (Windows, SMB)')
    ap.add_argument('--env', default='.env')
    ap.add_argument('--users-file', default=None,
                    help='CSV со списком ящиков (login|email[,include]) — вместо API 360')
    ap.add_argument('--only', default=None, help='логины/email через запятую')
    ap.add_argument('--limit', type=int, default=0, help='первые N ящиков (пилот)')
    ap.add_argument('--threads', type=int, default=0, help='параллельных ящиков')
    ap.add_argument('--full', action='store_true', help='перекачать всё заново')
    ap.add_argument('--dry-run', action='store_true',
                    help='проверка доступа, папки и счётчики — без скачивания')
    ap.add_argument('--list', action='store_true',
                    help='только список ящиков (из CSV/API), без сети')
    ap.add_argument('--yes', action='store_true',
                    help='подтвердить прогон больше 50 ящиков')
    args = ap.parse_args()

    cfg = dict(DEFAULTS)
    cfg.update(load_env_file(args.env))

    script_dir = os.path.dirname(os.path.abspath(__file__))
    global log
    log = make_logger(cfg.get('LOG_FILE') or
                      os.path.join(script_dir, 'vault_run.log'))
    # v1.28: одиночный запуск — vault.lock снимает краш-владельца сам
    lock_path = acquire_lock(script_dir)
    if lock_path is None:
        log('lock: another instance is running (vault.lock), exiting')
        return 4
    atexit.register(release_lock, lock_path)

    log('=== y360_mail_vault %s ===' % VAULT_VERSION)

    dirs = vault_dirs(cfg)
    if not dirs:
        log('ERROR: BACKUP_DIR is not set in .env')
        return 2
    # write-probe каждого каталога: недоступный исключаем из списка
    good = []
    for d in dirs:
        try:
            os.makedirs(d, exist_ok=True)
            probe = os.path.join(d, '.write_probe.tmp')
            with open(probe, 'w') as fh:
                fh.write(datetime.now().isoformat())
            os.remove(probe)
            good.append(d)
        except OSError as e:
            log('ERROR: directory %s unavailable or not writable: %s' % (d, e))
    if not good:
        return 2
    cfg['_VAULT_DIRS'] = ';'.join(good)
    if len(good) > 1:
        log('backup dirs (%d): %s' % (len(good), '; '.join(good)))
    root = good[0]
    state_root = os.path.join(root, '.backup_state')

    tm = TokenManager(cfg.get('YANDEX_SERVICE_APP_ID', ''),
                      cfg.get('YANDEX_SERVICE_APP_SECRET', ''),
                      cfg.get('YANDEX_MAIL_TOKEN') or None)

    if args.only:
        mailboxes = [x.strip().lower() for x in args.only.split(',') if x.strip()]
        log('mailboxes from --only: %d' % len(mailboxes))
    else:
        ufile = args.users_file or os.path.join(script_dir, 'y360_users.csv')
        if os.path.isfile(ufile):
            mailboxes = mailboxes_from_csv(ufile, cfg.get('MAIL_DOMAIN', 'example.com'))
            log('mailboxes from CSV %s: %d' % (ufile, len(mailboxes)))
        elif cfg.get('Y360_ORG_ID'):
            api_token = (cfg.get('Y360_API_TOKEN') or cfg.get('YANDEX_MAIL_TOKEN')
                         or '').strip()
            if not api_token:
                log('ERROR: no CSV (%s), and the Y360 API needs a token: '
                    'Y360_API_TOKEN (directory:read_users) or YANDEX_MAIL_TOKEN'
                    % ufile)
                return 2
            mailboxes = mailboxes_from_api(
                cfg['Y360_ORG_ID'], api_token, save_csv=ufile,
                domain=cfg.get('MAIL_DOMAIN', 'example.com'))
            saved_path = saved_n = None
            if len(mailboxes) >= 2 and str(mailboxes[-2]).startswith('__SAVED__'):
                saved_path = str(mailboxes[-2]).split('__SAVED__', 1)[1]
                saved_n = int(str(mailboxes[-1]).split('__SAVED_COUNT__', 1)[1])
                mailboxes = mailboxes[:-2]
            log('mailboxes from Y360 API (org %s): %d' % (cfg['Y360_ORG_ID'], len(mailboxes)))
            if saved_path:
                log('mailbox list saved to %s (%d entries) — future runs load '
                    'it from the file (edit include=false manually)'
                    % (saved_path, saved_n))
        else:
            log('ERROR: mailbox list not found.')
            log('  - no CSV: %s (copy it from users_sync or pass --users-file)' % ufile)
            log('  - or set Y360_ORG_ID + a token in .env (Y360_API_TOKEN with '
                'directory:read_users or YANDEX_MAIL_TOKEN) — the mailbox list will '
                'be fetched from the Y360 API and saved to y360_users.csv')
            return 2
    if args.limit:
        mailboxes = mailboxes[:args.limit]
        log('pilot run: only %d mailboxes (--limit)' % len(mailboxes))
    if args.list:
        for mb in mailboxes:
            print(mb)
        log('total: %d' % len(mailboxes))
        return 0
    if not mailboxes:
        log('ERROR: mailbox list is empty (check include=false in CSV)')
        return 2
    if not args.yes and not args.only and not args.limit and len(mailboxes) > 50:
        log('CANCEL: %d mailboxes > 50. For a pilot use --only/--limit, '
            'for a full run — --yes.' % len(mailboxes))
        return 1

    threads = args.threads or int_opt(cfg, 'VAULT_THREADS', 4)
    win_days = int(cfg.get('MAIL_SYNC_DAYS', 0))
    log('mailboxes %d, threads %d, directory %s%s; window: %s'
        % (len(mailboxes), threads, root, ' [FULL]' if args.full else '',
           ('%d days' % win_days) if win_days > 0 else 'full history'))
    if args.dry_run:
        log('dry-run: access, folders and counters; no message download')

    lock = threading.Lock()
    report = []
    t_start = time.time()
    ok_n = 0
    user_delay = int_opt(cfg, 'USER_DELAY_MS', 500) / 1000.0
    # журнал ошибок пишется строка за строкой (не теряется при прерывании прогона)
    errors_log = ErrorsLog(None if args.dry_run
                           else os.path.join(root, 'vault_errors.csv'))

    def worker(mb):
        if user_delay:
            time.sleep(user_delay * random.random())
        return backup_user(mb, cfg, tm,
                           dir_for_mailbox(mb, cfg, root), state_root, log,
                           full=args.full, dry=args.dry_run,
                           errlog=errors_log, stop=stop)

    stop = threading.Event()
    interrupted = False

    def _sigint(signum, frame):
        # прерывание обрабатываем сигналом, а не исключением: исключение
        # терялось/срабатывало поздно; хендлер гарантированно вызывается
        # в главном потоке. Первое нажатие — мягкая остановка, второе — выход.
        if stop.is_set():
            print('[STOP] immediate exit (state saved after the last '
                  'batch)', flush=True)
            os._exit(130)
        stop.set()
        log('[STOP] interrupting: no new mailboxes/folders will start; '
            'waiting for current batches (up to a minute). One more Ctrl+C '
            '— immediate exit. State is saved after each batch')

    for s in (signal.SIGINT, getattr(signal, 'SIGBREAK', None)):
        if s is None:
            continue
        try:
            signal.signal(s, _sigint)
        except (OSError, ValueError, RuntimeError):
            pass
    # без `with`: его __exit__ делает shutdown(wait=True) без отмены очереди,
    # и процесс докачивал бы ВСЕ ящики вместо немедленного прерывания
    ex = ThreadPoolExecutor(max_workers=max(1, threads))
    futures = {ex.submit(worker, mb): mb for mb in mailboxes}
    try:
        for fut in as_completed(futures):
            mb = futures[fut]
            try:
                status, rows = fut.result()
            except Exception as e:  # noqa: BLE001
                log('%s: [FAIL] %r' % (mb, e))
                with lock:
                    report.append((mb, '', '', '', errstr(e)[:200]))
                continue
            if status == 'skipped':
                continue
            if status == 'ok':
                ok_n += 1
            with lock:
                for r in rows:
                    report.append((mb,) + tuple(r))
    except KeyboardInterrupt:
        if stop.is_set():
            # второй Ctrl+C: немедленный выход, не дожидаясь текущих батчей
            log('[STOP] second interrupt: immediate exit. '
                'state saved after the last batch, report not written')
            try:
                print(_prog['last'], end='', flush=True) if _prog.get('last') else None
            except Exception:  # noqa: BLE001
                pass
            os._exit(130)
        # первый Ctrl+C: флаг для воркеров (проверяют после каждого батча),
        # отмена незапущенных ящиков, текущий батч дожимается (до минуты)
        stop.set()
        interrupted = True
        log('[STOP] interrupting: no new mailboxes/folders will start; '
            'waiting for current batches (up to a minute). Second Ctrl+C '
            '— immediate exit. State is saved after each batch')
    finally:
        for f in futures:
            f.cancel()
        # wait=False: не блокируемся; оставшиеся потоки сами завершатся
        # сразу после текущего батча (проверяют stop), process-выход дождётся их
        ex.shutdown(wait=False)

    stamp = datetime.now().strftime('%Y%m%d_%H%M')
    report_path = os.path.join(root, 'vault_report_%s.csv' % stamp)
    try:
        with open(report_path, 'w', encoding='utf-8-sig', newline='') as fh:
            w = csv.writer(fh, delimiter=';')
            w.writerow(['login', 'folder', 'copied', 'exists_total',
                        'uidvalidity_changed', 'retried', 'error'])
            for r in report:
                w.writerow(r)
    except OSError as e:
        report_path = '(not written: %s)' % e

    total_copied = 0
    for r in report:
        try:
            total_copied += int(r[2] or 0)
        except (TypeError, ValueError):
            pass
    log('==== Summary ====')
    dur = time.time() - t_start
    rc = 130 if interrupted else 0
    if interrupted:
        log('run interrupted by user; the next run will resume from the '
            'last saved points (no duplicates)')
    log('mailboxes %d, ok %d, folders in report %d, copied this run %d, '
        '%.1f min (%.1f msg/s) -> %s'
        % (len(mailboxes), ok_n, len(report), total_copied, dur / 60.0,
           total_copied / max(dur, 0.1), report_path))
    return rc if interrupted else (0 if ok_n == len(mailboxes) else 2)


if __name__ == '__main__':
    sys.exit(main())
