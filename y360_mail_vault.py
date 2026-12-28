#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
y360_mail_vault.py — инкрементальный бэкап почтовых ящиков Яндекс 360 в mbox.

Среда: сервер Windows без Docker; выгрузка на SMB-ресурс (UNC-путь).
Схема доступа:
  token-exchange сервисного приложения (токен на 1 ч на ящик) ->
  IMAP XOAUTH2 imap.yandex.ru (с обязательным IMAP ID до аутентификации) ->
  инкрементальная докачка по UID -> <BACKUP_DIR>\<email>\<папки>.mbox.

Свойства:
  - письма байт-в-байт (RFC822), флаги R/A/F/D/T, INTERNALDATE
    (в From_-строке — UTC, точное значение с поясом — в X-Y360-Internaldate);
  - иерархия папок; исходная папка письма — в заголовке X-Y360-Folder;
  - ящики не помечаются прочитанными (FETCH BODY.PEEK);
  - инкремент по UID, контроль UIDVALIDITY (смена — прежняя копия
    сохраняется как отдельная генерация, ничего не удаляется);
  - отказоустойчивая запись батча: intent-журнал перед записью,
    flush+fsync, checkpoint state, восстановление незавершённой операции
    при следующем запуске (v1.32);
  - классификация ошибок: транспорт/недоступность/ограничение частоты —
    ретраи; авторизация и файловая система — без переподключения (v1.33);
  - после переподключения папка выбирается заново с проверкой
    UIDVALIDITY; смена — прерывает операцию (генерация, v1.33);
  - опциональная оценка RFC822.SIZE перед батчем (VAULT_SIZE_PRESCAN,
    v1.33): жёсткое ограничение объёма батча вместо оценки по max_size;
  - STATE_DIR — независимый каталог state; контролируемый перенос прежнего
    state копией, оригиналы остаются (v1.34);
  - закрепление ящиков за томами (placement.json): ящик копируется только
    на назначенный том, недоступность тома — пропуск с ошибкой, перенос не
    выполняется; архивы одного ящика на 2+ томах — ручной разбор (v1.34);
  - реестр путей папок (<login>.paths.json): стабильные хеш-суффиксы против
    коллизий имён (замены, обрезка, регистр, длинные пути); существующие
    mbox не переименовываются (v1.34);
  - периодическая проверка свободного места (VAULT_SPACE_CHECK_EVERY):
    том с нарушенным резервом не используется, заполнение диска корректно
    останавливает папку без порчи данных (v1.34);
  - список ящиков: CSV (ручное управление) и/или автообновление из API 360
    актуальным методом «Состав организации (v2)» (USERS_AUTO_REFRESH,
    --refresh-users): новые сотрудники добавляются, ручные исключения
    сохраняются, email переименовывается по стабильному id, заблокированные/
    уволенные/отсутствующие в API не бэкапятся (архивы не удаляются),
    CSV не заменяется при неполном ответе API (v1.35);
  - удалённые/переименованные письма не отслеживаются (append-only — для
    бэкапа "что было" это фича);
  - TLS: проверка сертификата и имени сервера для всех IMAP-соединений,
    единый контекст для основного и резервного хоста (v1.33);
  - секреты (client_secret/access_token/Authorization) в журналы не пишутся (v1.33);
  - только стандартная библиотека Python 3.8+.

Запуск:  python y360_mail_vault.py [--dry-run] [--limit N] [--only a@x,b@y]
         [--users-file y360_users.csv] [--full] [--recreate] [--threads 4]
         [--refresh-users] [--list]
"""

import argparse
import errno
import hashlib
import ssl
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


import logging
from logging.handlers import RotatingFileHandler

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
    'MAIL_DOMAIN': '',                      # опционально: домен для логинов из CSV без @
    'Y360_ORG_ID': '',                 # если CSV нет — взять список из API 360
    # v1.35: автообновление списка ящиков из API 360. 0 = вручную (прежнее
    # поведение): список берётся из y360_users.csv без обращения к API;
    # 1 = при прогоне обновлять CSV, если он старше USERS_REFRESH_H часов
    # (или отсутствует). Ручные исключения include=false сохраняются,
    # архивы отсутствующих сотрудников не удаляются.
    'USERS_AUTO_REFRESH': '0',
    'USERS_REFRESH_H': '24',
    # v1.36: журнал прогона — стандартный logging с ротацией; DEBUG — детали
    'VAULT_LOG_LEVEL': 'INFO',         # INFO или DEBUG (детали батчей/ретраев)
    'VAULT_LOG_MAX_MB': '10',          # размер журнала до ротации (0 = без ротации)
    'VAULT_LOG_BACKUPS': '5',          # число сохраняемых старых журналов
    'DRY_RUN_LOG': '',                 # отдельный журнал --dry-run (пусто = авто)           # часы между обновлениями; 0 = каждый прогон
    # Глубина первичной заливки и полных ресканов, дней: 90 = только последние
    # 90 дней (быстрый старт), 0 = вся история (медленно). Инкремент от водяного
    # знака копирует ВСЁ новое независимо от окна. Изменение глубины — только
    # через --full (сверочный проход; копии сохраняются).
    'MAIL_SYNC_DAYS': '90',
    # Куда писать (UNC сетевого ресурса)
    'BACKUP_DIR': r'\\fileserver\share\y360_mail',
    # v1.34: отдельный каталог JSON-state (не зависит от доступности томов
    # BACKUP_DIR). Пусто — прежнее место <BACKUP_DIR[0]>/.backup_state
    # (совместимость с прежними версиями).
    'STATE_DIR': '',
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
    'VAULT_SIZE_PRESCAN': '0',         # v1.33: предварительная оценка RFC822.SIZE батча (1 = вкл)
    'VAULT_SPACE_CHECK_EVERY': '500',  # v1.34: проверка свободного места раз в N писем (0 = только при старте ящика)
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


_log_level = {'val': logging.INFO}


def make_logger(log_file=None, level='INFO', max_mb=10, backups=5):
    # v1.36: стандартный logging + RotatingFileHandler — потокобезопасно,
    # ротация журнала (VAULT_LOG_MAX_MB/VAULT_LOG_BACKUPS), формат строки
    # прежний: '[дата] сообщение'. BOM (utf-8-sig) — один раз на файл.
    logger = logging.getLogger('y360_mail_vault')
    _log_level['val'] = (logging.DEBUG
                         if str(level or '').strip().upper() == 'DEBUG'
                         else logging.INFO)
    logger.setLevel(_log_level['val'])
    logger.propagate = False
    for h in list(logger.handlers):
        logger.removeHandler(h)
    if log_file:
        try:
            handler = RotatingFileHandler(
                log_file, maxBytes=int(float(max_mb) * 1024 * 1024),
                backupCount=max(0, int(backups)), encoding='utf-8-sig')
            handler.setFormatter(logging.Formatter(
                '%(asctime)s %(message)s', '%Y-%m-%d %H:%M:%S'))
            logger.addHandler(handler)
        except (OSError, ValueError):
            pass

    def log(msg):
        line = '[%s] %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), str(msg))
        with _prog['lock']:
            if _prog['last']:
                # стереть прогресс-строку перед обычной строкой лога
                _prog['out'].write('\r' + ' ' * len(_prog['last']) + '\r')
                _prog['last'] = ''
        print(line, flush=True)
        if logger.handlers:
            try:
                logger.info(str(msg))
            except Exception:  # noqa: BLE001
                pass
    return log


def log_debug(msg):
    # v1.36: DEBUG-детали (VAULT_LOG_LEVEL=DEBUG); по умолчанию — ничего
    if _log_level['val'] > logging.DEBUG:
        return
    log('[DEBUG] %s' % str(msg))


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
        attempts = 4  # 1 основная + 3 ретрая; конфиг-ошибки не ретраятся
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    body = json.loads(resp.read().decode())
                if 'access_token' not in body:
                    # отказ авторизации/конфигурации — не временная ошибка
                    raise RuntimeError('token-exchange отклонён: %r'
                                       % (body.get('error'),))
                return body['access_token'], int(body.get('expires_in', 3600))
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) \
                        and attempt < attempts - 1:
                    time.sleep(backoff_delay(attempt, e.headers))
                    continue
                detail = ''
                try:
                    detail = redact(e.read().decode('utf-8', 'replace')[:300])
                except Exception:
                    pass
                raise RuntimeError('token-exchange HTTP %s: %s'
                                   % (e.code, detail)) from None
            except RuntimeError:
                raise
            except Exception as e:
                if attempt == attempts - 1:
                    raise RuntimeError('token-exchange %s: %s'
                                       % (login, redact(e))) from None
                time.sleep(backoff_delay(attempt, None))

def backoff_delay(attempt, retry_after_headers=None, base=2.0, cap=30.0):
    """v1.33: пауза ретрая HTTP-запроса. Приоритет — Retry-After (секунды,
    ограничение 1..cap); иначе экспоненциальная задержка с jitter."""
    ra = None
    if retry_after_headers is not None:
        try:
            ra = retry_after_headers.get('Retry-After')
        except Exception:
            ra = None
    if ra:
        try:
            return min(cap, max(1.0, float(str(ra).strip())))
        except (TypeError, ValueError):
            pass
    d = base * (2 ** int(attempt))
    return min(cap, d * random.uniform(0.75, 1.25))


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


def _close_quietly(imap):
    # v1.33: неуспешное/заменённое соединение закрывается гарантированно
    try:
        imap.shutdown()
    except Exception:
        pass


def ssl_ctx():
    # v1.33: единый TLS-контекст для основного и резервного IMAP-хоста:
    # проверка сертификата и имени сервера (create_default_context);
    # проверка никогда не отключается, в т.ч. при ошибках подключения
    global _SSL_CTX
    if _SSL_CTX is None:
        _SSL_CTX = ssl.create_default_context()
    return _SSL_CTX


_SSL_CTX = None


def xoauth_connect(host, port, login, token, timeout):
    imap = imaplib.IMAP4_SSL(host, int(port), ssl_context=ssl_ctx(),
                             timeout=int(timeout))
    try:
        _imap_id(imap)
        auth_plain = ('user=%s\x01auth=Bearer %s\x01\x01'
                      % (login, token)).encode()
        caps = {c.decode() if isinstance(c, bytes) else str(c)
                for c in imap.capabilities}
        if 'AUTH=XOAUTH2' in caps:
            imap.authenticate('XOAUTH2', lambda x: auth_plain)
        else:
            _xoauth2_continuation(imap, base64.b64encode(auth_plain).decode())
            imap.state = 'AUTH'
        return imap
    except Exception:
        _close_quietly(imap)  # неаутентифицированное соединение не утекает
        raise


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
                                     ssl_context=ssl_ctx(),
                                     timeout=int(cfg['SOCKET_TIMEOUT']))
            try:
                _imap_id(imap)
                imap.login(login, token)
                log('[WARN] %s: XOAUTH2 failed, fell back to LOGIN (%s)'
                    % (login, host))
                return imap
            except Exception:
                _close_quietly(imap)
                raise
        except Exception as e:  # noqa: BLE001
            last = e
    msg = 'Яндекс (XOAUTH2): %s' % redact(errstr(last))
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
                  "10053", "10054", "10060", "winerror",
                  "failed after reconnect")


_REDACT_RE = re.compile(
    r'(?i)((?:client_?secret|access_?token|refresh_?token|authorization)'
    r'\s*[=:]\s*)[^\s,;&"\']+')
_BEARER_RE = re.compile(r'(?i)(bearer\s+)[A-Za-z0-9._\-]+', )


def redact(s):
    """v1.33: вырезать из строки секреты (client_secret/access_token/
    Authorization/Bearer) — строки ошибок не должны попадать в логи с
    секретами."""
    s = _REDACT_RE.sub(r'\1<redacted>', str(s))
    s = _BEARER_RE.sub(r'\1<redacted>', s)
    return s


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


AUTH_ERR_MARKS = ('authenticationfailed', 'authentication failed',
                  'authentication required', 'invalid credentials',
                  'bad credentials', 'login failed', 'noauth',
                  'unauthorized', 'invalid token', 'xoauth2: no',
                  'user is locked', 'imap access is disabled',
                  'no [auth', 'authorizationfailed')
RATE_ERR_MARKS = ('throttle', 'rate limit', 'too many requests', '429',
                  'overloaded', 'server busy', 'try again later')
UNAVAIL_ERR_MARKS = ('unavailable', 'internal server error',
                     'service is not available')
FS_ERRNO = frozenset([errno.EACCES, errno.EPERM, errno.ENOSPC, errno.EROFS,
                      errno.ENOENT, errno.EMFILE, errno.EIO, errno.EISDIR,
                      errno.ENOTDIR, errno.EXDEV, errno.EDQUOT,
                      errno.ENAMETOOLONG])
FS_TEXT = ('access is denied', 'no space left', 'disk full',
           'permission denied', 'not enough space', 'path not found',
           'the system cannot find', 'directory name is invalid',
           'invalid name', 'quota exceeded', 'file exists')


def is_fs_err(err):
    # v1.33: ошибка файловой системы/диска/SMB-доступа — переподключение
    # к IMAP бессмысленно; запись/файлы не восстанавливаются ретраем сети
    if not isinstance(err, OSError):
        return False
    if err.errno is not None and err.errno in FS_ERRNO:
        return True
    msg = errstr(err).lower()
    return any(t in msg for t in FS_TEXT)


def err_kind(err):
    """v1.33: класс ошибки для выбора реакции:
    'auth' — авторизация/конфигурация (без ретрая),
    'ratelimit' — ограничение частоты (ретрай с экспоненциальной паузой),
    'unavailable' — сервер временно недоступен (ретрай),
    'transport' — транспорт (ретрай с reconnect),
    'fs' — файловая система (без ретрая),
    'imap' — ошибка IMAP-команды (без ретрая),
    'other' — прочее."""
    if is_fs_err(err):
        return 'fs'
    low = errstr(err).lower()
    if any(m in low for m in AUTH_ERR_MARKS):
        return 'auth'
    if any(m in low for m in RATE_ERR_MARKS):
        return 'ratelimit'
    if any(m in low for m in UNAVAIL_ERR_MARKS):
        return 'unavailable'
    if is_conn_err(err):
        return 'transport'
    if isinstance(err, (imaplib.IMAP4.error, imaplib.IMAP4.abort)):
        return 'imap'
    return 'other'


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
    # -> ([(uid, flags_str, internaldate, raw_bytes), ...], unparsed_count)
    # v1.31: unparsed_count > 0 — частичный сбой ответа сервера; недостающие
    # UID в этом случае не считать удалёнными (проверяются отдельно)
    typ, data = imap.uid('FETCH', build_uid_set(uids),
                         '(UID FLAGS INTERNALDATE BODY.PEEK[])')
    if typ != 'OK':
        raise imaplib.IMAP4.error('UID FETCH: %r' % (data,))
    out = []
    unparsed = 0  # v1.31: счёт непарсируемых заголовков
    for item in data:
        if not isinstance(item, tuple) or len(item) < 2:
            continue
        header, raw = item[0], item[1]
        h = header.decode('ascii', 'replace') if isinstance(header, bytes) else str(header)
        mu = re.search(r'UID (\d+)', h)
        if not mu:
            unparsed += 1
            sys.stderr.write('unparsed FETCH header: %.200s\n' % h)
            continue
        fm = re.search(r'FLAGS \(([^)]*)\)', h)
        dm = re.search(r'INTERNALDATE "([^"]+)"', h)
        out.append((int(mu.group(1)), fm.group(1) if fm else '',
                    dm.group(1) if dm else None, raw or b''))
    return out, unparsed


def search_uids_gt(imap, last_uid):
    """UID SEARCH UID (last_uid+1):* — только UID больше водяного знака
    инкрементальный проход без перебора всей папки."""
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


def mbox_message(raw, flags_str, internaldate, folder_label=None, add_header=True,
                 uid=None, uidvalidity=None):
    # RFC822 bytes -> mailbox.mboxMessage (флаги, From_ = INTERNALDATE в UTC)
    msg = mailbox.mboxMessage(raw)
    msg.set_flags(flags_to_mbox(flags_str))
    dt = parse_internaldate(internaldate or '')
    if dt is not None:
        msg.set_from('MAILER-DAEMON', time.gmtime(calendar.timegm(dt.utctimetuple())))
    if add_header:
        from email.header import Header
        # v1.35.1: свои служебные заголовки из исходного письма удаляются —
        # без этого пересохранённое письмо получает второй X-Y360-UID и
        # ломает сверку архива
        for _h in ('X-Y360-UID', 'X-Y360-UIDVALIDITY', 'X-Y360-Folder',
                   'X-Y360-Internaldate'):
            try:
                del msg[_h]
            except KeyError:
                pass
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
        # v1.32: однозначная идентификация письма в пределах ящика и
        # генерации папки; Message-ID не единственный критерий уникальности
        if uid is not None:
            try:
                msg['X-Y360-UID'] = str(int(uid))
            except Exception:
                pass
        if uidvalidity:
            try:
                msg['X-Y360-UIDVALIDITY'] = str(uidvalidity)
            except Exception:
                pass
    return msg


# ------------------------------------------------- intent-журнал ----
# v1.32: отказоустойчивая фиксация записи батча. Перед записью писем
# в mbox атомарно пишется журнал незавершённой операции (имя файла,
# подтверждённое байтовое смещение, UIDVALIDITY, состав батча, seq
# state-файла). Порядок подтверждения батча:
#   журнал -> запись писем -> flush+fsync -> state (checkpoint) -> удаление
# журнала. При старте journal_recover находит незавершённую операцию и
# восстанавливает согласованное состояние: усекает неподтверждённый хвост
# (только при совпадении имени файла, UIDVALIDITY и смещения), закрывает
# журнал подтверждённой операции. Подтверждённые письма не скачиваются
# повторно; SQLite не используется — журнал и state остаются JSON.

JOURNAL_SUFFIX = '.journal'


def journal_path(out_path):
    return out_path + JOURNAL_SUFFIX


def write_journal(out_path, payload):
    jp = journal_path(out_path)
    tmp = jp + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(payload, fh, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, jp)


def read_journal(out_path):
    jp = journal_path(out_path)
    if not os.path.isfile(jp):
        return None
    try:
        with open(jp, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def remove_journal(out_path):
    try:
        os.remove(journal_path(out_path))
    except FileNotFoundError:
        pass


def mbox_fsync(mb):
    # сброс буферов ОС на носитель (SMB-сервер получает данные);
    # ошибки записи не глотаются — батч не подтверждается без fsync
    os.fsync(mb._file.fileno())


def journal_probe(out_path):
    """('none'|'ok'|'corrupt', data): data — словарь журнала при 'ok'.
    Битый (не парсится или не словарь) журнал — 'corrupt', его нельзя
    молча удалять: он может быть единственной записью о незавершённой
    записи (v1.35.1)."""
    jp = journal_path(out_path)
    if not os.path.isfile(jp):
        return 'none', None
    try:
        with open(jp, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return 'corrupt', None
    return ('ok', data) if isinstance(data, dict) else ('corrupt', None)


def journal_recover(out_path, fstate, uv, log, errlog, login, decoded,
                    block=None, dry=False):
    """Находит незавершённую операцию записи батча (v1.32) и восстанавливает
    согласованное состояние. Возвращает актуальный размер mbox в байтах.
    v1.35.1: сомнительные журналы (corrupt, чужой файл/UV, offset вне файла)
    НЕ удаляются — папка блокируется до ручного разбора (block). dry —
    только чтение, файлы не меняются."""
    real = os.path.getsize(out_path) if os.path.exists(out_path) else 0
    status, j = journal_probe(out_path)
    if status == 'none':
        return real

    def block_it(msg):
        if block is not None:
            block.append(msg)
        log('    %s: %s' % (decoded, msg))

    if status == 'corrupt':
        block_it('journal file corrupted (unparseable) — manual resolution '
                 'required, journal kept')
        return real
    try:
        j_off = int(j.get('offset', -1))
    except (TypeError, ValueError):
        j_off = -1
    same_file = str(j.get('file', '')) == os.path.basename(out_path)
    # операция принадлежит этой паре файл+генерация (UIDVALIDITY):
    # чужой журнал не даёт права обрезать файл
    same_uv = (str(j.get('uidvalidity', ''))
               == str(fstate.get('uidvalidity') or uv))
    if not same_file:
        block_it('stale journal belongs to another file (%s) — manual '
                 'resolution required, journal kept' % j.get('file', '?'))
        return real
    if not same_uv:
        block_it('journal uidvalidity mismatch — manual resolution required, '
                 'journal kept')
        return real
    if j_off < 0 or j_off > real:
        block_it('journal offset out of file bounds — manual resolution '
                 'required, journal kept')
        return real
    # коммит: state сохранён после начала операции (seq вырос) —
    # письма в архиве подтверждены, журнал просто закрываем
    j_seq = int(j.get('seq', 0) or 0)
    if int(fstate.get('seq', 0) or 0) > j_seq:
        if not dry:
            remove_journal(out_path)
        return real
    # операция не подтверждена: усечение неподтверждённого хвоста
    if real > j_off:
        if dry:
            log('    %s: unconfirmed tail of %d bytes would be truncated '
                '(dry-run, not touched)' % (decoded, real - j_off))
            return real
        try:
            with open(out_path, 'r+b') as fh:
                fh.truncate(j_off)
                fh.flush()
                os.fsync(fh.fileno())
        except OSError as e:
            log('    %s: cannot truncate unconfirmed tail (%s) — folder skipped'
                % (decoded, errstr(e)))
            return real
        log('    %s: unconfirmed tail of last batch removed (%d bytes)'
            % (decoded, real - j_off))
        if errlog is not None:
            errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), login, decoded,
                           '', 'journal-recovered: %d unconfirmed bytes truncated'
                           % (real - j_off)))
        real = j_off
    if not dry:
        remove_journal(out_path)
    return real


def read_mbox_uids_info(path, uv=None):
    """Сверка архива по заголовкам X-Y360-UID (v1.35.1):
    (uids, legacy_count, uv_mismatch_count, ambiguous_count).
    uids=None — файл есть, но ни одно письмо не имеет X-Y360-UID
    (архив создан версией до v1.32); legacy_count — письма без
    заголовка; uv_mismatch — заголовок с чужим UIDVALIDITY;
    ambiguous — повторяющиеся uid в файле."""
    try:
        mb = mailbox.mbox(path)
    except OSError:
        return set(), 0, 0, 0
    uids = set()
    legacy_count = 0
    uv_mismatch = 0
    ambiguous = 0
    found = False
    try:
        for msg in mb:
            v = msg.get('X-Y360-UID')
            if v is None:
                legacy_count += 1
                continue
            found = True
            try:
                u = int(str(v).strip())
            except (TypeError, ValueError):
                legacy_count += 1
                continue
            fuv = msg.get('X-Y360-UIDVALIDITY')
            if fuv is not None and str(fuv).strip() and uv \
                    and str(fuv).strip() != str(uv):
                uv_mismatch += 1
                continue
            if u in uids:
                ambiguous += 1
            uids.add(u)
    finally:
        try:
            mb.close()
        except Exception:
            pass
    return (uids if found else None), legacy_count, uv_mismatch, ambiguous


def read_mbox_uids(path):
    """Обёртка совместимости (v1.32): множество X-Y360-UID или None."""
    uids, _legacy, _mism, _amb = read_mbox_uids_info(path)
    return uids


def rotate_generation(out_path, tag, log=None, login='', decoded='',
                      fstate=None):
    """v1.32: сохранить текущий mbox как отдельную генерацию
    (<папка>.<tag>.mbox) и освободить основное имя под новый файл.
    Данные не удаляются никогда; None вместо пути — ошибка сохранения.
    v1.35.1: при corrupt/чужом журнале rotate блокируется (журнал не
    трогается); подтверждённый хвост усечению не подлежит; журнал
    закрывается только после успешного переименования."""
    base, ext = os.path.splitext(out_path)
    dest = '%s.%s%s' % (base, tag, ext)
    if os.path.exists(dest):
        dest = '%s.%s-%d%s' % (base, tag, int(time.time()), ext)
    if not os.path.exists(out_path):
        return dest, None
    status, j = journal_probe(out_path)
    if status == 'corrupt':
        return None, ('journal file corrupted — cannot rotate safely '
                      '(manual resolution required, journal kept)')
    if status == 'ok' and j is not None:
        real = os.path.getsize(out_path)
        same_file = str(j.get('file', '')) == os.path.basename(out_path)
        same_uv = (fstate is None
                   or str(j.get('uidvalidity', ''))
                   == str(fstate.get('uidvalidity', '')))
        if not same_file or not same_uv:
            return None, ('journal belongs to another file/generation — '
                          'cannot rotate safely (manual resolution required, '
                          'journal kept)')
        try:
            j_off = int(j.get('offset', -1))
        except (TypeError, ValueError):
            j_off = -1
        # подтверждённый хвост (seq вырос) усечению не подлежит
        confirmed = (fstate is not None
                     and int(fstate.get('seq', 0) or 0)
                     > int(j.get('seq', 0) or 0))
        if not confirmed and 0 <= j_off < real:
            try:
                with open(out_path, 'r+b') as fh:
                    fh.truncate(j_off)
                    fh.flush()
                    os.fsync(fh.fileno())
                if log is not None:
                    log('    %s: unconfirmed tail truncated in generation copy'
                        % decoded)
            except OSError as e:
                return None, ('cannot truncate old copy: %s' % errstr(e))
    try:
        os.rename(out_path, dest)
    except OSError as e:
        return None, errstr(e)
    if status == 'ok':
        remove_journal(out_path)
    return dest, None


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
            # v1.32: повреждённый state — последний корректный снимок в .bak
            if os.path.isfile(path + '.bak'):
                try:
                    with open(path + '.bak', 'r', encoding='utf-8') as fh:
                        data = json.load(fh)
                    try:
                        shutil.copyfile(path + '.bak', path)
                    except OSError:
                        pass
                    return data
                except (OSError, ValueError):
                    pass
            return None  # повреждён без резерва — ручное вмешательство
    return {}


VAULT_VERSION = 'v1.39.1'


def save_state(state_root, login, data):
    os.makedirs(state_root, exist_ok=True)
    path = state_path_for(state_root, login)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
        fh.flush()
        os.fsync(fh.fileno())  # checkpoint переживает жёсткое прерывание процесса
    # v1.32: резервная копия последнего корректного state (пишется ДО
    # замены основного файла — .bak всегда содержит прошедший checkpoint)
    try:
        if os.path.isfile(path):
            shutil.copyfile(path, path + '.bak')
    except OSError:
        pass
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
    под локом). CSV, собранный в памяти и записанный в конце прогона,
    терялся при прерывании процесса — поэтому append построчно."""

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
                  save_cb=None, stop=None, recreate=False):
    """Копирует одну папку (v1.2):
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
    # v1.32: некорректное или отсутствующее UIDVALIDITY не уничтожает
    # данные — копия сохраняется, письма пишутся с прежним/без заголовка
    # X-Y360-UIDVALIDITY, event попадает в отчёт
    if uv and not uv.isdigit():
        log('    %s: invalid UIDVALIDITY %r — treated as missing' % (decoded, uv))
        if errlog is not None:
            errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), login, decoded, '',
                           'uidvalidity invalid: %s' % uv[:40]))
        uv = ''
    prev_uv = fstate.get('uidvalidity')
    res['vchanged'] = bool(prev_uv and uv and prev_uv != uv)

    if not uv and prev_uv:
        log('    %s: server did not report UIDVALIDITY — existing copy kept'
            % decoded)
        if errlog is not None:
            errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), login, decoded, '',
                           'uidvalidity missing (server did not report)'))

    # v1.35.1: журнал разбирается ДО rotate — сомнительный журнал
    # блокирует папку до ручного разбора, данные не трогаются
    jblock = []
    real_size = journal_recover(out_path, fstate, uv, log, errlog, login,
                                decoded, block=jblock, dry=dry)
    if jblock:
        res['error'] = jblock[0]
        log('%s | %s | fail: %s' % (login, decoded, res['error']))
        if errlog is not None:
            errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), login, decoded,
                           '', 'journal-block: %s' % jblock[0]))
        return res
    if recreate and not res['vchanged'] and not dry:
        # v1.32: принудительное пересоздание — только новая генерация,
        # прежний архив сохраняется; запуск требует явного --yes
        dest, rerr = rotate_generation(out_path,
                                       'recreated-%d' % int(time.time()),
                                       log, login, decoded, fstate=fstate)
        if rerr:
            res['error'] = 'recreate: cannot preserve prior copy: %s' % rerr
            return res
        fstate.clear()
        log('%s | %s | recreate: prior copy %s, starting fresh generation'
            % (login, decoded, os.path.basename(dest)))
    if res['vchanged'] and not dry:
        # v1.32: смена UIDVALIDITY — прежняя копия сохраняется как отдельная
        # генерация (<папка>.uv<старый UV>.mbox), ничего не удаляется и не
        # обнуляется; письма восстанавливаются из всех генераций
        old_uv = str(prev_uv or 'unknown')
        dest, rerr = rotate_generation(out_path, 'uv%s' % old_uv,
                                       log, login, decoded, fstate=fstate)
        if rerr:
            res['error'] = ('UIDVALIDITY change: cannot preserve prior copy: %s'
                            % rerr)
            return res
        fstate.clear()
        log('%s | %s | uidvalidity changed: %s -> %s, prior copy: %s'
            % (login, decoded, old_uv, uv, os.path.basename(dest)))
        if errlog is not None:
            errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), login, decoded, '',
                           'uidvalidity-changed: old=%s new=%s' % (old_uv, uv)))
    elif full and not recreate:
        log('    %s: full reconcile — existing copy is kept' % decoded)

    # v1.32: сверка реального размера mbox с подтверждённым checkpoint.
    # Нулевой файл обрабатывает reconcile ниже; частичное уменьшение или
    # неподтверждённый хвост без журнала — остановка копирования папки
    try:
        csize = int(fstate.get('size', -1))
    except (TypeError, ValueError):
        csize = -1
    if csize >= 0 and 0 < real_size < csize:
        res['error'] = ('mbox shrank (%d -> %d bytes): copy stopped, '
                        'check the file or use --recreate'
                        % (csize, real_size))
        log('%s | %s | fail: %s' % (login, decoded, res['error']))
        if errlog is not None:
            errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), login, decoded,
                           '', 'mbox-shrunk: %d -> %d' % (csize, real_size)))
        return res
    if csize >= 0 and real_size > csize:
        res['error'] = ('mbox has %d unconfirmed bytes without journal: copy '
                        'stopped, restore the file or use --recreate'
                        % (real_size - csize))
        log('%s | %s | fail: %s' % (login, decoded, res['error']))
        if errlog is not None:
            errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), login, decoded,
                           '', 'mbox-tail-unconfirmed: %d bytes'
                           % (real_size - csize)))
        return res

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

    def settle_failures(bf):
        # v1.31: попытки растут только у писем, реально не скачанных в ЭТОМ
        # батче; исчерпавшие VAULT_FAIL_ATT уходят в skipped_uids (state,
        # дубли не создаются) и в vault_errors.csv (skipped-permanent)
        nonlocal failed
        if not bf:
            return
        died = set()
        for u in sorted(bf):
            a = atts.get(str(u), 0) + 1
            if a >= fail_att:
                died.add(u)
                atts.pop(str(u), None)
                sk = fstate.setdefault('skipped_uids', {})
                if str(u) not in sk:
                    sk[str(u)] = {'attempts': a,
                                  'ts': datetime.now().isoformat(
                                      timespec='seconds'),
                                  'uidvalidity': str(uv)}
                log('%s | %s | skip-permanent: uid=%d (gave up after %d attempts)'
                    % (login, decoded, u, fail_att))
                if errlog is not None:
                    errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'),
                                   login, decoded, str(u), 'skipped-permanent'))
            else:
                atts[str(u)] = a
        failed -= died
        if failed:
            fstate['failed_uids'] = sorted(failed)
            fstate['failed_attempts'] = {s: a for s, a in atts.items()
                                         if int(s) in failed}
        else:
            fstate.pop('failed_uids', None)
            fstate.pop('failed_attempts', None)

    # v1.39: mbox отсутствует/пуст при непустом подтверждённом checkpoint —
    # это нарушение целостности: папка блокируется до ручного решения,
    # автоматический сброс checkpoint запрещён (иначе история теряется тихо)
    if last_uid > 0 and (not os.path.exists(out_path)
                         or os.path.getsize(out_path) == 0):
        msg = ('mbox missing/empty with confirmed checkpoint (last_uid=%d, '
               'uidvalidity=%s) — folder locked until manual resolution'
               % (last_uid, fstate.get('uidvalidity') or ''))
        log('    %s: %s' % (decoded, msg))
        if errlog is not None:
            errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'),
                           login, decoded, '', 'integrity: %s' % msg))
        res['error'] = msg
        return res

    rescan_h = int(cfg.get('VAULT_FULL_RESCAN_H', 24))
    full_search = (full or last_uid <= 0 or rescan_h <= 0
                   or (time.time() - (fstate.get('last_full') or 0)
                       > rescan_h * 3600))
    # v1.39: новые письма (UID > last_uid) докапываем всегда независимо от
    # INTERNALDATE — окно MAIL_SYNC_DAYS задаёт глубину первичной заливки
    # и ресканов, но не фильтрует новые письма по дате
    new_uids = (search_uids_gt(cur(), last_uid)
                if full_search and last_uid > 0 else [])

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
        if full:
            # v1.32: полный сверочный проход без удаления копий — докопать
            # только то, чего нет в архиве (сверка по X-Y360-UID)
            if os.path.exists(out_path):
                have, legacy_n, uv_mis, amb = read_mbox_uids_info(out_path, uv)
            else:
                have, legacy_n, uv_mis, amb = set(), 0, 0, 0
            if have is None:
                # архив без X-Y360-UID (создан версией до v1.32): сверить
                # по индексу нельзя — копируем только UID > last_uid
                log('    %s: archive without X-Y360-UID headers — '
                    'reconcile by checkpoint only' % decoded)
                have = set()
                todo = [u for u in in_window if u > last_uid]
            elif legacy_n or uv_mis or amb:
                # v1.35.1: смешанный архив — часть писем без надёжной
                # идентификации; полная сверка возможна только через
                # --recreate --yes (преждие копии сохраняются генерациями)
                log('    %s: mixed archive — %d legacy messages without '
                    'X-Y360-UID; to reconcile fully use --recreate --yes'
                    % (decoded, legacy_n))
                if errlog is not None:
                    errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'),
                                   login, decoded, '',
                                   'mixed-archive: %d legacy, %d ambiguous, '
                                   '%d foreign-uv (reconcile partial)'
                                   % (legacy_n, amb, uv_mis)))
                if not dry:  # v1.36: dry-run не изменяет checkpoint
                    fstate['legacy_without_uid'] = legacy_n
                    fstate['reconcile_partial'] = True
                todo = [u for u in in_window if u > last_uid
                        and u not in have]
            else:
                existing_count = len(have)
                todo = [u for u in in_window if u not in have]
            if full and full_search:
                # v1.35.1: --full возвращает в очередь окончательно
                # пропущенные UID той же генерации, которых нет в архиве
                sk = {int(k): v
                      for k, v in (fstate.get('skipped_uids') or {}).items()
                      if str(k).lstrip('-').isdigit()}
                requeue = [u for u in sorted(sk)
                           if str(sk[u].get('uidvalidity', '')) == str(uv)
                           and (have is not None and u not in have)]
                if requeue:
                    todo = sorted(set(todo) | set(requeue))
                    log('    %s: --full: %d permanently skipped uid(s) '
                        're-queued' % (decoded, len(requeue)))
                # v1.39: новые письма с любой INTERNALDATE — в очередь копирования
                todo = sorted(set(todo) | {u for u in new_uids
                                           if have is None or u not in have})
        else:
            # v1.39: новые письма с любой INTERNALDATE — не терять при
            # SINCE-окне рескана
            todo = sorted(set(u for u in in_window if u > last_uid)
                          | set(new_uids))
        if not dry:  # v1.36: dry-run не изменяет checkpoint
            fstate['last_full'] = time.time()
            fstate['window_days'] = sync_days
            fstate['server_total'] = exists      # полный счётчик папки (EXISTS)
            if sync_days > 0:
                fstate['window_total'] = len(in_window)  # счётчик в окне
    else:
        # инкрементный поиск по UID и так полон (без окна по дате)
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
    # v1.33: CHUNK_MAX_BYTES — оценочный лимит по max_size папки, а НЕ
    # гарантированный предел памяти: фактический размер писем известен
    # только после загрузки. Жёсткий лимит — только режим VAULT_SIZE_PRESCAN=1
    prescan = int(cfg.get('VAULT_SIZE_PRESCAN', 0) or 0)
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
        # пустая папка (или всё уже скопировано): файл не создаём (v1.15);
        # v1.32: при пустом UIDVALIDITY прежнее значение не затирается
        fstate.update({'last_uid': last_uid, 'count': existing_count,
                       'server_total': exists,
                       'updated': datetime.now().isoformat(timespec='seconds')})
        if uv or 'uidvalidity' not in fstate:
            fstate['uidvalidity'] = uv
        if failed:
            fstate['failed_uids'] = sorted(failed)
        # v1.35.1: даже без новых писем окончательно пропущенные UID
        # означают неполную копию — папка не считается успешной
        if not res['error'] and fstate.get('skipped_uids'):
            res['incomplete'] = True
            log('%s | %s | incomplete copy: %d permanently skipped uid(s) '
                '— folder NOT considered complete'
                % (login, decoded, len(fstate['skipped_uids'])))
        # v1.27: окно докопано и ошибок нет — метка чистой папки для skip
        _wt = int(fstate.get('window_total', 0) or 0)
        if ((not _wt or existing_count >= _wt) and not failed
                and not fstate.get('skipped_uids')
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

    def fetch_sizes(chunk_uids):
        # v1.33: опциональная оценка RFC822.SIZE перед батчем (read-only).
        # При сбое — предупреждение и переход к обычному адаптивному режиму.
        for pa in range(1, batch_retries + 1):
            try:
                typ, sdata = cur().uid('FETCH', build_uid_set(chunk_uids),
                                       '(UID RFC822.SIZE)')
                if typ != 'OK':
                    raise imaplib.IMAP4.error('UID FETCH SIZE: %r' % (sdata,))
                sizes = {}
                for item in sdata:
                    if not isinstance(item, tuple) or len(item) < 2:
                        continue
                    h = (item[0].decode('ascii', 'replace')
                         if isinstance(item[0], bytes) else str(item[0]))
                    mu = re.search(r'UID (\d+)', h)
                    msz2 = re.search(r'RFC822\.SIZE (\d+)', h)
                    if mu and msz2:
                        sizes[int(mu.group(1))] = int(msz2.group(1))
                return sizes
            except (imaplib.IMAP4.abort, imaplib.IMAP4.error, OSError) as pe:
                if pa < batch_retries and is_conn_err(pe):
                    reconnect()
                    select_with_validity(cur(), folder_mutf7)
                    time.sleep(recon_delay)
                    continue
                log('    [WARN] %s: RFC822.SIZE prescan failed (%s) — '
                    'adaptive batching without size limit'
                    % (decoded, errstr(pe)[:60]))
                return None
        return None
    # индикатор прогресса (v1.7): раз в VAULT_PROGRESS_EVERY писем и не чаще
    # VAULT_PROGRESS_SEC секунд — чтобы большие папки не молчали по полчаса
    prog_every = max(1, int(cfg.get('VAULT_PROGRESS_EVERY', 500)))
    prog_sec = max(1, int(cfg.get('VAULT_PROGRESS_SEC', 60)))
    prog_bytes = 0
    prog_t0 = time.time()
    prog_next_n = prog_every
    prog_next_t = prog_t0 + prog_sec
    show_prog = len(todo) >= prog_every
    # v1.34: периодическая проверка свободного места (VAULT_SPACE_CHECK_EVERY
    # писем): том с нарушенным резервом не используется, заполнение диска
    # останавливает папку корректно — между батчами, без порчи mbox и state
    space_every = max(0, int(cfg.get('VAULT_SPACE_CHECK_EVERY', 500) or 0))
    space_next = space_every
    min_free_b = max(0, int(cfg.get('VAULT_MIN_FREE_GB', 100) or 0)) * (1024 ** 3)
    out_dir = os.path.dirname(out_path)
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
            if space_every and i >= space_next:
                space_next = i + space_every
                free = disk_free_bytes(out_dir)
                if free is not None and free < min_free_b:
                    res['error'] = (
                        'insufficient free space (%.1f GB < %.0f GB): '
                        'copy stopped, resumes when the volume has room'
                        % (free / 1073741824.0, min_free_b / 1073741824.0))
                    log('%s | %s | fail: %s' % (login, decoded, res['error']))
                    if errlog is not None:
                        errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'),
                                       login, decoded, '',
                                       'insufficient-space: %s' % res['error']))
                    return res
            chunk = todo[i:i + chunk_size]
            log_debug('%s | %s: batch %d uid(s), chunk=%d'
                      % (login, decoded, len(chunk), chunk_size))
            if prescan:
                sizes = fetch_sizes(chunk)
                if sizes:
                    # v1.33: батч обрезается до CHUNK_MAX_BYTES по фактическим
                    # размерам писем (одно письмо больше лимита всё равно
                    # скачивается целиком)
                    _keep, _total = [], 0
                    for u in chunk:
                        _s = sizes.get(u)
                        if _s is None:
                            break
                        _keep.append(u)
                        _total += _s
                        if _total >= chunk_bytes_limit:
                            break
                    if _keep and len(_keep) < len(chunk):
                        log('    %s: prescan: batch %d -> %d (%.1f MB)'
                            % (decoded, len(chunk), len(_keep),
                               _total / 1048576.0))
                        chunk = _keep
            fetched = {}
            batch_failed = set()
            attempt = 0
            while True:
                try:
                    got, _unp = fetch_peek_batch(cur(), chunk)
                    for uid, flags_s, idate, raw in got:
                        fetched[uid] = (flags_s, idate, raw)
                    break
                except (imaplib.IMAP4.abort, imaplib.IMAP4.error, OSError) as e:
                    if is_conn_err(e):
                        # ретрай батча: переподключение только источника,
                        # повтор этого же батча (адаптивный backoff)
                        attempt += 1
                        if attempt > batch_retries:
                            for uid in chunk:
                                if uid not in fetched:
                                    # v1.31: транспортный недобор — очередь
                                    # повторов, НЕ индивидуальная ошибка письма
                                    failed.add(uid)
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
                        # v1.33: после переподключения папка выбирается заново,
                        # успех SELECT проверяется, UIDVALIDITY сравнивается
                        ok2, _n, uv2 = select_with_validity(cur(), folder_mutf7)
                        if not ok2:
                            # v1.33: SELECT после reconnect не удался —
                            # продолжать на непроселected-соединении нельзя;
                            # заменённое соединение закрывается
                            _close_quietly(cur())
                            raise imaplib.IMAP4.error(
                                'SELECT %s failed after reconnect: %r'
                                % (decoded, _n))
                        if ok2 and uv2 and uv and str(uv2) != str(uv):
                            # UIDVALIDITY сменился во время копирования:
                            # текущая операция прерывается, прежний архив
                            # сохраняется механизмом генераций (v1.32)
                            try:
                                mb.close()
                            except Exception:
                                pass
                            dest, rerr = rotate_generation(
                                out_path, 'uv%s' % (uv or 'unknown'),
                                log, login, decoded, fstate=fstate)
                            if rerr:
                                res['error'] = ('uidvalidity changed mid-run: '
                                                'cannot preserve copy: %s' % rerr)
                            else:
                                fstate.clear()
                                if errlog is not None:
                                    errlog.append((time.strftime(
                                        '%Y-%m-%d %H:%M:%S'), login, decoded, '',
                                        'uidvalidity-changed mid-run: '
                                        'old=%s new=%s' % (uv, uv2)))
                                res['error'] = (
                                    'uidvalidity changed mid-run (%s -> %s): '
                                    'prior copy %s, copy restarts next run'
                                    % (uv, uv2, os.path.basename(dest)))
                            log('%s | %s | fail: %s'
                                % (login, decoded, res['error']))
                            return res
                        if ok2:
                            # v1.33: ratelimit — экспоненциальная пауза
                            time.sleep(recon_delay * attempt
                                       if err_kind(e) != 'ratelimit'
                                       else recon_delay * (2 ** attempt))
                        continue
                    # не транспорт (проблемное письмо/сервер) — по одному:
                    conn_dead = False
                    for uid in chunk:
                        if conn_dead:
                            failed.add(uid)
                            batch_failed.add(uid)
                            continue
                        try:
                            got, unp = fetch_peek_batch(cur(), [uid])
                        except (imaplib.IMAP4.abort, imaplib.IMAP4.error,
                                OSError) as e2:
                            if isinstance(e2, imaplib.IMAP4.abort) or is_conn_err(e2):
                                # v1.31: транспорт — не ошибка письма, в очередь
                                # повторов без инкремента попыток
                                conn_dead = True
                                continue
                            failed.add(uid)
                            batch_failed.add(uid)
                            log('    [WARN] %s uid=%d: fetch failed (%s)'
                                % (decoded, uid, errstr(e2)[:80]))
                            if errlog is not None:
                                errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'),
                                               login, decoded, uid,
                                               'fetch error: %s' % errstr(e2)[:150]))
                            continue
                        if unp:
                            # v1.31: непарсируемый ответ — не потерять UID
                            failed.add(uid)
                            batch_failed.add(uid)
                            log('    [WARN] %s uid=%d: unparsed FETCH response'
                                % (decoded, uid))
                            if errlog is not None:
                                errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'),
                                               login, decoded, uid,
                                               'unparsed FETCH response'))
                            continue
                        if not got:
                            # v1.31: OK без данных — письма на сервере нет
                            log('    %s uid=%d: missing on server (deleted?)'
                                % (decoded, uid))
                            failed.discard(uid)
                            if errlog is not None:
                                errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'),
                                               login, decoded, uid,
                                               'uid missing (deleted?)'))
                            continue
                        fetched[uid] = (got[0][1], got[0][2], got[0][3])
                    if not fetched:
                        settle_failures(batch_failed)
                        res['msg'] = 'try 1/%d' % batch_retries
                        res['error'] = 'FETCH %s: %s (%d queued)' % (
                            decoded, e, len(failed))
                        mb.flush()
                        return res
                    break  # частичный успех fallback — продолжаем с fetched
            # v1.31: неполный FETCH — недостающие UID (не транспортные сбои
            # батча) проверяем дополнительными одиночными запросами; различаем
            # удалённое письмо (OK без данных), ошибку FETCH и непарсируемый
            # ответ. UID не теряется без явной фиксации причины.
            for uid in [u for u in chunk
                        if u not in fetched and u not in batch_failed]:
                try:
                    got, unp = fetch_peek_batch(cur(), [uid])
                except (imaplib.IMAP4.abort, imaplib.IMAP4.error,
                        OSError) as e2:
                    if isinstance(e2, imaplib.IMAP4.abort) or is_conn_err(e2):
                        failed.add(uid)  # транспорт — в очередь повторов
                    else:
                        failed.add(uid)
                        batch_failed.add(uid)
                        log('    [WARN] %s uid=%d: fetch failed (%s)'
                            % (decoded, uid, errstr(e2)[:80]))
                        if errlog is not None:
                            errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'),
                                           login, decoded, uid,
                                           'fetch error: %s' % errstr(e2)[:150]))
                    continue
                if unp:
                    failed.add(uid)
                    batch_failed.add(uid)
                    log('    [WARN] %s uid=%d: unparsed FETCH response'
                        % (decoded, uid))
                    if errlog is not None:
                        errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'),
                                       login, decoded, uid,
                                       'unparsed FETCH response'))
                    continue
                if not got:
                    # OK без данных — письма на сервере нет (удалено)
                    log('    %s uid=%d: missing on server (deleted?)'
                        % (decoded, uid))
                    failed.discard(uid)
                    if errlog is not None:
                        errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'),
                                       login, decoded, uid,
                                       'uid missing (deleted?)'))
                    continue
                fetched[uid] = (got[0][1], got[0][2], got[0][3])
            # v1.32: фиксация незавершённой операции ДО записи писем
            try:
                write_journal(out_path, {
                    'file': os.path.basename(out_path),
                    'offset': os.path.getsize(out_path),
                    'uidvalidity': str(uv or fstate.get('uidvalidity') or ''),
                    'uids': sorted(fetched),
                    'seq': int(fstate.get('seq', 0) or 0),
                    'ts': datetime.now().isoformat(timespec='seconds')})
            except OSError as e:
                # журнал не зафиксирован — батч не пишем и не подтверждаем
                res['error'] = ('cannot write journal (%s): batch postponed'
                                % errstr(e)[:80])
                if errlog is not None:
                    errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), login,
                                   decoded, '', errstr(e)[:200]))
                mb.flush()
                return res
            chunk_bytes = 0
            batch_copied = 0
            batch_retried = 0
            sk_done = []
            for uid in chunk:
                if uid not in fetched:
                    continue
                flags_s, idate, raw = fetched[uid]
                chunk_bytes += len(raw)
                if not raw.strip():
                    failed.discard(uid)
                    continue
                try:
                    mb.add(mbox_message(raw, flags_s, idate,
                                        folder_label=decoded, add_header=True,
                                        uid=uid,
                                        uidvalidity=(uv
                                                     or fstate.get('uidvalidity')
                                                     or None)))
                except ValueError as e:
                    failed.add(uid)
                    batch_failed.add(uid)
                    log('    [WARN] %s uid=%d: not written to mbox (%s)' % (decoded, uid, e))
                    if errlog is not None:
                        errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'),
                                       login, decoded, uid, errstr(e)[:200]))
                    continue
                except OSError as e:
                    # v1.32: сбой записи (диск/SMB) — батч не подтверждаем:
                    # журнал остаётся, восстановление по нему при следующем
                    # прогоне (усечение + повтор), попытки не растут
                    res['error'] = ('mbox write failed (%s): batch not '
                                    'confirmed, retry on next run' % errstr(e)[:80])
                    if errlog is not None:
                        errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'),
                                       login, decoded, uid,
                                       'mbox-write-failed: %s' % errstr(e)[:120]))
                    mb.flush()
                    return res
                # v1.39.1: здесь очереди не изменяются — вычёркивание
                # применяется единым блоком после fsync+checkpoint
                batch_copied += 1
                if str(uid) in (fstate.get('skipped_uids') or {}):
                    sk_done.append(uid)
                if uid in failed:
                    batch_retried += 1
                    failed.discard(uid)
                    atts.pop(str(uid), None)  # v1.31: чистим счётчик попыток
                if len(raw) > msz:
                    msz = len(raw)
                    fstate['max_size'] = msz
            # v1.32: flush + fsync — данные гарантированно на носителе до
            # подтверждения checkpoint; сбой записи подтверждает только
            # что записанный батч как несостоявшийся (журнал остаётся)
            try:
                mb.flush()
                mbox_fsync(mb)
            except OSError as e:
                res['error'] = ('mbox flush/fsync failed (%s): batch not '
                                'confirmed, retry on next run' % errstr(e)[:80])
                if errlog is not None:
                    errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), login,
                                   decoded, '',
                                   'mbox-flush-failed: %s' % errstr(e)[:120]))
                return res
            # v1.39.1: батч подтверждается одной точкой: checkpoint-состояние
            # (в памяти) -> вычёркивание очереди пропусков и счётчики ->
            # запись state на диск (save_cb) -> закрытие журнала. Прерывание
            # (FAIL_ABORT/kill) между fsync и checkpoint откатывает письма
            # журналом при следующем прогоне, а очередь (skipped_uids)
            # остаётся нетронутой — UID не может выпасть и из архива, и из
            # очереди.
            if len(failed) and failed != batch_failed and not batch_failed:
                consec_fail = 0
            elif batch_failed:
                consec_fail += 1
            else:
                consec_fail = 0
            # v1.31: checkpoint не двигается назад в рамках одного
            # UIDVALIDITY — повторная обработка failed UID не опускает его
            fstate['last_uid'] = max(last_uid, chunk[-1])
            fstate['count'] = existing_count + res['copied'] + batch_copied
            # v1.32: при отсутствующем на сервере UIDVALIDITY прежнее
            # значение не затирается
            if uv or 'uidvalidity' not in fstate:
                fstate['uidvalidity'] = uv
            fstate['server_total'] = exists
            # v1.32: подтверждённое байтовое смещение mbox и seq checkpoint
            fstate['size'] = os.path.getsize(out_path)
            fstate['seq'] = int(fstate.get('seq', 0) or 0) + 1
            fstate['updated'] = datetime.now().isoformat(timespec='seconds')
            settle_failures(batch_failed)
            if failed and not batch_failed:
                # транспортный недобор: очередь повторов без инкремента попыток
                fstate['failed_uids'] = sorted(failed)
                fstate['failed_attempts'] = {s: a for s, a in atts.items()
                                             if int(s) in failed}
            elif not failed and not batch_failed:
                fstate.pop('failed_uids', None)
                fstate.pop('failed_attempts', None)
            # очереди пропусков вычёркиваются после checkpoint-состояния,
            # но до записи state на диск — единая точка подтверждения
            if sk_done:
                sk_uids = fstate.get('skipped_uids')
                for uid in sk_done:
                    if sk_uids and str(uid) in sk_uids:
                        sk_uids.pop(str(uid), None)
                if 'skipped_uids' in fstate and not fstate['skipped_uids']:
                    fstate.pop('skipped_uids', None)
            res['copied'] += batch_copied
            res['retried'] += batch_retried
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
            # v1.32: checkpoint подтверждён — незавершённая операция закрыта
            try:
                remove_journal(out_path)
            except OSError as e:
                log('    [WARN] %s: cannot remove journal (%s)'
                    % (decoded, errstr(e)))
            # отсечка FAIL_ABORT — после полного подтверждения батча:
            # досрочный возврат не откатывает записанные письма и очередь
            if batch_failed and consec_fail >= fail_abort // max(1, chunk_size):
                fstate['err'] = 'сбои писем: %d, остаток не выжжен' % len(failed)
                fstate['err_ts'] = datetime.now().isoformat(timespec='seconds')
                res['error'] = ('FETCH %s: слишком много сбоев подряд (%d),'
                                ' остаток папки — на следующий прогон'
                                % (decoded, len(failed)))
                return res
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
        # v1.35.1: неполная копия — остались необработанные письма
        # (очередь повторной обработки) или окончательно пропущенные UID
        if not res['error'] and (failed or fstate.get('skipped_uids')):
            parts = []
            if failed:
                parts.append('%d uid(s) queued for retry' % len(failed))
            if fstate.get('skipped_uids'):
                parts.append('%d permanently skipped uid(s)'
                             % len(fstate['skipped_uids']))
            res['incomplete'] = True
            log('%s | %s | incomplete copy: %s — folder NOT considered '
                'complete' % (login, decoded, ', '.join(parts)))
        # v1.27: чистая папка (без ошибок и недокачки) — метка для skip;
        # save_cb сразу, чтобы clean_ts попал в state на диске
        if (not res['error'] and not failed and not fill_mode
                and not fstate.get('skipped_uids')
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


def disk_free_bytes(path):
    """Свободное место каталога, байт; None — определить не удалось
    (сетевой ресурс недоступен, путь не существует и т.п.)."""
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def state_root_for(cfg, default_root):
    """Каталог JSON-state (v1.34): STATE_DIR, если задан, иначе прежнее
    место <BACKUP_DIR[0]>/.backup_state (совместимость с прежними версиями)."""
    sd = str(cfg.get('STATE_DIR', '') or '').strip().rstrip('\\/')
    if sd:
        return sd
    return os.path.join(default_root, '.backup_state')


def migrate_state(old_state_root, new_state_root, log):
    """Контролируемый перенос прежнего state в STATE_DIR (v1.34): копия
    .json/.json.bak; оригиналы не удаляются (остаются резервом до ручной
    проверки), уже существующие в STATE_DIR файлы не перезаписываются.
    Идемпотентно: повторный запуск переносит только недостающее."""
    if not old_state_root:
        return 0
    if os.path.abspath(old_state_root) == os.path.abspath(new_state_root):
        return 0
    if not os.path.isdir(old_state_root):
        return 0
    try:
        os.makedirs(new_state_root, exist_ok=True)
    except OSError:
        return 0
    moved = 0
    for fn in sorted(os.listdir(old_state_root)):
        if not fn.endswith('.json'):
            continue
        src = os.path.join(old_state_root, fn)
        dst = os.path.join(new_state_root, fn)
        if os.path.exists(dst):
            continue
        try:
            shutil.copyfile(src, dst)
            moved += 1
        except OSError:
            continue
        bak = src + '.bak'
        if os.path.exists(bak) and not os.path.exists(dst + '.bak'):
            try:
                shutil.copyfile(bak, dst + '.bak')
                moved += 1
            except OSError:
                pass
    if moved:
        log('state migration: %d file(s) copied %s -> %s '
            '(originals kept as backup)' % (moved, old_state_root, new_state_root))
    return moved


def placement_path_for(state_root):
    return os.path.join(state_root, 'placement.json')


def load_placement(state_root):
    """Реестр закрепления ящиков за томами (v1.34): {login: каталог}.
    Отсутствует или бит — {} (размещение определяется заново по факту
    наличия папок на томах)."""
    path = placement_path_for(state_root)
    for p in (path, path + '.bak'):
        try:
            with open(p, encoding='utf-8') as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    return {}


def load_placement_ex(state_root):
    """(placement, corrupt): corrupt=True — оба файла реестра существуют,
    но не читаются (v1.35.1); закрепление потеряно, выбор тома для нового
    ящика не детерминирован."""
    path = placement_path_for(state_root)
    parsed = False
    for p in (path, path + '.bak'):
        if not os.path.isfile(p):
            continue
        try:
            with open(p, encoding='utf-8') as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            parsed = True
    if not parsed and (os.path.isfile(path) or os.path.isfile(path + '.bak')):
        return {}, True
    return load_placement(state_root), False


def save_placement(state_root, placement):
    """placement.json: .bak как у state, атомарная замена tmp->replace."""
    path = placement_path_for(state_root)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(placement, fh, ensure_ascii=False, indent=1, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    try:
        if os.path.exists(path):
            shutil.copyfile(path, path + '.bak')
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def paths_path_for(state_root, login):
    return os.path.join(state_root, '%s.paths.json' % login.replace('@', '_'))


def load_paths(state_root, login):
    """Реестр путей папок ящика (v1.34): {имя-папки: относительный путь
    mbox}. Отсутствует или бит — {} (пути вычисляются заново, существующие
    файлы подхватываются по наличию на диске)."""
    path = paths_path_for(state_root, login)
    for p in (path, path + '.bak'):
        try:
            with open(p, encoding='utf-8') as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    return {}


def save_paths(state_root, login, pmap):
    """<login>.paths.json: .bak + атомарная замена (как у state)."""
    path = paths_path_for(state_root, login)
    tmp = path + '.tmp'
    # v1.35.1: каталог STATE_DIR мог появиться позже — создаём при записи
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(pmap, fh, ensure_ascii=False, indent=1, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    try:
        if os.path.exists(path):
            shutil.copyfile(path, path + '.bak')
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _name_hash(name, n=8):
    """Стабильный хеш оригинального имени папки (md5, hex)."""
    return hashlib.md5(name.encode('utf-8', 'surrogatepass')).hexdigest()[:n]


def folder_file_name(dec, max_path_len=240, path_prefix=''):
    """Имя mbox-файла (без '.mbox') для папки dec (v1.34): folder_safe_path
    по сегментам, плюс стабильный хеш-суффикс, если sanitize что-то менял
    (заменённые недопустимые символы, обрезка сегмента, зарезервированные
    имена Windows) или итоговый путь слишком длинный. При усечении под
    max_path_len укорачиваются все сегменты, чтобы уложился полный путь.
    Существующие файлы не переименовываются: фактический путь закрепляется
    в реестре путей при первом размещении."""
    parts = [folder_safe_path(p) for p in dec.split('/') if p != '']
    if not parts:
        parts = ['_']
    base = os.path.join(*parts)
    if base != dec:
        base = base + '-' + _name_hash(dec)
    if path_prefix:
        full = os.path.join(path_prefix, base)
        if len(full) > max_path_len:
            h = _name_hash(dec)
            # '-<hash8>' + separators: хеш всегда при усечении — уникальность
            # сохраняется и при одинаково обрезанных вложенных путях
            n = len(parts)
            k = max(8, (max_path_len - len(path_prefix) - n - 10) // n)
            if k < 100:
                base = os.path.join(*[p[:k] for p in parts]) + '-' + h
    return base


def resolve_mbox_relpath(dec, out_user, pmap):
    """Относительный путь mbox (с '.mbox') для папки dec (v1.34):
    1) закреплён в реестре путей — как есть (существующие архивы не
       переименовываются);
    2) занят другой папкой реестра (коллизия замены символов/регистра) —
       стабильный хеш оригинального имени;
    3) файл прежних версий (без хеша) уже на диске и реестром не занят —
       продолжается без переименования (совместимость с v1.21-v1.33);
    4) иначе — закрепляется как вычислено.
    Возвращает (relpath, закреплено_впервые)."""
    if dec in pmap:
        return pmap[dec], False
    taken = {v.lower(): k for k, v in pmap.items()}

    def rel_of(base, suffix):
        return base + suffix + '.mbox'

    plain_parts = [folder_safe_path(p) for p in dec.split('/') if p != '']
    plain = (os.path.join(*plain_parts) if plain_parts else '_') + '.mbox'
    hashed = folder_file_name(dec, path_prefix=out_user) + '.mbox'
    low = hashed.lower()
    if low in taken and taken[low] != dec:
        for n in (8, 12, 32):
            alt = (folder_file_name(dec, path_prefix=out_user)
                   + '-' + _name_hash(dec, n) + '.mbox')
            if alt.lower() not in taken \
                    and not os.path.exists(os.path.join(out_user, alt)):
                return alt, True
    if hashed != plain and plain.lower() not in taken \
            and not os.path.exists(os.path.join(out_user, hashed)) \
            and os.path.exists(os.path.join(out_user, plain)):
        # продолжение архива прежних версий — имя не меняется
        return plain, True
    return hashed, True


def resolve_mailbox_dir(login, cfg, default_root, placement,
                        placement_corrupt=False):
    """Том для ящика (v1.34, закрепление за хранилищем):
    1) закрепление из placement.json: том недоступен -> (None, причина),
       автоматический перенос ящика на другой том НЕ выполняется;
    2) прежняя логика v1.30: каталог, где уже есть папка ящика; архивы на
       2+ томах -> (None, 'multiple volumes ...') — ручной разбор;
    3) новый ящик: первый каталог со свободным местом >= VAULT_MIN_FREE_GB.
    Возвращает (dir|None, причина-ошибки|'')."""
    dirs = vault_dirs(cfg) or [default_root]
    pinned = placement.get(login)
    if pinned:
        if pinned not in dirs:
            return (None, 'pinned volume %s unavailable (not in BACKUP_DIR) '
                          '— mailbox NOT moved, check volumes' % pinned)
        return (pinned, '')
    if len(dirs) <= 1:
        return (dirs[0] or default_root, '')
    found = [d for d in dirs if os.path.isdir(os.path.join(d, login))]
    if len(found) > 1:
        return (None, 'mailbox archives found on multiple volumes (%s) — '
                      'manual resolution required' % '; '.join(found))
    if found:
        return (found[0], '')
    if placement_corrupt:
        # v1.35.1: реестр повреждён — закрепление томов потеряно, выбор
        # тома для нового ящика не детерминирован
        return (None, 'placement registry corrupted — cannot choose volume '
                      'automatically (manual resolution required)')
    min_free = int(cfg.get('VAULT_MIN_FREE_GB', 100) or 0)
    for d in dirs:
        free = disk_free_bytes(d)
        if free is None:
            continue
        if free >= min_free * (1024 ** 3):
            return (d, '')
    return (None, 'no backup volume with >= %d GB free' % min_free)


def dir_for_mailbox(login, cfg, default_root, placement=None):
    """Совместимость (v1.30): только каталог; None — нет подходящего тома."""
    return resolve_mailbox_dir(login, cfg, default_root,
                               placement or {})[0]


STATUS_CODES = ('ok', 'partial', 'error', 'incomplete', 'skipped',
                'interrupted')
STATUS_LABELS = {'ok': 'Успешно', 'partial': 'Частично', 'error': 'Ошибка',
                 'incomplete': 'Неполная копия', 'skipped': 'Пропущено',
                 'interrupted': 'Прервано'}


def folder_status(res):
    """v1.36: стабильный машиночитаемый код статуса папки (в CSV-отчёт).
    Прерванный батч — 'interrupted', пропуск (место/том) — 'skipped',
    очередь/пропуски писем без ошибок записи — 'incomplete'."""
    err = res.get('error') or ''
    if err:
        return 'interrupted' if 'interrupted' in err else 'error'
    if res.get('skipped'):
        return 'skipped'
    if res.get('incomplete'):
        return 'incomplete'
    return 'ok'


def backup_user(login, cfg, tm, out_root, state_root, log, full=False, dry=False,
                errlog=None, prog=None, stop=None, recreate=False,
                owner_uid=''):
    # выгружает один ящик; возвращает (status, rows)
    if stop is not None and stop.is_set():
        return ('skipped', [])
    # v1.34: резерв свободного места проверяется до подключения к IMAP —
    # том без резерва не используется, ящик пропускается до ручного разбора
    min_free = int(cfg.get('VAULT_MIN_FREE_GB', 100) or 0)
    free = disk_free_bytes(out_root)
    if free is not None and free < min_free * (1024 ** 3):
        msg = ('insufficient free space on %s (%.1f GB < %.0f GB) — skipped'
               % (out_root, free / 1073741824.0, min_free))
        log('%s | %s' % (login, msg))
        if errlog is not None:
            errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), login, '', '',
                           'insufficient-space: %s' % msg))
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
            return 'ok', [(dec, 0, 0, 0, 0, '', 'ok', '', 0, 0,
                     0, 0.0, '', '') for _n, dec in keep]

        out_user = os.path.join(out_root, login)
        os.makedirs(out_user, exist_ok=True)
        st = load_state(state_root, login)
        if st is None:
            # v1.32: повреждённый state без резерва — повторное копирование
            # не начинается автоматически; папки пропускаются до ручного
            # восстановления (.backup_state/<login>.json или .json.bak)
            log('%s | state corrupted and no valid backup (.json.bak) — '
                'copying not started, restore .backup_state manually' % login)
            rows = [(dec, 0, 0, 0, 0,
                     'state corrupted: restore .backup_state manually',
                     'error', '', 0, 0, 0, 0.0, '', '')
                    for _n, dec in keep]
            if errlog is not None:
                errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), login, '', '',
                               'state-corrupted: copying blocked'))
            return 'blocked', rows
        # v1.35.1: сверка владения state — id из CSV/API против id в state
        st_owner = str(st.get('owner_id') or '')
        if not st_owner:
            st['owner_id'] = str(owner_uid or login)
        elif owner_uid and st_owner != str(owner_uid):
            msg = ('owner-id-mismatch: state belongs to uid %s, mailbox list '
                   'says uid %s — manual resolution required'
                   % (st_owner, owner_uid))
            log('%s | %s' % (login, msg))
            if errlog is not None:
                errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), login, '',
                               '', msg))
            return ('blocked', [('-', 0, 0, 0, 0, msg, 'error',
                                 owner_uid or '', 0, 0, 0, 0.0, '', '')])
        elif not owner_uid and st_owner.isdigit():
            # v1.39.1: архив закреплён за конкретным ID сотрудника, а
            # текущего владельца установить не удалось (CSV/API) —
            # копирование не начинается до разрешения конфликта
            msg = ('owner-id-unresolved: archive pinned to uid %s, current '
                   'owner could not be resolved (CSV/API) — manual '
                   'resolution required' % st_owner)
            log('%s | %s' % (login, msg))
            if errlog is not None:
                errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), login, '',
                               '', msg))
            return ('blocked', [('-', 0, 0, 0, 0, msg, 'error',
                                 '', 0, 0, 0, 0.0, '', '')])
        rows = []
        ok_all = True
        any_incomplete = False
        any_error = False
        copied_any = False
        # v1.34: реестр путей папок (закрепление и уникальность имён mbox)
        pmap = load_paths(state_root, login)

        def save_cb():
            save_state(state_root, login, st)

        for name, dec in keep:
            if stop is not None and stop.is_set():
                break
            rel = pmap.get(dec)
            if rel is None:
                rel, _newpin = resolve_mbox_relpath(dec, out_user, pmap)
                pmap[dec] = rel
                try:
                    save_paths(state_root, login, pmap)
                except OSError as pe:
                    # v1.35.1: сбой записи реестра путей — папка не
                    # копируется (нельзя копировать без закрепления пути)
                    msg = ('path-map save failed: %s — folder skipped, '
                           'retry next run' % errstr(pe)[:80])
                    log('%s | %s | fail (fs): %s' % (login, dec, msg))
                    if errlog is not None:
                        errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), login,
                                       dec, '', 'path-map-save-failed: %s'
                                       % errstr(pe)[:120]))
                    ok_all = False
                    rows.append((dec, 0, 0, 0, 0, msg, 'error',
                                 '', 0, 0, 0, 0.0, '', ''))
                    continue
            out_path = os.path.join(out_user, rel)
            fstate = st.setdefault(dec, {})
            fattempt = 0
            # v1.31: свежий res на каждую папку — исключение в первой папке
            # больше не даёт UnboundLocalError/чужих данных прошлой папки
            res = {'copied': 0, 'exists': 0, 'vchanged': False, 'retried': 0,
                   'error': None, 'msg': ''}
            while True:
                try:
                    res = backup_folder(conn_box, reconnect, name, out_path, fstate,
                                        cfg, log, full=full, errlog=errlog, login=login,
                                        prog=prog, save_cb=save_cb, stop=stop,
                                        recreate=recreate)
                    break
                except (imaplib.IMAP4.error, imaplib.IMAP4.abort, OSError) as e:
                    # v1.33: классификация ошибок. Ошибки файловой системы и
                    # авторизации переподключением не лечатся — fail сразу;
                    # транспорт/недоступность/ограничение частоты — ретрай
                    # с reconnect (при ratelimit — экспоненциальная пауза)
                    kind = err_kind(e)
                    if kind == 'fs':
                        log('%s | %s | fail (fs): %s' % (login, dec, errstr(e)[:100]))
                    elif kind == 'auth':
                        log('%s | %s | fail (auth): %s' % (login, dec, errstr(e)[:100]))
                    elif kind in ('transport', 'ratelimit', 'unavailable') \
                            and fattempt < batch_retries:
                        fattempt += 1
                        delay = max(1, int(cfg.get('RECONNECT_DELAY', 5))) * fattempt
                        if kind == 'ratelimit':
                            delay = max(1, int(cfg.get('RECONNECT_DELAY', 5))) * (2 ** fattempt)
                        log('%s | %s | retry: %s error (%s); '
                            'reconnecting, attempt %d/%d, pause %ds'
                            % (login, dec, kind, errstr(e)[:80], fattempt,
                               batch_retries, delay))
                        try:
                            reconnect()
                        except Exception as e2:  # noqa: BLE001
                            log('%s | %s | reconnect failed: %s'
                                % (login, dec, str(e2)[:80]))
                        time.sleep(delay)
                        continue
                    else:
                        log('%s | %s | fail: %s' % (login, dec, errstr(e)[:100]))
                    res['error'] = errstr(e)[:120]  # v1.31: причина в отчёт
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
                         res['error'] or '',
                         folder_status(res), owner_uid or '',
                         len(fstate.get('failed_uids') or []),
                         len(fstate.get('skipped_uids') or {}),
                         res.get('bytes', 0), res.get('sec', 0.0),
                         str(fstate.get('updated') or ''), out_path))
            if res['error'] or res.get('incomplete'):
                ok_all = False
            if res['error']:
                any_error = True
            if res.get('incomplete'):
                any_incomplete = True
            if res['copied']:
                copied_any = True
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
            # v1.33: сбой сохранения state — ошибка файловой системы, а не
            # транспорта: переподключение к IMAP бессмысленно, ящик
            # останавливается до ручного разбора
            try:
                save_cb()
            except OSError as e:
                res['error'] = 'state save failed (%s)' % errstr(e)[:100]
                log('%s | %s | fail (fs): %s' % (login, dec, errstr(e)[:100]))
                if errlog is not None:
                    errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), login,
                                   dec, '', 'state-save-failed: %s'
                                   % errstr(e)[:150]))
                ok_all = False
                if prog is not None:
                    prog(login, dec, res.get('processed', res['copied']),
                         res.get('total', 0) or res.get('processed', 0),
                         res.get('bytes', 0), 0, final=True,
                         status='fail: %s' % str(res['error'])[:40])
                rows[-1] = (dec, res['copied'], res['exists'],
                            int(res['vchanged']), res['retried'], res['error'],
                            folder_status(res), owner_uid or '',
                            len(fstate.get('failed_uids') or []),
                            len(fstate.get('skipped_uids') or {}),
                            res.get('bytes', 0), res.get('sec', 0.0),
                            str(fstate.get('updated') or ''), out_path)
                break
        # v1.33: финальный checkpoint тоже не должен ронять прогон
        if not dry:  # v1.36: dry-run не изменяет checkpoint
            try:
                save_state(state_root, login, st)
            except OSError as e:
                ok_all = False
                log('%s | state save failed (fs): %s' % (login, errstr(e)[:100]))
                if errlog is not None:
                    errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), login,
                                   '', '', 'state-save-failed: %s'
                                   % errstr(e)[:150]))
        # v1.36: статусы ящика — стабильные коды (STATUS_CODES):
        # interrupted — прогон прерван; incomplete — ошибок записи нет, но
        # есть очередь/пропуски; error — не скопировано ни одного письма;
        # partial — скопировано частично при ошибках
        if stop is not None and stop.is_set():
            return ('interrupted', rows)
        if any_error:
            return ('partial' if copied_any else 'error'), rows
        if any_incomplete:
            return 'incomplete', rows
        return 'ok', rows
    finally:
        try:
            conn_box['imap'].logout()
        except Exception:
            pass


# --------------------------------------------------------------- списки ----

def save_mailboxes_csv(path, emails, domain):
    # Список ящиков в y360_users.csv: заголовок 'nickname;include',
    # логин без домена (если домен совпадает), иначе полный email.
    # Дальнейшие прогоны берут список из файла.
    import csv as _csv
    seen, rows = set(), []
    for email in emails:
        email = (email or '').strip().lower()
        if not email or '@' not in email or email in seen:
            continue
        seen.add(email)
        nick = email.split('@')[0] if domain and email.endswith('@' + domain) else email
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
        if '@' in key:
            out[key] = True
        elif domain:
            out['%s@%s' % (key, domain)] = True
        else:
            out[key] = True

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


def api_fetch_users_v2(org_id, api_token, limit=1000):
    """Состав организации (v2) с пагинацией limit/offset.
    Возвращает (users, total, complete, notes). complete=False при любой
    неполноте: смена total, повтор страницы, дубликаты id, недобор
    raw_count (v1.35.1) — CSV не заменяется при incomplete."""
    base = ('https://cloud-api.yandex.net/v1/directory/organizations/'
            '%s/users' % org_id)

    def fetch_page(offset, lim):
        url = base + '?' + urllib.parse.urlencode({'limit': lim, 'offset': offset})
        for attempt in range(3):  # 429/5xx/сеть — временные, ретраи с паузой
            req = urllib.request.Request(url)
            req.add_header('Authorization', 'OAuth %s' % api_token)
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    raw = resp.read().decode('utf-8')
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(2 + 3 * attempt)
                    continue
                if e.code == 422:
                    return None, 422
                raise RuntimeError('API 360 HTTP %s: %s'
                                   % (e.code, e.reason)) from None
            except (urllib.error.URLError, OSError) as e:
                # сетевой сбой — транспортный, ретраи как у 429/5xx
                if attempt < 2:
                    time.sleep(2 + 3 * attempt)
                    continue
                raise RuntimeError('API 360 users: network error (offset=%s): %s'
                                   % (offset, errstr(e))) from None
            try:
                return json.loads(raw), None
            except ValueError:
                raise RuntimeError('API 360 users: invalid JSON (offset=%s)'
                                   % offset) from None
        return None, 'retry'

    users = {}
    total = 0
    complete = False
    notes = []
    lim = limit
    offset = 0
    pages = 0
    seen_ids = set()
    raw_count = 0
    dup_found = False
    while True:
        if pages > 10000:  # защита от вечного цикла
            notes.append('pagination guard exceeded (10000 pages), stopping')
            break
        body, err = fetch_page(offset, lim)
        if err == 422 and offset == 0 and lim != 100:
            # повтор с меньшим лимитом не считается страницей
            notes.append('limit=%s rejected (HTTP 422), retrying with limit=100'
                         % lim)
            lim = 100
            continue
        if err:
            raise RuntimeError('API 360 users: HTTP %s (offset=%s)'
                               % (err, offset))
        pages += 1
        if not isinstance(body, dict):
            raise RuntimeError('API 360 users: response is not an object '
                               '(offset=%s)' % offset)
        resp_total = body.get('total')
        resp_off = body.get('offset')
        items = body.get('items')
        if (not isinstance(resp_total, int) or resp_total < 0
                or not str(resp_total).isdigit()):
            raise RuntimeError('API 360 users: missing integer total '
                               '(offset=%s)' % offset)
        if (not isinstance(resp_off, int) or resp_off < 0
                or not str(resp_off).isdigit()):
            raise RuntimeError('API 360 users: missing integer offset '
                               '(offset=%s)' % offset)
        if total and resp_total != total:
            raise RuntimeError('API 360 users: total changed between pages '
                               '(%s != %s)' % (resp_total, total))
        if resp_off != offset:
            raise RuntimeError('API 360 users: possible repeated page '
                               '(response offset=%s, requested=%s)'
                               % (resp_off, offset))
        if not isinstance(items, list):
            raise RuntimeError('API 360 users: response without items list '
                               '(offset=%s)' % offset)
        if not total:
            total = resp_total
        raw_count += len(items)
        for u in items:
            if not isinstance(u, dict):
                continue
            email = (u.get('email') or u.get('default_email')
                     or '').strip().lower()
            if not email or '@' not in email:
                notes.append('user id=%s without email — skipped'
                             % (u.get('id'),))
                continue
            if u.get('is_robot') in (True, 'true', 1):
                continue
            uid = str(u.get('id') or '')
            if uid in seen_ids:
                # повторный id — данные недостоверны, CSV не заменяется
                notes.append('duplicate user id=%s at offset=%d'
                             % (uid, offset))
                dup_found = True
                continue
            seen_ids.add(uid)
            users[email] = {
                'id': uid,
                'blocked': not bool(u.get('is_enabled', True)),
                'dismissed': bool(u.get('is_dismissed', False)),
            }
        if not items or len(items) < lim:
            # последняя страница: полнота подтверждается только сырым
            # числом записей API (не числом сохранённых пользователей)
            complete = raw_count >= total
            if not complete:
                notes.append('raw entries %d < total %d — incomplete'
                             % (raw_count, total))
            break
        offset += lim
        if total and offset >= total:
            complete = raw_count >= total
            if not complete:
                notes.append('raw entries %d < total %d — incomplete'
                             % (raw_count, total))
            break
    if dup_found:
        complete = False
    if not complete and raw_count < total:
        notes.append('raw entries %d < total %d — incomplete'
                     % (raw_count, total))
    return users, total or 0, complete, notes


def read_users_csv(path, domain=''):
    """Полный разбор CSV списка ящиков (v1.35) в записи:
    [{'email', 'include', 'uid', 'status'}]. Совместим со старым форматом
    (2 колонки: login/email/nickname + include) и новым (v1.35:
    nickname;include;id;status). Строки без ключа пропускаются. status:
    blocked/dismissed/gone (или пусто — активный)."""
    out = []

    def key_email(raw):
        raw = (raw or '').strip().lower()
        if not raw:
            return ''
        if '@' in raw:
            return raw
        return ('%s@%s' % (raw, domain)) if domain else raw

    def norm_status(raw):
        s = (raw or '').strip().lower()
        if s in ('', 'active', 'ok'):
            return ''
        if s in ('blocked', 'disabled', 'banned'):
            return 'blocked'
        if s in ('dismissed', 'fired', 'left'):
            return 'dismissed'
        if s in ('gone', 'removed', 'missing'):
            return 'gone'
        return s

    with open(path, 'r', encoding='utf-8-sig', newline='') as fh:
        sample = fh.read(4096)
        fh.seek(0)
        delim = ';' if sample.count(';') > sample.count(',') else ','
        i_login = i_inc = i_email = i_id = i_status = None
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
                    i_id = next((i for i, c in enumerate(low)
                                 if c in ('id', 'uid', 'user_id', 'userid')), None)
                    i_status = next((i for i, c in enumerate(low)
                                     if c in ('status', 'state')), None)
                    if i_login is None:
                        raise RuntimeError('CSV: не найдена колонка login/email/nickname: %s' % path)
                    continue
                i_login, i_inc = 0, (1 if len(cells) > 1 else None)
            email = ''
            if i_email is not None and i_email < len(cells):
                email = key_email(cells[i_email])
            if not email and i_login is not None and i_login < len(cells):
                email = key_email(cells[i_login])
            if not email:
                continue
            inc = True
            if i_inc is not None and i_inc < len(cells):
                inc = cells[i_inc].lower() in ('true', '1', 'yes', 'да', '')
            uid = ''
            if i_id is not None and i_id < len(cells):
                uid = cells[i_id].strip()
            status = ''
            if i_status is not None and i_status < len(cells):
                status = norm_status(cells[i_status])
            out.append({'email': email, 'include': inc,
                        'uid': uid, 'status': status})
    return out


def mailboxes_from_rows(rows):
    """Список email для бэкапа из записей CSV (v1.35): include=true и без
    статуса — записи blocked/dismissed/gone из бэкапа выпадают (архивы
    при этом не удаляются)."""
    return sorted(r['email'] for r in rows if r['include'] and not r['status'])


def dedup_mailboxes(rows, log=None, errlog=None):
    """Схлопывание точных дубликатов CSV-записей и разбор конфликтов
    (v1.35.1): один email с разными id или разными include/status — записи
    противоречивы, ящик исключается из бэкапа до ручного разбора CSV.
    Возвращает (mailboxes, uid_by_email, conflicts)."""
    by_email = {}
    conflicts = []
    for r in rows:
        email = r['email']
        # email регистронезависим: конфликт сравнивается по нижнему регистру
        email = email.strip().lower()
        sig = (r.get('uid') or '', bool(r.get('include')), r.get('status') or '')
        if email not in by_email:
            by_email[email] = (r, sig)
        elif sig != by_email[email][1]:
            conflicts.append(email)
    mailboxes = []
    uid_by_email = {}
    for email, (r, sig) in sorted(by_email.items()):
        if email in conflicts:
            msg = ('list-conflict: %s has contradictory CSV entries '
                   '(different id/include/status) — excluded from backup'
                   % email)
            if log is not None:
                log('[WARN] %s' % msg)
            if errlog is not None:
                errlog.append((time.strftime('%Y-%m-%d %H:%M:%S'), email, '',
                               '', msg))
            continue
        if not r['include'] or r['status']:
            continue
        mailboxes.append(email)
        uid_by_email[email] = r.get('uid') or ''
    return mailboxes, uid_by_email, conflicts


def merge_users(rows, users, total=0, complete=True, notes=()):
    """Слияние CSV-записей со списком сотрудников из API (v1.35):
    - новые сотрудники добавляются с include=true;
    - ручные исключения (include=false) сохраняются;
    - email обновляется по стабильному id (смена адреса сотрудника);
    - заблокированные/уволенные получают status=blocked/dismissed;
    - пользователи с id, отсутствующие в ответе API, получают status=gone
      (из CSV не удаляются, архивы не трогаются, в бэкап не попадают);
    - записи без id (добавленные вручную) с email, которого нет в API,
      не изменяются.
    Если complete=False (неполный ответ API) — слияние не выполняется,
    возвращается None. Возвращает (rows, report)."""
    if not complete:
        return None
    by_uid = {}
    by_email = {}
    for r in rows:
        if r.get('uid'):
            by_uid.setdefault(r['uid'], r)
        if r.get('email'):
            by_email.setdefault(r['email'], r)
    rep = {'total': len(users), 'added': [], 'renamed': [], 'gone': [],
           'blocked': [], 'dismissed': [], 'excluded': [], 'conflicts': []}
    for email, info in users.items():
        r = by_email.get(email)
        if r is not None and r.get('uid') and info['id'] \
                and r['uid'] != info['id']:
            # email в CSV принадлежит другому id (переназначен сотруднику) —
            # не перетираем чужую запись, ставим предупреждение
            rep['conflicts'].append(
                'id %s: email %s in CSV belongs to id %s (kept)'
                % (info['id'], email, r['uid']))
            r = None
        if r is None:
            r = by_uid.get(info['id'])
            if r is not None:
                # смена email у сотрудника со стабильным id
                occupied = by_email.get(email)
                if occupied is not None and occupied is not r:
                    rep['conflicts'].append(
                        'id %s: new email %s is already in CSV for another entry '
                        '(kept %s)' % (info['id'], email, r['email']))
                else:
                    old = r['email']
                    r['email'] = email
                    by_email.pop(old, None)
                    by_email[email] = r
                    rep['renamed'].append((old, email))
            else:
                r = {'email': email, 'include': True, 'uid': info['id'], 'status': ''}
                rows.append(r)
                by_email[email] = r
                rep['added'].append(email)
        if not r['uid'] and info['id']:
            r['uid'] = info['id']
        status = 'blocked' if info['blocked'] else ('dismissed' if info['dismissed'] else '')
        r['status'] = status
        if status == 'blocked':
            rep['blocked'].append(email)
        elif status == 'dismissed':
            rep['dismissed'].append(email)
        if not r['include']:
            rep['excluded'].append(email)
    api_ids = set(info['id'] for info in users.values() if info['id'])
    for r in rows:
        if r.get('uid') and r['uid'] not in api_ids:
            if r['status'] != 'gone':
                r['status'] = 'gone'
            rep['gone'].append(r['email'])
    return rows, rep


def write_users_csv(path, rows, domain=''):
    """Сохранение списка ящиков (v1.35): заголовок nickname;include;id;status,
    nickname без домена при совпадении, сортировка по email. Прежний файл
    сохраняется как .bak; запись через временный файл + replace."""
    out_rows = sorted(rows, key=lambda r: r.get('email') or '')
    if os.path.exists(path):
        try:
            shutil.copyfile(path, path + '.bak')
        except OSError:
            pass
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8-sig', newline='') as fh:
        w = csv.writer(fh, delimiter=';')
        w.writerow(['nickname', 'include', 'id', 'status'])
        for r in out_rows:
            email = r.get('email') or ''
            nick = email.split('@')[0] if domain and email.endswith('@' + domain) else email
            w.writerow([nick, 'true' if r.get('include') else 'false',
                        r.get('uid') or '', r.get('status') or ''])
    os.replace(tmp, path)
    return len(out_rows)


def _short_list(items, n=10):
    items = list(items)
    if len(items) <= n:
        return ', '.join(items)
    return ', '.join(items[:n]) + ', +%d more' % (len(items) - n)


def report_users_refresh(rep):
    """Строки отчёта обновления списка ящиков (v1.35)."""
    lines = ['users refresh: API total=%d' % rep.get('total', 0)]
    if rep.get('added'):
        lines.append('users refresh: added %d: %s'
                     % (len(rep['added']), _short_list(rep['added'])))
    if rep.get('renamed'):
        lines.append('users refresh: renamed %d: %s'
                     % (len(rep['renamed']),
                        _short_list(['%s -> %s' % (o, n) for o, n in rep['renamed']])))
    if rep.get('excluded'):
        lines.append('users refresh: excluded (include=false): %d: %s'
                     % (len(rep['excluded']), _short_list(rep['excluded'])))
    if rep.get('blocked'):
        lines.append('users refresh: blocked: %d: %s'
                     % (len(rep['blocked']), _short_list(rep['blocked'])))
    if rep.get('dismissed'):
        lines.append('users refresh: dismissed: %d: %s'
                     % (len(rep['dismissed']), _short_list(rep['dismissed'])))
    if rep.get('gone'):
        lines.append('users refresh: gone (not in API, archives kept): %d: %s'
                     % (len(rep['gone']), _short_list(rep['gone'])))
    if rep.get('conflicts'):
        lines.append('users refresh: warnings:')
        for c in rep['conflicts']:
            lines.append('  %s' % c)
    if not any((rep.get(k) for k in ('added', 'renamed', 'excluded', 'blocked',
                                     'dismissed', 'gone'))):
        lines.append('users refresh: no changes')
    if rep.get('dry'):
        lines.append('users refresh: dry-run — changes shown, CSV not modified')
    elif rep.get('written') is not None:
        lines.append('users refresh: CSV written (%d rows; previous saved as .bak)'
                     % rep['written'])
    return lines


def refresh_users(cfg, ufile, log, dry=False):
    """Обновление списка ящиков из API 360 (v1.35). Возвращает отчёт (dict)
    или None при сбое. CSV не заменяется при ошибке сети или неполном
    ответе API — прежний список остаётся рабочим."""
    org_id = cfg.get('Y360_ORG_ID', '')
    api_token = (cfg.get('Y360_API_TOKEN') or cfg.get('YANDEX_MAIL_TOKEN')
                 or '').strip()
    if not org_id or not api_token:
        log('users refresh: ERROR: need Y360_ORG_ID and Y360_API_TOKEN '
            '(directory:read_users)')
        return None
    domain = cfg.get('MAIL_DOMAIN', '')
    try:
        users, total, complete, notes = api_fetch_users_v2(org_id, api_token)
    except RuntimeError as e:
        log('users refresh: ERROR: %s' % e)
        return None
    for n in notes:
        log('users refresh: warn: %s' % n)
    rows = read_users_csv(ufile, domain) if os.path.isfile(ufile) else []
    merged = merge_users(rows, users, total, complete, notes)
    if merged is None:
        log('users refresh: API response incomplete (%d of %s) — CSV not modified'
            % (len(users), total or '?'))
        return None
    new_rows, rep = merged
    if dry:
        rep['dry'] = True
        return rep
    rep['written'] = write_users_csv(ufile, new_rows, domain)
    return rep


def mailboxes_from_api(org_id, api_token, save_csv=None, domain=''):
    # API 360 (v1.35): актуальный метод «Состав организации (v2)»:
    # GET cloud-api.yandex.net/v1/directory/organizations/{org_id}/users.
    # Старый api360.yandex.net/directory/v1/org/{id}/users — устарел.
    # Токен: статический с правом directory:read_users (Y360_API_TOKEN);
    # подойдёт и YANDEX_MAIL_TOKEN, если у него есть право на directory.
    # save_csv — сохранить список в y360_users.csv:
    # скрипт самостоятельный, дальнейшие прогоны идут по файлу.
    users, total, complete, notes = api_fetch_users_v2(org_id, api_token)
    for n in notes:
        log('users API: warn: %s' % n)
    if not complete:
        raise RuntimeError('API 360 users: incomplete response (%d of %s) '
                           '— CSV not modified, rerun later'
                           % (len(users), total or '?'))
    emails = sorted(users.keys())
    # v1.35.1: uid по email — для сверки владения state (owner-id-mismatch)
    uid_by_email = {e: users[e]['id'] for e in emails}
    save_csv_path = None
    saved_count = 0
    if save_csv:
        rows = [{'email': e, 'include': True, 'uid': users[e]['id'],
                 'status': ''} for e in emails]
        saved_count = write_users_csv(save_csv, rows, domain)
        save_csv_path = save_csv
    return emails, uid_by_email, save_csv_path, saved_count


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
    ap.add_argument('--full', action='store_true',
                    help='полный сверочный проход (без удаления копий)')
    ap.add_argument('--recreate', action='store_true',
                    help='пересоздать архивы в новую генерацию '
                         '(прежние копии сохраняются; требует --yes)')
    ap.add_argument('--dry-run', action='store_true',
                    help='проверка доступа, папки и счётчики — без скачивания')
    ap.add_argument('--refresh-users', action='store_true',
                    help='обновить список ящиков из API 360 и выйти; '
                         'с --dry-run — показать изменения без записи CSV')
    ap.add_argument('--list', action='store_true',
                    help='только список ящиков (из CSV/API), без сети')
    ap.add_argument('--yes', action='store_true',
                    help='подтвердить прогон больше 50 ящиков')
    args = ap.parse_args()

    cfg = dict(DEFAULTS)
    cfg.update(load_env_file(args.env))

    script_dir = os.path.dirname(os.path.abspath(__file__))
    global log
    # v1.36: --dry-run пишет план в отдельный диагностический журнал;
    # обычный прогон — LOG_FILE (по умолчанию vault_run.log рядом со скриптом)
    if args.dry_run:
        _lf = cfg.get('LOG_FILE') or ''
        log_file = (cfg.get('DRY_RUN_LOG') or os.path.join(
            os.path.dirname(_lf) or script_dir,
            'vault_dry_run_%s.log' % datetime.now().strftime('%Y%m%d_%H%M%S')))
    else:
        log_file = cfg.get('LOG_FILE') or \
            os.path.join(script_dir, 'vault_run.log')
    log = make_logger(log_file,
                      level=cfg.get('VAULT_LOG_LEVEL', 'INFO'),
                      max_mb=int_opt(cfg, 'VAULT_LOG_MAX_MB', 10),
                      backups=int_opt(cfg, 'VAULT_LOG_BACKUPS', 5))

    raw_dirs = vault_dirs(cfg)
    if not raw_dirs:
        log('ERROR: BACKUP_DIR is not set in .env')
        return 1  # v1.36: ошибка конфигурации

    # v1.35: --refresh-users — обновление списка ящиков из API 360 (метод
    # «Состав организации (v2)»); USERS_AUTO_REFRESH — автообновление CSV.
    # v1.34: STATE_DIR — независимый каталог state; lock в нём же защищает
    # от параллельных прогонов из разных каталогов с одним STATE_DIR
    state_root = state_root_for(cfg, raw_dirs[0])
    state_dir_set = bool(str(cfg.get('STATE_DIR', '') or '').strip())
    try:
        os.makedirs(state_root, exist_ok=True)
    except OSError as e:
        log('ERROR: state directory %s is not writable: %s' % (state_root, e))
        return 1  # v1.36: ошибка конфигурации
    lock_path = acquire_lock(state_root)
    if lock_path is None:
        log('lock: another instance is running (%s), exiting'
            % os.path.join(state_root, _LOCK_NAME))
        return 4
    atexit.register(release_lock, lock_path)
    if state_dir_set:
        # v1.35.1: перенос прежнего state — после захвата lock, чтобы
        # параллельный экземпляр не запускал миграцию одновременно
        migrate_state(os.path.join(raw_dirs[0], '.backup_state'), state_root, log)

    log('=== y360_mail_vault %s ===' % VAULT_VERSION)

    dirs = raw_dirs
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
        # v1.36: ни один каталог BACKUP_DIR недоступен — хранилище
        return 5
    cfg['_VAULT_DIRS'] = ';'.join(good)
    if len(good) > 1:
        log('backup dirs (%d): %s' % (len(good), '; '.join(good)))
    root = good[0]
    if not state_dir_set:
        state_root = os.path.join(root, '.backup_state')

    tm = TokenManager(cfg.get('YANDEX_SERVICE_APP_ID', ''),
                      cfg.get('YANDEX_SERVICE_APP_SECRET', ''),
                      cfg.get('YANDEX_MAIL_TOKEN') or None)

    uid_by_email = {}
    csv_conflicts = []
    if args.only:
        mailboxes = sorted(dict.fromkeys(
            x.strip().lower() for x in args.only.split(',') if x.strip()))
        uid_by_email = {mb: '' for mb in mailboxes}
        # v1.39: --only не обходит сверку владения архива (owner_id): id
        # берём из CSV, при его отсутствии — из API 360, если настроен
        ufile_o = args.users_file or os.path.join(script_dir, 'y360_users.csv')
        dom_o = cfg.get('MAIL_DOMAIN', '') or ''
        cu = {}
        if os.path.isfile(ufile_o):
            try:
                for r in read_users_csv(ufile_o, dom_o):
                    e = (r.get('email') or '').strip().lower()
                    if e:
                        cu.setdefault(e, r.get('uid') or '')
            except Exception:
                cu = {}
        for mb in mailboxes:
            if cu:
                if mb in cu:
                    uid_by_email[mb] = cu.get(mb) or ''
                elif dom_o and ('%s@%s' % (mb, dom_o)) in cu:
                    uid_by_email[mb] = cu['%s@%s' % (mb, dom_o)] or ''
        if any(not uid_by_email[mb] for mb in mailboxes):
            org_id = (cfg.get('Y360_ORG_ID') or '').strip()
            api_token = (cfg.get('Y360_API_TOKEN')
                         or cfg.get('YANDEX_MAIL_TOKEN') or '').strip()
            if org_id and api_token:
                try:
                    _mbs, api_uids, _p, _n = mailboxes_from_api(
                        org_id, api_token, None, dom_o)
                except Exception as e:
                    api_uids = {}
                    log('[WARN] --only: owner ids not resolved from API: %s'
                        % errstr(e)[:120])
                for mb in mailboxes:
                    if not uid_by_email[mb]:
                        v = api_uids.get(mb, '')
                        if not v and dom_o:
                            v = api_uids.get('%s@%s' % (mb, dom_o), '')
                        uid_by_email[mb] = v
        log('mailboxes from --only: %d (owner ids resolved: %d/%d)'
            % (len(mailboxes),
               sum(1 for mb in mailboxes if uid_by_email.get(mb)),
               len(mailboxes)))
    else:
        ufile = args.users_file or os.path.join(script_dir, 'y360_users.csv')
        if args.refresh_users:
            # v1.35: обновить список из API и выйти (с --dry-run — без записи)
            rep = refresh_users(cfg, ufile, log, dry=args.dry_run)
            if rep is None:
                return 2
            for line in report_users_refresh(rep):
                log(line)
            return 0
        # v1.35: автообновление CSV из API 360 (USERS_AUTO_REFRESH=1)
        if str(cfg.get('USERS_AUTO_REFRESH', '0')).strip() in ('1', 'true', 'yes'):
            refresh_h = int_opt(cfg, 'USERS_REFRESH_H', 24)
            need = not os.path.isfile(ufile)
            if not need:
                need = refresh_h == 0 or (
                    (time.time() - os.path.getmtime(ufile)) / 3600.0) >= refresh_h
            if need:
                rep = refresh_users(cfg, ufile, log, dry=args.dry_run)
                if rep is None:
                    if not os.path.isfile(ufile):
                        log('ERROR: users refresh failed and no CSV (%s) to continue '
                            'with' % ufile)
                        return 2
                    log('users refresh: keeping existing CSV (refresh failed)')
                else:
                    for line in report_users_refresh(rep):
                        log(line)
        if os.path.isfile(ufile):
            rows = read_users_csv(ufile, cfg.get('MAIL_DOMAIN', ''))
            mailboxes, uid_by_email, csv_conflicts = dedup_mailboxes(rows, log)
            excl = len([r for r in rows if not r['include']])
            off = len([r for r in rows if r['status']])
            log('mailboxes from CSV %s: %d (manual exclude: %d, '
                'blocked/dismissed/gone: %d)' % (ufile, len(mailboxes), excl, off))
        elif cfg.get('Y360_ORG_ID'):
            api_token = (cfg.get('Y360_API_TOKEN') or cfg.get('YANDEX_MAIL_TOKEN')
                         or '').strip()
            if not api_token:
                log('ERROR: no CSV (%s), and the Y360 API needs a token: '
                    'Y360_API_TOKEN (directory:read_users) or YANDEX_MAIL_TOKEN'
                    % ufile)
                return 2
            mailboxes, uid_by_email, saved_path, saved_n = mailboxes_from_api(
                cfg['Y360_ORG_ID'], api_token, save_csv=ufile,
                domain=cfg.get('MAIL_DOMAIN', ''))
            log('mailboxes from Y360 API (org %s): %d' % (cfg['Y360_ORG_ID'], len(mailboxes)))
            if saved_path:
                log('mailbox list saved to %s (%d entries) — future runs load '
                    'it from the file (edit include=false manually)'
                    % (saved_path, saved_n))
        else:
            log('ERROR: mailbox list not found.')
            log('  - no CSV: %s (place y360_users.csv next to the script or pass --users-file)' % ufile)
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
    if args.recreate and not args.yes:
        # v1.32: пересоздание архивов — отдельное явное подтверждение
        log('CANCEL: --recreate требует явного подтверждения (--yes). '
            'Прежние копии будут сохранены как отдельные генерации, '
            'но повторная заливка всех писем нагружает сервер.')
        return 1
    if not mailboxes:
        log('ERROR: mailbox list is empty (check include=false in CSV)')
        return 1  # v1.36: ошибка конфигурации
    if not args.yes and not args.only and not args.limit and len(mailboxes) > 50:
        log('CANCEL: %d mailboxes > 50. For a pilot use --only/--limit, '
            'for a full run — --yes.' % len(mailboxes))
        return 1

    threads = args.threads or int_opt(cfg, 'VAULT_THREADS', 4)
    win_days = int(cfg.get('MAIL_SYNC_DAYS', 0))
    log('mailboxes %d, threads %d, directory %s%s%s; window: %s'
        % (len(mailboxes), threads, root, ' [FULL]' if args.full else '',
           ' [RECREATE]' if args.recreate else '',
           ('%d days' % win_days) if win_days > 0 else 'full history'))
    if args.dry_run:
        log('dry-run: access, folders and counters; no message download')

    lock = threading.Lock()
    report = []
    t_start = time.time()
    ok_n = 0
    partial_n = 0
    error_n = 0
    incomplete_n = 0
    blocked_n = 0
    skipped_n = 0
    exc_n = 0
    interrupted_n = 0
    user_delay = int_opt(cfg, 'USER_DELAY_MS', 500) / 1000.0
    # журнал ошибок пишется строка за строкой (не теряется при прерывании прогона)
    errors_log = ErrorsLog(None if args.dry_run
                           else os.path.join(root, 'vault_errors.csv'))
    # v1.35.1: конфликты CSV-записей фиксируются в реестре ошибок
    for cemail in csv_conflicts:
        if errors_log is not None:
            errors_log.append((time.strftime('%Y-%m-%d %H:%M:%S'), cemail, '',
                               '', 'list-conflict: contradictory CSV entries '
                                   '— excluded from backup'))

    # v1.34: реестр закрепления ящиков за томами + блокировка его обновлений
    placement, pcorrupt = load_placement_ex(state_root)
    if pcorrupt:
        log('[WARN] placement registry corrupted (placement.json) — new '
            'mailboxes are blocked until manual resolution')
        if errors_log is not None:
            errors_log.append((time.strftime('%Y-%m-%d %H:%M:%S'), '', '', '',
                               'placement-registry-corrupted: new mailboxes '
                               'blocked until manual resolution'))
    plock = threading.Lock()

    def worker(mb):
        if user_delay:
            time.sleep(user_delay * random.random())
        mdir, merr = resolve_mailbox_dir(mb, cfg, root, placement,
                                         placement_corrupt=pcorrupt)
        if mdir is None:
            # недоступен закреплённый том / дубли на нескольких томах / нет
            # резерва: ящик пропускается, перенос на другой том НЕ выполняется
            log('%s | skipped: %s' % (mb, merr))
            if errors_log is not None:
                errors_log.append((time.strftime('%Y-%m-%d %H:%M:%S'), mb, '', '',
                                   'volume-unavailable: %s' % merr))
            return ('skipped', [])
        with plock:
            if placement.get(mb) != mdir:
                # закрепление нового ящика или найденного по факту (infer);
                # v1.35.1: сбой записи реестра — ящик блокируется (нельзя
                # копировать без закрепления тома в реестре).
                # v1.36: в --dry-run реестр не изменяется
                placement[mb] = mdir
                if not args.dry_run:
                    try:
                        save_placement(state_root, placement)
                    except OSError as pe:
                        msg = ('placement-save-failed: cannot save placement '
                               'registry: %s' % errstr(pe))
                        log('%s | [WARN] %s' % (mb, msg))
                        if errors_log is not None:
                            errors_log.append((time.strftime(
                                '%Y-%m-%d %H:%M:%S'), mb, '', '', msg))
                        return ('blocked',
                                [('-', 0, 0, 0, 0, msg, 'error',
                                  uid_by_email.get(mb, ''), 0, 0, 0, 0.0,
                                  '', '')])
        return backup_user(mb, cfg, tm, mdir, state_root, log,
                           full=args.full, dry=args.dry_run,
                           errlog=errors_log, stop=stop,
                           recreate=args.recreate,
                           owner_uid=uid_by_email.get(mb, ''))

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
                exc_n += 1
                with lock:
                    report.append((mb, '', '-', 'error', '', '', '', '', '',
                                   '', '', '', '', errstr(e)[:200]))
                continue
            if status == 'skipped':
                with lock:
                    skipped_n += 1
                    # v1.36: пропущенный ящик виден в отчёте единым форматом
                    report.append((mb, uid_by_email.get(mb, ''), '-',
                                   'skipped', '', '', '', '', '', '', '', '',
                                   '', ''))
                continue
            if status == 'ok':
                ok_n += 1
            elif status == 'blocked':
                blocked_n += 1
            elif status == 'partial':
                partial_n += 1
            elif status == 'error':
                error_n += 1
            elif status == 'incomplete':
                incomplete_n += 1
            elif status == 'interrupted':
                interrupted_n += 1
            with lock:
                for r in rows:
                    # v1.36: отчёт в порядке CSV-заголовка (login уже добавлен):
                    # (login, employee_id, folder, status, folder_total,
                    #  copied, retried, queued, skipped, bytes, sec,
                    #  last_success, storage, error)
                    report.append((mb, r[7], r[0], r[6], r[2], r[1], r[4],
                                   r[8], r[9], r[10], r[11], r[12], r[13],
                                   r[5]))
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

    run_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    stamp = datetime.now().strftime('%Y%m%d_%H%M')
    report_path = os.path.join(root, 'vault_report_%s.csv' % stamp)
    # v1.36: единая структура CSV (15 полей) для всех строк, включая
    # пропущенные и заблокированные ящики; папка и статус — на каждой строке.
    # --dry-run отчёт не записывает (никаких изменений в хранилище)
    if args.dry_run:
        report_path = '(dry-run: report not written)'
    else:
        try:
            with open(report_path, 'w', encoding='utf-8-sig',
                      newline='') as fh:
                w = csv.writer(fh, delimiter=';')
                w.writerow(('run', 'login', 'employee_id', 'folder', 'status',
                            'folder_total', 'copied', 'retried', 'queued_uids',
                            'skipped_uids', 'data_mb', 'duration_s',
                            'last_success', 'storage', 'error'))
                for r in report:
                    try:
                        data_mb = '%.3f' % (float(r[9] or 0) / 1048576.0)
                    except (TypeError, ValueError):
                        data_mb = ''
                    try:
                        dur_s = '%.1f' % float(r[10] or 0)
                    except (TypeError, ValueError):
                        dur_s = ''
                    w.writerow([run_ts, r[0], r[1], r[2], r[3], r[4], r[5],
                                r[6], r[7], r[8], data_mb, dur_s, r[11],
                                r[12], r[13]])
        except OSError as e:
            report_path = '(not written: %s)' % e

    def _num(idx):
        total = 0
        for r in report:
            try:
                total += int(r[idx] or 0)
            except (TypeError, ValueError):
                pass
        return total

    total_copied = _num(5)
    total_bytes = _num(9)
    total_queued = _num(7)
    total_skipped_uids = _num(8)
    log('==== Summary ====')
    # v1.36: машиночитаемая строка статусов + человекочитаемая сводка
    log('STATUS ok=%d partial=%d error=%d incomplete=%d skipped=%d '
        'interrupted=%d blocked=%d exc=%d total=%d'
        % (ok_n, partial_n, error_n, incomplete_n, skipped_n, interrupted_n,
           blocked_n, exc_n, len(mailboxes)))
    err_total = error_n + blocked_n + exc_n
    log('Итог прогона: всего %d · Успешно %d · Частично %d · Ошибка %d · '
        'Неполная копия %d · Пропущено %d · Прервано %d'
        % (len(mailboxes), ok_n, partial_n, err_total, incomplete_n,
           skipped_n, interrupted_n))
    dur = time.time() - t_start
    if interrupted:
        log('Прогон прерван пользователем; следующий прогон продолжит с '
            'последних сохранённых точек (без дублей)')
    log('Скопировано за прогон: %d писем, %.1f МБ, %.1f пис/с (%.1f мин) '
        '-> %s'
        % (total_copied, total_bytes / 1048576.0,
           total_copied / max(dur, 0.1), dur / 60.0, report_path))
    log('В очереди повторной обработки: %d; окончательно пропущено: %d'
        % (total_queued, total_skipped_uids))
    frees = []
    for d in raw_dirs:
        f = disk_free_bytes(d)
        frees.append('%s: %s' % (d, ('%.1f ГБ' % (f / 1073741824.0))
                                 if f is not None else 'н/д'))
    log('Свободное место: %s' % '; '.join(frees))
    if interrupted:
        return 130
    # v1.36: стабильные коды возврата (README «Коды возврата»):
    # 0 — все ящики ok; 1 — ошибка конфигурации; 2 — ошибки прогона
    # (blocked/исключения/папки с ошибками); 3 — частично успешный
    # (partial/incomplete, ошибок нет); 4 — уже запущенный экземпляр;
    # 5 — недоступность хранилища (все ящики пропущены)
    if skipped_n == len(mailboxes) and skipped_n:
        return 5
    if exc_n or blocked_n or error_n:
        return 2
    if ok_n == len(mailboxes):
        return 0
    if partial_n or incomplete_n:
        return 3
    return 2


if __name__ == '__main__':
    sys.exit(main())
