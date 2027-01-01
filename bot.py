# -*- coding: utf-8 -*-
"""Telegram-бот онлайн-записи «Культура by Alexandrova».

Работает с той же базой Supabase, что и панель (те же таблицы и замок).
Хостинг: Render (Free, Web Service). Внутри — long polling + health-check на $PORT.

Переменные окружения:
  BOT_TOKEN      — токен от BotFather
  KULTURA_KEY    — секретный код замка базы (тот же, что вводится в панели)
  ADMIN_CHAT_ID  — (опционально) chat id администратора для уведомлений; узнать: /id
"""
import asyncio
import base64
import copy
import hashlib
import hmac
import html
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone

import aiohttp
from aiohttp import web

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (BotCommand, BotCommandScopeChat, BufferedInputFile,
                           CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           KeyboardButton, MenuButtonWebApp, Message, ReplyKeyboardMarkup,
                           ReplyKeyboardRemove, WebAppInfo)

import booking_core as bc

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('kultura')

BOT_TOKEN = os.environ.get('BOT_TOKEN', '')
KULTURA_KEY = os.environ.get('KULTURA_KEY', '')
ADMIN_CHAT_ID = int(os.environ.get('ADMIN_CHAT_ID') or 0)
SUPPORT_CHAT_ID = int(os.environ.get('SUPPORT_CHAT_ID') or 0)

SB_URL = 'https://seoysybwquzquszafemm.supabase.co'
SB_KEY = 'sb_publishable_udJ3Xv0qWUWi0p02E_OGiQ_ImVSq6aP'

MINIAPP_URL = 'https://shnuxi.github.io/kultura/miniapp.html'  # П.2: мини-приложение (GitHub Pages)

STATE = {'clients': [], 'services': [], 'appointments': [], 'settings': {}}
PENDING = {}  # user_id -> {'name','phone','serviceId','date','time'}
HTTP = None
bot = None
dp = Dispatcher(storage=MemoryStorage())
LAST_REFRESH = 0  # время последнего успешного refresh()
TASKS = {}  # фоновые задачи: reminders / invites / watch / keepalive / pingwatch
LAST_EXTERNAL_PING = 0.0  # последний внешний запрос к health-check (cron-job.org / браузер)
LAST_SELF_PING = 0.0  # последний собственный пинг (страховка внутри бота)
PING_WARN_AT = 13 * 60  # сек без внешнего пинга -> предупреждение в поддержку
PING_WARN_COOLDOWN = 3600  # предупреждения о пинге не чаще раза в час
PING_LAST_WARN = 0.0
BOOT_TS = time.time()  # время старта процесса — для аптайма в /diag

# ---------------- живой E2E мини-аппа ----------------
MINI_TEST_TG = 900000001  # фейковый Telegram-ID тестового клиента
MINI_TEST_NAME = '🧪 Тест Мини-апп'
MINI_TEST_PHONE = '+7 000 000-00-00'
MINI_TEST_LAST_TS = 0.0
MINI_TEST_LAST_OK = None
MINI_TEST_LAST_DETAIL = ''


# ---------------- Supabase ----------------
def sb_headers():
    return {
        'apikey': SB_KEY,
        'Authorization': 'Bearer ' + SB_KEY,
        'Content-Type': 'application/json',
        'x-kultura-key': KULTURA_KEY,
    }


async def sb_get(table):
    async with HTTP.get('%s/rest/v1/%s?select=id,data' % (SB_URL, table), headers=sb_headers()) as r:
        if r.status != 200:
            raise RuntimeError('GET %s -> %s' % (table, r.status))
        rows = await r.json()
        return [row.get('data') for row in rows]


async def sb_upsert(table, rows):
    hdr = sb_headers()
    hdr['Prefer'] = 'resolution=merge-duplicates,return=minimal'
    async with HTTP.post('%s/rest/v1/%s?on_conflict=id' % (SB_URL, table), headers=hdr, json=rows) as r:
        if r.status not in (200, 201, 204):
            raise RuntimeError('POST %s -> %s %s' % (table, r.status, (await r.text())[:200]))


async def sb_upsert_one(table, record):
    await sb_upsert(table, [{'id': record['id'], 'data': record}])


async def sb_rpc(name, args):
    async with HTTP.post('%s/rest/v1/rpc/%s' % (SB_URL, name), headers=sb_headers(), json=args) as r:
        if r.status != 200:
            raise RuntimeError('RPC %s -> %s %s' % (name, r.status, (await r.text())[:200]))
        return await r.json()


async def sb_get_where(table, query):
    async with HTTP.get('%s/rest/v1/%s?select=id,data&%s' % (SB_URL, table, query), headers=sb_headers()) as r:
        if r.status != 200:
            raise RuntimeError('GET %s -> %s' % (table, r.status))
        return await r.json()


async def sb_delete(table, item_id):
    async with HTTP.delete('%s/rest/v1/%s?id=eq.%s' % (SB_URL, table, item_id), headers=sb_headers()) as r:
        if r.status not in (200, 204):
            raise RuntimeError('DELETE %s -> %s' % (table, r.status))


def sb_json_filter(field, val):
    # Фильтр PostgREST по полю внутри data: data->>field=eq.val (с экранированием URL).
    import urllib.parse as _up
    return _up.quote('data->>%s' % field, safe='') + '=eq.' + _up.quote(str(val), safe='')


def mini_sign_init(tg_id, bad=False):
    # initData, подписанная по правилам Telegram — для живого E2E мини-аппа.
    # С 01.01.2027 Telegram подписывает hash по data_check_string из ДЕКОДИРОВАННЫХ
    # значений всех полей (матрица mini_diag_auth это установила на реальных initData).
    import urllib.parse as _up
    user = {'id': tg_id, 'first_name': 'Тест', 'last_name': 'Мини-апп', 'username': 'selftest_mini'}
    auth = int(time.time())
    pairs = [
        'auth_date=%d' % auth,
        'user=' + _up.quote(json.dumps(user, ensure_ascii=False, separators=(',', ':'))),
    ]
    pairs_dec = [
        'auth_date=%d' % auth,
        'user=' + json.dumps(user, ensure_ascii=False, separators=(',', ':')),
    ]
    dcs = chr(10).join(sorted(pairs_dec))
    secret = hmac.new(b'WebAppData', (BOT_TOKEN or '').encode(), hashlib.sha256).digest()
    sig = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    if bad:
        sig = '0' * 64
    return '&'.join(pairs) + '&hash=' + sig


async def mini_test_cleanup():
    # Убрать тестовые данные мини-аппа: клиент tg=MINI_TEST_TG и все его записи.
    appts = await sb_get_where('appointments', sb_json_filter('tg', MINI_TEST_TG))
    for a in appts:
        await sb_delete('appointments', a['id'])
    rows = await sb_get_where('clients', sb_json_filter('tg', MINI_TEST_TG))
    for c in rows:
        await sb_delete('clients', c['id'])


def b36(n):
    d = '0123456789abcdefghijklmnopqrstuvwxyz'
    s = ''
    while n:
        s = d[n % 36] + s
        n //= 36
    return s or '0'


def uid():
    return b36(int(time.time() * 1000)) + ''.join(random.choice('0123456789abcdefghijklmnopqrstuvwxyz') for _ in range(5))


async def log_event(src, ev, msg):
    """Событие в таблицу logs (src='bot'). Не роняет бота при сбое."""
    try:
        rec = {'id': uid(), 'ts': datetime.now(bc.MOSCOW).isoformat(timespec='milliseconds'),
               'src': src, 'type': ev, 'msg': msg}
        await sb_upsert_one('logs', rec)
    except Exception:
        pass


async def refresh():
    try:
        cl = await sb_get('clients')
        sv = await sb_get('services')
        ap = await sb_get('appointments')
        st = await sb_get('settings')
        STATE['clients'] = cl
        STATE['services'] = sv
        STATE['appointments'] = ap
        STATE['settings'] = st[0] if st else {}
        global LAST_REFRESH
        LAST_REFRESH = time.time()
    except Exception as e:
        log.warning('refresh не удался — работаем на старых данных: %s', e)
        await notify_fail('refresh', e)


# ---------------- вспомогательное ----------------
def find_client_by_tg(tg):
    return next((c for c in STATE['clients'] if c.get('tg') == tg), None)


def find_client(cid):
    return next((c for c in STATE['clients'] if c.get('id') == cid), None)


def find_client_by_phone(ph):
    key = bc.phone_key(ph)
    if not key:
        return None
    return next((c for c in STATE['clients'] if bc.phone_key(c.get('phone') or '') == key), None)


def find_service(sid):
    return next((s for s in STATE['services'] if s.get('id') == sid), None)


def find_client(cid):
    return next((c for c in STATE['clients'] if c.get('id') == cid), None)


CAT_BY_NAME = {
    'Реконструкция ORGANIC BROW': 'brows',
    'Сет 1. ORGANIC BROW: глубокий уход без коррекции и окрашивания': 'brows',
    'Сет 2. ORGANIC BROW: уход + коррекция без окрашивания': 'brows',
    'Сет 3. ORGANIC BROW: уход + коррекция и окрашивание': 'brows',
    '«Я впервые у вас, доверяю вашему взгляду» / консультация при встрече': 'brows',
    'Деликатное осветление + коррекция, окрашивание и уход': 'brows',
    'Долговременная укладка (носибельность 1,5–2 месяца)': 'brows',
    'Коррекция бровей': 'brows',
    'Ламинирование бровей без окрашивания + коррекция и уход': 'brows',
    'Окрашивание бровей без коррекции и ухода': 'brows',
    'Оформление бровей / окрашивание + коррекция': 'brows',
    'Мужское оформление бровей': 'men',
    'Мужская коррекция бровей': 'men',
    'Комплекс ORGANIC & ламинирование ресниц': 'lashes',
    'Ламинирование бровей + ламинирование ресниц': 'lashes',
    'Ламинирование бровей с окрашиванием & ламинирование ресниц': 'lashes',
    'Оформление бровей + ламинирование ресниц': 'lashes',
    'Исправление неудачного ламинирования ресниц': 'lashes',
    'Корейское ламинирование ресниц': 'lashes',
    'Ламинирование ресниц комплекс': 'lashes',
    'Окрашивание ресниц': 'lashes',
    'Снятие наращенных ресниц': 'lashes',
}
SUB_BY_NAME = {
    'Сет 1. ORGANIC BROW: глубокий уход без коррекции и окрашивания': 'Сеты',
    'Сет 2. ORGANIC BROW: уход + коррекция без окрашивания': 'Сеты',
    'Сет 3. ORGANIC BROW: уход + коррекция и окрашивание': 'Сеты',
    'Комплекс ORGANIC & ламинирование ресниц': 'Комплексы',
    'Ламинирование бровей + ламинирование ресниц': 'Комплексы',
    'Ламинирование бровей с окрашиванием & ламинирование ресниц': 'Комплексы',
    'Оформление бровей + ламинирование ресниц': 'Комплексы',
    'Ламинирование ресниц комплекс': 'Комплексы',
}


def cat_of(s):
    c = s.get('cat')
    if c:
        return c
    return CAT_BY_NAME.get(s.get('name') or '', '')


def sub_of(s):
    v = s.get('sub')
    if v is not None:
        return v
    return SUB_BY_NAME.get(s.get('name') or '', '')


def cats_present():
    seen = []
    for s in STATE['services']:
        c = cat_of(s)
        if c not in seen:
            seen.append(c)
    order = [c for c in ['brows', 'lashes', 'men', ''] if c in seen]
    rest = [c for c in seen if c not in order]
    return order + rest


def cat_code(c):
    return c if c else 'R'


def cat_by_code(code):
    return '' if code == 'R' else code


def svc_price_of(s):
    return s.get('dur') or 30


def he(s):
    """SECURITY 30.12: экранирование пользовательских полей в HTML-сообщениях.
    Бот шлёт всё с parse_mode='HTML'; имя с '<' роняло доставку уведомлений."""
    return html.escape(str(s or ''), quote=False)


async def send_admin(text, reply_markup=None):
    if ADMIN_CHAT_ID:
        try:
            await bot.send_message(ADMIN_CHAT_ID, text, reply_markup=reply_markup)
        except Exception as e:
            log.warning('НЕ доставлено админу (%s): %s', e, text[:200])


async def send_support(text):
    if SUPPORT_CHAT_ID:
        try:
            await bot.send_message(SUPPORT_CHAT_ID, text)
        except Exception as e:
            log.warning('не удалось отправить уведомление в поддержку: %s', e)


SUPPORT_LAST = {}  # кто последним задал вопрос в поддержку: chat_id клиента
LAST_ALERTS = {}
ALERT_COOLDOWN = 600  # одинаковый сбой — не чаще раза в 10 минут
TESTFAIL_ARMED = False  # /testfail: взведённая «мина» — watch_pass уронится настоящей ошибкой


def alert_due(key):
    now = time.time()
    if now - LAST_ALERTS.get(key, 0) < ALERT_COOLDOWN:
        return False
    LAST_ALERTS[key] = now
    return True


async def notify_fail(source, err, force=False):
    """Критический сбой: уведомление и мастеру, и в поддержку. force=True — ручная проверка без кулдауна."""
    if not force and not alert_due('%s:%s' % (source, type(err).__name__)):
        return
    txt = '🚨 Сбой бота [%s]: %s: %s' % (source, type(err).__name__, err)
    await log_event('bot', 'fail', txt)
    await send_admin(txt)
    await send_support(txt)


@dp.errors()
async def on_unhandled_error(event, exception: Exception):
    """Любое падение обработчика сообщения: «Сбой бота» в чат и журнал — без ручного
    просмотра логов Render. Спам не идёт: одинаковый сбой — не чаще раза в 10 минут."""
    await notify_fail('handler', exception)


# ---------------- чаты поддержки ----------------

async def tickets_rows():
    try:
        return await sb_get('support_tickets')
    except Exception as e:
        log.warning('support_tickets недоступна (%s) — работаем без тикетов', e)
        return None


def ticket_num(t):
    return int(t.get('n') or 1)


async def get_open_ticket(client_id):
    rows = await tickets_rows()
    if rows is None:
        return None
    open_ = [r for r in rows if r.get('client_id') == client_id and r.get('status') == 'open']
    if not open_:
        return None
    return max(open_, key=ticket_num)


async def open_ticket(client_id):
    """Открыть новый чат поддержки или вернуть текущий. (ticket, created) или (None, False)."""
    rows = await tickets_rows()
    if rows is None:
        return None, False
    open_ = [r for r in rows if r.get('client_id') == client_id and r.get('status') == 'open']
    if open_:
        return max(open_, key=ticket_num), False
    n = max([ticket_num(r) for r in rows], default=0) + 1
    t = {'id': uid(), 'n': n, 'client_id': client_id, 'status': 'open',
         'created_at': bc.now_ds(), 'updated_at': bc.now_ds()}
    try:
        await sb_upsert_one('support_tickets', t)
        await log_event('bot', 'ticket_open', 'открыт тикет #%s' % n)
    except Exception as e:
        log.warning('не удалось создать тикет: %s', e)
        return None, False
    return t, True


async def close_ticket(t):
    t['status'] = 'closed'
    t['closed_at'] = bc.now_ds()
    t['updated_at'] = bc.now_ds()
    await sb_upsert_one('support_tickets', t)
    await log_event('bot', 'ticket_close', 'закрыт тикет #%s' % ticket_num(t))


def open_tickets_sorted(rows):
    return sorted([r for r in rows if r.get('status') == 'open'],
                  key=lambda r: (r.get('updated_at') or r.get('created_at') or '', ticket_num(r)))


def photo_bytes(data_url):
    try:
        if data_url and ',' in data_url:
            return base64.b64decode(data_url.split(',', 1)[1])
    except Exception:
        pass
    return None


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def miniapp_kb():
    # Кнопка-ссылка на мини-апп для подсказок в чате (открывает ап с initData).
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text='🌐 Открыть мини-апп', web_app=WebAppInfo(url=MINIAPP_URL))]])


def main_menu():
    # Запись переехала в мини-апп: в постоянном меню только поддержка и кнопка мини-аппа.
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text='🛟 Техподдержка')],
        [KeyboardButton(text='🌐 Запись в мини-аппе', web_app=WebAppInfo(url=MINIAPP_URL))],
    ], resize_keyboard=True, is_persistent=True,
       input_field_placeholder='Выберите действие 👇')


def contact_kb():
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text='📱 Поделиться контактом', request_contact=True)],
        [KeyboardButton(text='✍️ Ввести вручную')],
    ], resize_keyboard=True, one_time_keyboard=True)


CAT_EMOJI = {'brows': '🪶', 'lashes': '✨', 'men': '💈', '': '✦'}
CAT_INV_DEFAULTS = {'brows': 30, 'lashes': 60, 'men': 30, 'other': 60}
CAT_INV_TEXT = {'brows': 'брови', 'lashes': 'ресницы', 'men': 'уход для мужчин', 'other': 'уход'}
INV_CAT_LABELS = {'brows': 'Брови', 'lashes': 'Ресницы', 'men': 'Мужское', 'other': 'Прочее'}
DEFAULT_INVITE_TEXT = ('{имя}, давно не виделись! 👋 Пора обновить {услуга} ✨\n'
                       'На балансе у Вас бонусы: {бонус} — применим при записи.\n'
                       'Записаться можно онлайн 👇')


def inv_cfg():
    cfg = (STATE.get('settings') or {}).get('inv')
    return cfg if isinstance(cfg, dict) else {}


def inv_days(cat):
    days = inv_cfg().get('days') or {}
    try:
        v = int(days.get(cat, CAT_INV_DEFAULTS.get(cat, 60)))
    except (TypeError, ValueError):
        v = CAT_INV_DEFAULTS.get(cat, 60)
    return max(1, min(365, v))


def inv_text(cat):
    txt = (inv_cfg().get('text') or {}).get(cat) or ''
    return txt if txt.strip() else DEFAULT_INVITE_TEXT


def inv_window():
    cfg = inv_cfg()
    try:
        h0 = int(cfg.get('start', 10))
        h1 = int(cfg.get('end', 22))
    except (TypeError, ValueError):
        h0, h1 = 10, 22
    return max(0, min(23, h0)), max(1, min(24, h1))


def inv_window_ok():
    h0, h1 = inv_window()
    h = datetime.now(timezone(timedelta(hours=3))).hour
    return h0 <= h < h1


def group_services(cat):
    """Структура как в панели: услуги без подпапки первыми, затем подпапки в порядке появления."""
    items = [s for s in STATE['services'] if cat_of(s) == cat]
    items.sort(key=lambda s: (s.get('name') or ''))
    subs = {}
    main = []
    for s in items:
        sb = sub_of(s)
        if sb:
            subs.setdefault(sb, []).append(s)
        else:
            main.append(s)
    return main, subs


# ---------------- FSM ----------------
class Book(StatesGroup):
    tech = State()
    fbreason = State()
    payamount = State()


def header_photo_bytes():
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'header.jpg'), 'rb') as f:
            return f.read()
    except OSError:
        return None


START_CAPTION = ('❓ Что умеет этот бот?\n'
                 'Запись — онлайн в мини-приложении (кнопка ниже): услуги, дни, бонусы — в паре тапов.\n'
                 'Поддержка — кнопкой «🛟 Техподдержка».\n\n'
                 'Культура безупречности by Alexandrova.\n'
                 'Культура — искусство быть собой.')


async def send_miniapp_hint(chat_id):
    # П.2-фикс 20.12: inline-кнопка открывает мини-апп с initData (в отличие от клавиатурной).
    try:
        await bot.send_message(chat_id, '🌐 Быстрая запись — в мини-аппе (кнопка ниже).\nОн же всегда доступен по кнопке «🌐 Запись» рядом с полем ввода.',
                               reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                                   [InlineKeyboardButton(text='🌐 Запись в мини-аппе',
                                                         web_app=WebAppInfo(url=MINIAPP_URL))]]))
    except Exception as e:
        log.warning('не удалось отправить подсказку мини-аппа: %s', e)


@dp.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    PENDING.pop(m.chat.id, None)
    pb = header_photo_bytes()
    if pb:
        try:
            await bot.send_photo(m.chat.id, BufferedInputFile(pb, 'culture.jpg'),
                                 caption=START_CAPTION, reply_markup=main_menu())
            await send_miniapp_hint(m.chat.id)
            return
        except Exception as e:
            log.warning('не удалось отправить фото шапки: %s', e)
    await m.answer('Здравствуйте! ✨ Бот студии «КУЛЬТУРА by Alexandrova».\n\n'
                   'Запись — в мини-приложении (кнопка ниже), поддержка — кнопкой «🛟 Техподдержка».',
                   reply_markup=main_menu())
    await send_miniapp_hint(m.chat.id)


@dp.message(Command('id'))
async def cmd_id(m: Message):
    # П.10-докрутка 14.12: /id отвечает только админу и поддержке — у клиентов только /start.
    if m.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        return
    await m.answer('Ваш chat id (для уведомлений администратору):\n<code>%s</code>' % m.chat.id)


@dp.callback_query(F.data == 'home')
async def cb_home(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.clear()
    PENDING.pop(c.from_user.id, None)
    await c.message.answer('✨ КУЛЬТУРА — главное меню:', reply_markup=main_menu())


@dp.message(F.contact)
async def h_any_contact(m: Message, state: FSMContext):
    """Контакт вне записи: из профиля (📱 Обновить телефон) или присланный вручную."""
    ct = m.contact
    if not ct or not ct.phone_number:
        return
    await state.clear()
    ph = bc.norm_phone(ct.phone_number)
    if not ph:
        await m.answer('Не похоже на телефон. Попробуйте ещё раз 👇', reply_markup=contact_kb())
        return
    name = re.sub(r'[<>&"]', '', (ct.first_name or m.from_user.first_name or '')).strip()[:60]
    cl = find_client_by_tg(m.chat.id)
    if cl:
        upd = False
        if (cl.get('phone') or '') != ph:
            cl['phone'] = ph
            upd = True
        if not cl.get('name') and name:
            cl['name'] = name
            upd = True
        if upd:
            try:
                await sb_upsert_one('clients', cl)
            except Exception as e:
                await notify_fail('contact', e)
        await m.answer('📱 Телефон сохранён: %s' % ph, reply_markup=main_menu())
        return
    cl2 = find_client_by_phone(ph)
    if cl2 is not None and cl2.get('tg') and cl2.get('tg') != m.chat.id:
        await m.answer('📱 Этот телефон уже закреплён за другим профилем. Если это ошибка — напишите администратору.')
        return
    if cl2 is not None:
        cl2['tg'] = m.chat.id
        if not cl2.get('name') and name:
            cl2['name'] = name
        try:
            await sb_upsert_one('clients', cl2)
        except Exception as e:
            await notify_fail('contact', e)
        await m.answer('📱 Нашёл Ваш профиль по телефону и привязал к Telegram ✨', reply_markup=main_menu())
    else:
        cl = {'id': uid(), 'name': name, 'phone': ph, 'note': '', 'tg': m.chat.id}
        STATE['clients'].append(cl)
        try:
            await sb_upsert_one('clients', cl)
        except Exception as e:
            await notify_fail('contact', e)
        await m.answer('📱 Сохранил Ваш контакт ✨ Теперь Вы всегда на связи.', reply_markup=main_menu())


@dp.callback_query(F.data == 'tech')
async def cb_tech(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(Book.tech)
    await c.message.answer('🛟 Опишите, что случилось — одним сообщением.\nПоддержка ответит вам здесь.',
                           reply_markup=ReplyKeyboardRemove())


# --- П.6: постоянное меню — кнопки всегда внизу чата, работают в любой момент ---

MENU_BTNS = ('✨ Записаться', '🗓 Мои записи', '👤 Мой профиль', '🛟 Техподдержка')


async def menu_action(m: Message, state: FSMContext) -> bool:
    """Обработка нажатия постоянного меню. True — текст совпал с кнопкой меню.
    Вызывается и из FSM-вводов, чтобы кнопка меню никогда не попадала в поле ввода.
    Запись/записи/профиль переехали в мини-апп: старые кнопки отвечают подсказкой."""
    t = (m.text or '').strip()
    if t == '✨ Записаться':
        await state.clear()
        PENDING.pop(m.chat.id, None)
        await m.answer('✨ Запись переехала в мини-приложение — там удобно выбрать услугу, день и время. Кнопка ниже 👇',
                       reply_markup=miniapp_kb())
        return True
    if t == '🗓 Мои записи':
        await state.clear()
        await m.answer('🗓 Записи и отмены — в мини-аппе, вкладка «Записи». Кнопка ниже 👇', reply_markup=miniapp_kb())
        return True
    if t == '👤 Мой профиль':
        await state.clear()
        await m.answer('👤 Профиль — в мини-аппе, вкладка «Профиль»: данные, бонусы и правила. Кнопка ниже 👇',
                       reply_markup=miniapp_kb())
        return True
    if t == '🛟 Техподдержка':
        await state.set_state(Book.tech)
        await m.answer('🛟 Опишите, что случилось — одним сообщением.\nПоддержка ответит вам здесь.',
                       reply_markup=ReplyKeyboardRemove())
        return True
    return False


@dp.message(F.text.in_(MENU_BTNS))
async def h_menu(m: Message, state: FSMContext):
    await menu_action(m, state)


@dp.message(Book.tech)
async def h_tech(m: Message, state: FSMContext):
    if await menu_action(m, state):
        return
    await state.clear()
    text = (m.text or '').strip()
    if not text:
        await m.answer('Напишите, пожалуйста, текстом одним сообщением.', reply_markup=ReplyKeyboardRemove())
        return
    cl = find_client_by_tg(m.chat.id)
    SUPPORT_LAST['client'] = m.chat.id
    SUPPORT_LAST['time'] = time.time()
    uname = ('@%s' % m.from_user.username) if m.from_user.username else 'без username'
    ticket, created = await open_ticket(m.chat.id)
    label = ('Чат №%d' % ticket_num(ticket)) if ticket else ''
    head = ('🛟 %s · запрос от клиента' % label) if label else '🛟 Вопрос от клиента'
    body = ('%s\nИмя: %s\nТелефон: %s\nTelegram: %s (id %s)\n\n%s'
            % (head, he((cl or {}).get('name') or m.from_user.full_name), he((cl or {}).get('phone') or '—'),
               uname, m.chat.id, he(text)))
    body += '\n(новый чат)' if created else '\n(продолжение чата)'
    if SUPPORT_CHAT_ID:
        try:
            await bot.send_message(SUPPORT_CHAT_ID, body)
        except Exception as e:
            log.warning('не удалось переслать вопрос в поддержку: %s', e)
            await notify_fail('support', e)
            await send_admin(body + '\n(дубль: поддержка недоступна)')
    else:
        await send_admin(body + '\n(поддержка не настроена — запрос пойдёт админу)')
    if ticket and created:
        reply = ('🛟 Чат №%d открыт — запрос отправлен.\nПока чат открыт, можете писать сюда обычными сообщениями — всё дойдёт до поддержки. Когда вопрос решим, чат закроем.'
                 % ticket_num(ticket))
    elif ticket:
        reply = ('🛟 Запрос отправлен в чат №%d. Поддержка свяжется с Вами в ближайшее время.' % ticket_num(ticket))
    else:
        reply = '🛟 Запрос отправлен. Поддержка свяжется с Вами в ближайшее время.'
    await m.answer(reply, reply_markup=main_menu())


def bonus_max_pct():
    """Доля цены, которую можно закрыть бонусами за визит, % — из настройки
    «максимум списания» (bonusMaxPct); нет настройки — 15%. Настройка не может поднять лимит выше 15%."""
    raw = (STATE.get('settings') or {}).get('bonusMaxPct')
    return 15 if raw is None else min(15, max(0, int(raw)))


def exp_human(days):
    """П.11-докрутка: срок сгорания бонусов человеческими словами; иначе — дни."""
    return {30: 'месяц', 90: 'квартал', 182: 'полгода', 183: 'полгода',
            365: 'год', 366: 'год'}.get(int(days), '%d дн.' % int(days))


def bonus_rules_text(client_id=None):
    """П.11: правила бонусной программы — цифры берутся из актуальных настроек,
    чтобы текст никогда не расходился с механикой. client_id — показать личный баланс."""
    s = STATE.get('settings') or {}
    rate = int(s.get('bonusRate') or 0)
    pct = bonus_max_pct()
    exp = int(s.get('bonusExpireDays') or 0)
    lines = ['🎁 Бонусная программа студии «Культура»', '',
             '• За каждый выполненный визит возвращается %d%% от стоимости услуги бонусами.' % rate,
             '• Бонусами можно оплатить до %d%% стоимости следующего визита.' % pct]
    if exp > 0:
        lines.append('• Бонусы действуют %s с даты визита, затем сгорают. Гасятся старейшие первыми.' % exp_human(exp))
    else:
        lines.append('• Бонусы не сгорают.')
    lines += ['• При отмене визита бонусы возвращаются.',
              '• Бонусы — это скидка на будущие визиты: на деньги не обмениваются и между клиентами не переносятся.',
              '',
              'Условия могут меняться — актуальные всегда в этой справке.']
    if client_id:
        cl = find_client_by_tg(client_id)
        if cl:
            bs = bc.bonus_state(STATE.get('appointments') or [], s, cl)
            bal = 'Ваш баланс: %s' % bc.fmt_money(bs.get('bal') or 0)
            if bs.get('exp_sum') and bs.get('exp_date'):
                bal += '; сгорит %s до %s' % (bc.fmt_money(bs['exp_sum']), bc.fmt_day(bs['exp_date']))
            lines.insert(2, bal)
            lines.insert(3, '')
    return '\n'.join(lines)


@dp.message(Command('bonus', ignore_case=True))
async def cmd_bonus(m: Message):
    """П.11: правила бонусной программы одним сообщением; для известных клиентов — баланс и сгорание."""
    await m.answer(bonus_rules_text(m.from_user.id if m.from_user else None))
    await log_event('bot', 'bonus_rules', 'правила бонусной программы показаны')


async def set_status(c, appt_id, status, word):
    appt = next((a for a in STATE['appointments'] if a.get('id') == appt_id), None)
    if not appt or appt.get('tg') != c.from_user.id:
        await c.answer('Запись не найдена', show_alert=True)
        return
    old_st = appt.get('status')
    appt['status'] = status
    try:
        await sb_upsert_one('appointments', appt)
    except Exception as e:
        appt['status'] = old_st
        log.warning('не удалось сохранить статус: %s', e)
        await notify_fail('status', e)
        await c.answer('Не получилось, попробуйте ещё раз', show_alert=True)
        return
    svc = find_service(appt.get('serviceId'))
    await log_event('bot', 'appt_status', '%s -> %s: %s %s' % (old_st, status, appt.get('date'), appt.get('start')))
    await c.message.edit_reply_markup(reply_markup=None)
    await c.message.answer('Запись %s.' % word)
    if status == 'canceled':
        KNOWN_STATUS[appt['id']] = 'canceled'
        await send_admin('Клиент отменил запись: %s, %s %s%s'
                         % (appt.get('date'), appt.get('start'), he((svc or {}).get('name') or ''),
                            ' · 💸 бонусы вернутся клиенту' if (appt.get('bonusSpent') or 0) > 0 else ''))


@dp.callback_query(F.data.startswith('ok:'))
async def cb_ok(c: CallbackQuery):
    """Подтверждение визита клиентом из напоминания (без списания бонусов — оно в мини-аппе)."""
    await c.answer()
    await set_status(c, c.data.split(':', 1)[1], 'confirmed', 'подтверждена')


@dp.callback_query(F.data.startswith('no:'))
async def cb_no(c: CallbackQuery):
    await c.answer()
    await set_status(c, c.data.split(':', 1)[1], 'canceled', 'отменена')


@dp.callback_query(F.data.startswith('fb:'))
async def cb_feedback(c: CallbackQuery):
    """Ответ клиента на опрос после визита."""
    await c.answer()
    _, val, aid = c.data.split(':', 2)
    if val not in ('good', 'bad'):
        return
    a = next((x for x in STATE['appointments'] if x.get('id') == aid), None)
    if not a or a.get('feedback') in ('good', 'bad'):
        return
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await fb_apply(a, val)
    msg = FB_THANK_GOOD if val == 'good' else FB_THANK_BAD
    if val == 'good' and FB_GOOD_LINKS:
        msg += '\n\n' + FB_GOOD_LINKS
    await bot.send_message(c.from_user.id, msg)


@dp.callback_query(F.data.startswith('fbr:yes:'))
async def cb_fbr_yes(c: CallbackQuery):
    """Мастер разрешил отправку отзыва после сеанса."""
    await c.answer()
    aid = c.data.split(':', 2)[2]
    a = next((x for x in STATE['appointments'] if x.get('id') == aid), None)
    if not a:
        return
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await fb_review_accept(a, c.from_user.id)


@dp.callback_query(F.data.startswith('fbr:no:'))
async def cb_fbr_no(c: CallbackQuery, state: FSMContext):
    """Мастер решил не отправлять отзыв: статус «посетил», просим причину."""
    await c.answer()
    aid = c.data.split(':', 2)[2]
    a = next((x for x in STATE['appointments'] if x.get('id') == aid), None)
    if not a:
        return
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await state.set_state(Book.fbreason)
    FBREASON[c.from_user.id] = aid
    await fb_review_decline(a, c.from_user.id)


@dp.callback_query(F.data.startswith('pay:m:'))
async def cb_pay_method(c: CallbackQuery):
    """П.14: мастер выбрал способ оплаты (или пропустил) — следующий шаг: сумма."""
    await c.answer()
    parts = c.data.split(':', 3)
    if len(parts) != 4:
        return
    _, _, aid, method = parts
    a = next((x for x in STATE['appointments'] if x.get('id') == aid), None)
    if not a:
        await bot.send_message(c.from_user.id, 'Запись не найдена.')
        return
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if method == 'skip':
        await fb_review_request(a, lead='Оплата не отмечена (можно позже — в панели).\nДопустить клиента до отзыва?')
        return
    cl = find_client(a.get('clientId'))
    svc = find_service(a.get('serviceId'))
    who = '%s, %s — %s, %s' % (he((cl or {}).get('name') or '?'), he((svc or {}).get('name') or '?'),
                               bc.fmt_day(a.get('date') or ''), a.get('start') or '')
    price = max(int(a.get('price') or 0) - int(a.get('bonusSpent') or 0), 0)
    m_txt = PAY_METHODS_TXT.get(method, method)
    if method in ('promo', 'cert'):
        rows = [[InlineKeyboardButton(text='0 ₽ — вся сумма ' + ('промокодом' if method == 'promo' else 'сертификатом'),
                                      callback_data='pay:s:%s:%s:zero' % (aid, method)),
                 InlineKeyboardButton(text='✏️ Часть деньгами', callback_data='pay:s:%s:%s:own' % (aid, method))]]
    elif method == 'mixed':
        rows = [[InlineKeyboardButton(text='✏️ Ввести сумму деньгами', callback_data='pay:s:%s:%s:own' % (aid, method)),
                 InlineKeyboardButton(text='0 ₽ — всё сертификатом/промокодом', callback_data='pay:s:%s:%s:zero' % (aid, method))]]
    else:
        rows = [[InlineKeyboardButton(text='%s — вся сумма' % bc.fmt_money(price), callback_data='pay:s:%s:%s:auto' % (aid, method)),
                 InlineKeyboardButton(text='✏️ Другая сумма (частично)', callback_data='pay:s:%s:%s:own' % (aid, method))]]
    await bot.send_message(c.from_user.id, PAY_SUM_TXT % (who, m_txt), reply_markup=kb(rows))


@dp.callback_query(F.data.startswith('pay:s:'))
async def cb_pay_sum(c: CallbackQuery, state: FSMContext):
    """П.14: вариант суммы: авто (вся сумма), 0 (всё сертификатом/промокодом) или ручной ввод."""
    await c.answer()
    parts = c.data.split(':', 4)
    if len(parts) != 5:
        return
    _, _, aid, method, variant = parts
    if variant not in ('auto', 'zero', 'own'):
        return
    a = next((x for x in STATE['appointments'] if x.get('id') == aid), None)
    if not a:
        await bot.send_message(c.from_user.id, 'Запись не найдена.')
        return
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if variant == 'own':
        await state.set_state(Book.payamount)
        await state.update_data(paid=aid, pmethod=method)
        await bot.send_message(c.from_user.id, PAY_OWN_TXT)
        return
    price = max(int(a.get('price') or 0) - int(a.get('bonusSpent') or 0), 0)
    await pay_save(a, method, price if variant == 'auto' else 0)


@dp.message(Book.fbreason)
async def h_fbreason(m: Message, state: FSMContext):
    if await menu_action(m, state):
        FBREASON.pop(m.chat.id, None)
        return
    aid = FBREASON.pop(m.chat.id, None)
    await state.clear()
    if not aid:
        return
    if aid == 'TEST':
        await m.answer(FB_REASON_OK + '\n(тест завершён — в настоящем сеансе причина сохранится в карточке записи)')
        return
    a = next((x for x in STATE['appointments'] if x.get('id') == aid), None)
    if a and await fb_decline_reason(a, m.text or ''):
        await m.answer(FB_REASON_OK)


@dp.message(Book.payamount)
async def h_payamount(m: Message, state: FSMContext):
    if await menu_action(m, state):
        return
    d = await state.get_data()
    aid, method = d.get('paid'), d.get('pmethod')
    if not aid:
        return
    text = (m.text or '').strip()
    if text.lower() in ('отмена', 'cancel'):
        await state.clear()
        await m.answer(PAY_CANCEL_TXT)
        return
    raw = text.replace(' ', '').replace(',', '.')
    try:
        amount = max(0, int(round(float(raw))))
    except ValueError:
        await m.answer(PAY_BAD_SUM_TXT)
        return
    await state.clear()
    a = next((x for x in STATE['appointments'] if x.get('id') == aid), None)
    if not a:
        await m.answer('Запись не найдена.')
        return
    await pay_save(a, method, amount)


@dp.message(Command('fbtest', ignore_case=True))
async def cmd_fbtest(m: Message):
    """П.3-докрутка: настоящая отправка цепочки отзыва, весь поток — в чат вызвавшего команды.
    Данные тестовые, базу не трогаем; тексты и кнопки — как в настоящей цепочке."""
    if m.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        return
    to = m.chat.id
    txt = ('🧪 Тест цепочки отзыва (данные тестовые):\n\n'
           + FB_Q_TXT % ('Тест-клиент', 'Оформление бровей', bc.now_ds(), '17:00'))
    try:
        await bot.send_message(to, txt,
                               reply_markup=kb([[InlineKeyboardButton(text='📨 Отправить отзыв', callback_data='tbr:yes'),
                                                 InlineKeyboardButton(text='🚫 Не отправлять', callback_data='tbr:no')]]))
        await log_event('bot', 'fbtest', 'запущен тест цепочки отзыва')
    except Exception as e:
        await m.answer('(тест) Не получилось отправить: %s' % e)


@dp.callback_query(F.data == 'tbr:yes')
async def cb_tbr_yes(c: CallbackQuery):
    """Тест: этап 2 — настоящий опрос, в чат вызвавшего."""
    await c.answer()
    to = c.message.chat.id
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    try:
        await bot.send_message(to, FB_MSG_TXT,
                               reply_markup=kb([[InlineKeyboardButton(text='👍 Понравилось', callback_data='tb:good'),
                                                 InlineKeyboardButton(text='👎 Не очень', callback_data='tb:bad')]]))
        await bot.send_message(to, '(тест) В настоящем режиме этот опрос уходит клиенту, ответ сохранится в базе.')
        await log_event('bot', 'fbtest', 'этап 2: опрос доставлен в чат вызвавшего')
    except Exception as e:
        await bot.send_message(to, '(тест) Не получилось: %s' % e)


@dp.callback_query(F.data == 'tbr:no')
async def cb_tbr_no(c: CallbackQuery, state: FSMContext):
    """Тест: этап 2 — настоящий запрос причины, в чат вызвавшего (причина не сохраняется)."""
    await c.answer()
    to = c.message.chat.id
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await state.set_state(Book.fbreason)
    FBREASON[c.from_user.id] = 'TEST'
    try:
        await bot.send_message(to, FB_DECLINE_TXT)
        await log_event('bot', 'fbtest', 'этап 2: запрос причины доставлен в чат вызвавшего')
    except Exception as e:
        await bot.send_message(to, '(тест) Не получилось: %s' % e)


@dp.callback_query(F.data == 'tb:good')
async def cb_tb_good(c: CallbackQuery):
    await _cb_tbr_fb(c, 'good')


@dp.callback_query(F.data == 'tb:bad')
async def cb_tb_bad(c: CallbackQuery):
    await _cb_tbr_fb(c, 'bad')


async def _cb_tbr_fb(c: CallbackQuery, val: str):
    """Тест: настоящий ответ на 👍/👎, в чат вызвавшего."""
    await c.answer()
    to = c.message.chat.id
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await bot.send_message(to, (FB_THANK_GOOD if val == 'good' else FB_THANK_BAD)
                           + '\n(тест завершён — настоящая отправка работает)')


@dp.message(Command('paytest', ignore_case=True))
async def cmd_paytest(m: Message):
    """П.7-докрутка: настоящая отправка уведомления об оплате, весь поток — в чат вызвавшего команды.
    Данные тестовые, базу не трогаем; формат — как в настоящем уведомлении."""
    if m.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        return
    to = m.chat.id
    a = {'id': 'TESTPAY', 'date': bc.now_ds(), 'start': '17:00',
         'payName': 'Тест-клиент', 'payService': 'Оформление бровей'}
    try:
        await payment_announce(a, ('paid', 'cash', 0, ''), ('paid', 'cash', 1000, ''), to)
        await payment_announce(a, ('paid', 'cash', 1000, ''), ('paid', 'cert', 0, 'частично сертификатом'), to)
        await payment_announce(a, ('paid', 'cash', 1000, ''), ('', '', 0, ''), to)
        await bot.send_message(to, '(тест) В настоящем режиме уведомления приходят, когда ты отмечаешь оплату у записи в панели — в течение минуты.')
        await log_event('bot', 'paytest', 'запущен тест цепочки оплаты')
    except Exception as e:
        await m.answer('(тест) Не получилось отправить: %s' % e)


@dp.message(Command('mtest', ignore_case=True))
async def cmd_mtest(m: Message):
    # Живой E2E мини-аппа: RPC создают тестовую запись, проверяют подтверждение,
    # защиту бонусов, отмену и профиль, затем чистят следы.
    if m.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        return
    await m.answer('🧪 Запускаю живой E2E мини-аппа (создаёт и удаляет тестовую запись)...')
    try:
        okc, detail = await _chain_miniapp_real(STATE, {'real_state': STATE})
        await m.answer(('✅ Мини-апп живой E2E:\n%s' if okc else '❌ Мини-апп, есть проблемы:\n%s') % detail)
    except Exception as e:
        await notify_fail('mtest', e, force=True)
        await m.answer('❌ Прогон не прошёл: %s: %s' % (type(e).__name__, e))


# ---------------- напоминания ----------------
def remind24_list(now):
    """Записи, у которых наступило время напоминания РОВНО за 24 часа:
    now >= визит - 24ч, визит ещё не прошёл, напоминание не отправлено."""
    out = []
    for a in STATE['appointments']:
        if a.get('remind1d') or a.get('status') not in ('new', 'confirmed') or not a.get('tg'):
            continue
        try:
            dt = datetime.strptime('%s %s' % (a['date'], a['start']), '%Y-%m-%d %H:%M').replace(tzinfo=bc.MOSCOW)
        except Exception:
            continue
        if dt - timedelta(hours=24) <= now < dt:
            out.append(a)
    return out


def invite_candidates(today_ds=None):
    """Клиенты, которым пора предложить повторную запись:
    прошло inv_days(cat) дней после последнего выполненного визита
    в категории, будущей записи этой категории нет, не ЧС,
    есть Telegram и по этому визиту ещё не приглашали."""
    today = today_ds or bc.now_ds()
    out = []
    for cl in STATE['clients']:
        if not cl.get('tg') or cl.get('bl'):
            continue
        cid = cl.get('id')
        last_by_cat = {}
        for a in STATE['appointments']:
            if a.get('clientId') != cid or a.get('status') != 'done':
                continue
            svc = find_service(a.get('serviceId'))
            cat = (cat_of(svc) if svc else '') or 'other'
            if cat not in last_by_cat or (a.get('date') or '') > last_by_cat[cat]:
                last_by_cat[cat] = a.get('date') or ''
        future_cats = set()
        for a in STATE['appointments']:
            if a.get('clientId') != cid or a.get('status') not in ('new', 'confirmed'):
                continue
            if (a.get('date') or '') >= today:
                svc = find_service(a.get('serviceId'))
                cat = (cat_of(svc) if svc else '') or 'other'
                future_cats.add(cat)
        inv = cl.get('inv') or {}
        for cat, last in sorted(last_by_cat.items()):
            try:
                days = (bc.parse_ds(today) - bc.parse_ds(last)).days
            except (ValueError, TypeError):
                continue
            if days < inv_days(cat) or cat in future_cats:
                continue
            if inv.get(cat) and inv[cat] >= last:
                continue
            out.append((cl, cat, days, last))
    return out


def invite_text(cl, cat, bal):
    txt = inv_text(cat)
    return (txt.replace('{имя}', he(cl.get('name') or 'Здравствуйте'))
               .replace('{услуга}', CAT_INV_TEXT.get(cat, 'услуги'))
               .replace('{бонус}', bc.fmt_money(bal)))


async def send_invite(cl, cat, days):
    st = bc.bonus_state(STATE['appointments'], STATE['settings'], cl)
    try:
        await bot.send_message(cl['tg'], invite_text(cl, cat, st['bal']),
                               reply_markup=miniapp_kb())
    except Exception as e:
        log.warning('приглашение не доставлено: %s', e)
        return False
    inv = cl.get('inv') or {}
    inv[cat] = bc.now_ds()
    cl['inv'] = inv
    await sb_upsert_one('clients', cl)
    return True


async def invites_loop():
    while True:
        try:
            if inv_window_ok():
                await refresh()
                for cl, cat, days, last in invite_candidates():
                    await send_invite(cl, cat, days)
        except Exception as e:
            log.warning('invites: %s', e)
            await notify_fail('invites', e)
        await asyncio.sleep(1800)


# ---------------- бэкапы: /backup + автобэкап на Яндекс Диск (Patch v1.1.8) ----------------

YADISK_TOKEN = (os.environ.get('YADISK_TOKEN') or '').strip()  # OAuth-токен Диска, задаётся в Render
BACKUP_DIR = 'disk:/Культура/бэкапы'  # куда складываем бэкапы на Диске
BACKUP_KEEP = 300       # сколько авто-бэкапов хранить на Диске (старые удаляются; ручные с '-manual' не трогаем)
BACKUP_INTERVAL = 600   # сек: проверка изменений и автобэкап каждые 10 минут
BACKUP_GAP = 600        # сек: автобэкап не чаще раза в 10 минут
BACKUP_EVERY_N = 7     # плюс немедленный автобэкап после каждых N новых записей
BK = {'last': 0.0, 'since': 0, 'hash': None, 'ok': None, 'info': 'бэкапов ещё не было', 'count': 0}
YADISK_API = 'https://cloud-api.yandex.net'


# --- сборка дампа ---
def _tables_snapshot():
    # Данные всех таблиц в устойчивом порядке (для сравнения хэша между проверками)
    return {
        'clients': sorted(STATE.get('clients', []), key=lambda r: str(r.get('id'))),
        'services': sorted(STATE.get('services', []), key=lambda r: str(r.get('id'))),
        'appointments': sorted(STATE.get('appointments', []), key=lambda r: str(r.get('id'))),
        'settings': STATE.get('settings', {}),
    }


def _data_hash():
    return hashlib.sha256(json.dumps(_tables_snapshot(), ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()


async def collect_backup():
    # свежие данные всех таблиц одним JSON. Если сеть дрогнула — бэкапим из памяти, не падаем.
    try:
        await refresh()
    except Exception as e:
        log.warning('бэкап: refresh не удался (%r), сохраняю данные из памяти', e)
    payload = {
        'generated_at': datetime.now(bc.MOSCOW).isoformat(timespec='seconds'),
        'version': 'Patch v1.1.8',
        'tables': _tables_snapshot(),
    }
    return json.dumps(payload, ensure_ascii=False, indent=1).encode('utf-8')


# --- Яндекс Диск: чистый HTTP, без внешних библиотек ---
async def _disk_req(method, verb='GET', params=None, data=None):
    # Запрос к API Диска -> (ok, json, err). 'no_token' — токен не настроен.
    if not YADISK_TOKEN:
        return False, None, 'no_token'
    if HTTP is None:
        return False, None, 'http_not_ready'
    try:
        async with HTTP.request(verb, YADISK_API + method, params=(params or {}),
                                data=data, headers={'Authorization': 'OAuth ' + YADISK_TOKEN}) as r:
            try:
                body = await r.json(content_type=None)
            except Exception:
                body = None
            if r.status < 400:
                return True, body, None
            msg = ((body or {}).get('message') or (body or {}).get('description') or '')
            return False, body, ('HTTP %s: %s' % (r.status, msg)).rstrip(': ')
    except Exception as e:
        return False, None, repr(e)


async def _disk_ensure_folder(path):
    # Проверяет, что папка есть; нет — создаёт по уровням (родитель тоже может отсутствовать)
    parts = [p for p in path.split('/') if p]
    cur = 'disk:/'
    for comp in parts:
        cur = cur.rstrip('/') + '/' + comp
        st, body, err = await _disk_req('/v1/disk/resources', params={'path': cur})
        if st:
            continue
        if '404' in str(err) or 'not found' in str(err).lower():  # папки нет — создаём
            st2, body2, err2 = await _disk_req('/v1/disk/resources', verb='PUT', params={'path': cur})
            if st2:
                continue
            if '409' in str(err2 or '') or 'already exists' in str(err2 or '').lower():
                continue
            return False, err2
        if '409' in str(err) or 'already exists' in str(err).lower():
            continue
        return False, err
    return True, None

async def disk_upload(name, data):
    # Загружает файл в папку бэкапов Диска -> (ok, err)
    ok, err = await _disk_ensure_folder(BACKUP_DIR)
    if not ok:
        return False, err
    st, body, err = await _disk_req('/v1/disk/resources/upload',
                                    params={'path': BACKUP_DIR + '/' + name, 'overwrite': 'false'})
    if not st:
        return False, err
    href = (body or {}).get('href')
    if not href:
        return False, 'нет ссылки загрузки'
    try:
        async with HTTP.request('PUT', href, data=data) as r:
            if r.status < 400:
                return True, None
            return False, 'HTTP %s' % r.status
    except Exception as e:
        return False, repr(e)


async def disk_cleanup(keep=BACKUP_KEEP):
    # Удаляет старые авто-бэкапы, оставляя keep последних; ручные ('-manual') не трогаем.
    st, body, err = await _disk_req('/v1/disk/resources', params={'path': BACKUP_DIR, 'limit': '1000'})
    if not st:
        return
    items = (((body or {}).get('_embedded') or {}).get('items') or [])
    autos = sorted([i for i in items
                    if str(i.get('name', '')).startswith('kultura-backup-')
                    and str(i.get('name', '')).endswith('.json')
                    and 'manual' not in str(i.get('name', ''))],
                   key=lambda i: str(i.get('name', '')))
    for it in (autos[:-keep] if len(autos) > keep else []):
        await _disk_req('/v1/disk/resources', verb='DELETE',
                        params={'path': it.get('path'), 'permanently': 'true'})


# --- сам бэкап: собрать -> загрузить -> почистить старое ---
async def do_backup(manual=False, trigger='manual'):
    # Возвращает (ok, info, size). При отсутствии токена — тихо: 'токен не настроен'.
    ts = time.time()
    if not manual and ts - BK['last'] < BACKUP_GAP:
        return False, 'skip: недавно был бэкап', 0
    try:
        data = await collect_backup()
        stamp = datetime.now(bc.MOSCOW).strftime('%Y-%m-%d-%H%M%S')
        name = 'kultura-backup-%s%s.json' % (stamp, '-manual' if manual else '')
        ok, err = await disk_upload(name, data)
        if ok:
            BK['last'] = ts
            BK['since'] = 0
            BK['ok'] = True
            BK['info'] = '%d байт (%s)' % (len(data), trigger)
            BK['count'] = BK.get('count', 0) + 1
            await disk_cleanup()
            await log_event('bot', 'backup_ok', '%s — %d байт (%s)' % (name, len(data), trigger))
            return True, name, len(data)
        if err == 'no_token':
            BK['ok'] = None
            BK['info'] = 'токен не настроен'
            return False, 'токен не настроен', 0
        BK['ok'] = False
        BK['info'] = 'сбой: %s' % err
        await log_event('bot', 'backup_fail', '%s: %s' % (trigger, err))
        return False, err, 0
    except Exception as e:
        BK['ok'] = False
        BK['info'] = 'сбой: %r' % e
        await log_event('bot', 'backup_fail', '%s: %r' % (trigger, e))
        return False, repr(e), 0


async def backup_loop():
    # Каждые BACKUP_INTERVAL секунд: если база изменилась с последнего бэкапа — новая копия на Диск.
    # Первая проверка после старта делает копию всегда — страховка от «упал до первого бэкапа».
    while True:
        try:
            if YADISK_TOKEN:
                if _data_hash() != BK.get('hash'):
                    BK['hash'] = _data_hash()
                    ok, info, size = await do_backup(manual=False, trigger='auto')
                    if ok:
                        log.info('автобэкап: %s (%s байт)', info, size)
                    else:
                        log.warning('автобэкап: %s', info)
        except Exception as e:
            log.warning('backup_loop: %r', e)
            await notify_fail('backup', e)
        await asyncio.sleep(BACKUP_INTERVAL)


# --- секция бэкапов для /diag ---
async def backup_diag():
    # Возвращает список строк для секции 8️⃣ диагностики.
    if not YADISK_TOKEN:
        return ['Бэкапы: /backup работает (дамп файлом в чат), автобэкап выключен — не задан YADISK_TOKEN в Render']
    lines = ['Бэкапы на Диск: ✅ включён — проверка каждые %d мин (копия создаётся, только если база менялась),'
             ' плюс после каждых %d новых записей; храним %d авто-копий'
             % (BACKUP_INTERVAL // 60, BACKUP_EVERY_N, BACKUP_KEEP)]
    if BK.get('ok') is True:
        ts = datetime.fromtimestamp(BK['last'], bc.MOSCOW).strftime('%d.%m %H:%M')
        lines.append('последний бэкап: %s МСК, %s; всего загружено файлов: %d' % (ts, BK.get('info') or '', BK.get('count', 0)))
    elif BK.get('ok') is False:
        lines.append('последний бэкап: ❌ %s' % (BK.get('info') or 'сбой'))
    else:
        lines.append('последний бэкап: ❔ ещё не было (первый пройдёт в течение %d мин после запуска бота)' % (BACKUP_INTERVAL // 60))
    st, body, err = await _disk_req('/v1/disk/resources', params={'path': BACKUP_DIR, 'limit': '1000'})
    if st:
        items = (((body or {}).get('_embedded') or {}).get('items') or [])
        names = sorted([str(i.get('name', '')) for i in items if str(i.get('name', '')).startswith('kultura-backup-')])
        lines.append('файлов на Диске: %d в папке «Культура/бэкапы»' % len(names))
        if names:
            lines.append('самый свежий: %s' % names[-1])
    else:
        lines.append('папку на Диске проверить не удалось: %s' % err)
    return lines


# --- команда /backup: дамп файлом в чат + копия на Диск ---
@dp.message(Command('backup'))
async def cmd_backup(m: Message):
    if m.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        return
    await m.answer('💾 Собираю бэкап базы...')
    data = await collect_backup()
    stamp = datetime.now(bc.MOSCOW).strftime('%Y-%m-%d-%H%M%S')
    name = 'kultura-backup-%s-manual.json' % stamp
    n_cl = len(STATE.get('clients', []))
    n_sv = len(STATE.get('services', []))
    n_ap = len(STATE.get('appointments', []))
    try:
        await m.answer_document(
            BufferedInputFile(data, name),
            caption=r'💾 Бэкап базы «Культура»' + '\n%d клиентов, %d услуг, %d записей.\nВнутри телефоны клиентов — не публикуй и не пересылай.' % (n_cl, n_sv, n_ap))
    except Exception as e:
        log.warning('файл бэкапа не отправлен в чат: %s', e)
    ok, err = await disk_upload(name, data)
    if not YADISK_TOKEN:
        await m.answer('На Диск не грузил: переменная YADISK_TOKEN не задана в Render — файл остался только здесь.\n'
                       'Добавишь токен — автобэкапы начнут уходить на Диск сами: проверка каждые %d минут (копия — только если база менялась) и после каждых %d новых записей.' % (BACKUP_INTERVAL // 60, BACKUP_EVERY_N))
    elif ok:
        await m.answer('На Диск загружен: %s ✅' % name)
    else:
        await m.answer('На Диск не загрузился: %s' % err)
    await log_event('bot', 'backup_manual', 'ручной бэкап; диск: %s' % ('ok' if ok else str(err)))



# ---------------- самопроверка цепочек (Patch v1.1.8) ----------------

SELFTEST_INTERVAL = 600  # автопрогон каждые 10 минут (просили 5–15, взял середину)
SELFTEST_LAST_TS = 0
SELFTEST_LAST_OK = True
SELFTEST_LAST_REPORT = []  # [(название цепочки, ok, деталь)]

# тестовые chat_id — отличимы от реальных, перехватчик копит только их
ST_CHAT_A = 999001
ST_CHAT_B = 999002
ST_CHAT_C = 999003


class _STChat:
    def __init__(self, chat_id):
        self.id = chat_id


class _STUser:
    def __init__(self, uid, first='Тест', username=None):
        self.id = uid
        self.first_name = first
        self.username = username

    @property
    def full_name(self):
        return self.first_name


class _STMessage:
    """Подстава вместо Message: answer копит текст в журнал, наружу ничего не уходит."""
    def __init__(self, chat_id, text, inbox, from_user=None, contact=None):
        self.chat = _STChat(chat_id)
        self.text = text
        self.contact = contact
        self.from_user = from_user or _STUser(chat_id)
        self._inbox = inbox

    async def answer(self, text=None, **kw):
        self._inbox.append((self.chat.id, text))

    async def edit_reply_markup(self, **kw):
        pass


class _STCallback:
    """Подстава вместо CallbackQuery: answer копится, message.answer копится."""
    def __init__(self, chat_id, data, inbox):
        self.from_user = _STUser(chat_id)
        self.data = data
        self._inbox = inbox
        self.message = _STMessage(chat_id, None, inbox, self.from_user)

    async def answer(self, text=None, show_alert=False):
        if text:
            self._inbox.append((self.from_user.id, '[%s]' % text))


class _STFSM:
    def __init__(self):
        self.state = None
        self._data = {}

    async def set_state(self, st):
        self.state = st

    async def update_data(self, **kw):
        self._data.update(kw)

    async def get_data(self):
        return dict(self._data)

    async def clear(self):
        self.state = None
        self._data.clear()


class _SelfTestBot:
    """Заменяет bot на время прогона: сообщения на тестовые chat_id копятся,
    сообщения на реальные chat_id проходят сквозь — живые клиенты ничего не теряют."""
    def __init__(self, real_bot, inbox):
        self.real = real_bot
        self.inbox = inbox

    async def send_message(self, chat_id, text, **kw):
        if chat_id in (ST_CHAT_A, ST_CHAT_B, ST_CHAT_C):
            self.inbox.append((chat_id, text))
            return True
        if self.real is not None:
            return await self.real.send_message(chat_id, text, **kw)
        return True

    async def send_photo(self, chat_id, photo, **kw):
        if chat_id in (ST_CHAT_A, ST_CHAT_B, ST_CHAT_C):
            self.inbox.append((chat_id, '[фото]'))
            return True
        if self.real is not None:
            return await self.real.send_photo(chat_id, photo, **kw)
        return True

    async def send_animation(self, chat_id, animation, **kw):
        if chat_id in (ST_CHAT_A, ST_CHAT_B, ST_CHAT_C):
            self.inbox.append((chat_id, '[анимация]'))
            return True
        if self.real is not None:
            return await self.real.send_animation(chat_id, animation, **kw)
        return True


@dp.message(Command('selftest'))
async def cmd_selftest(m: Message):
    if m.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        return
    await m.answer('🔬 Запускаю самопроверку всех цепочек — отчёт будет здесь, уведомлений клиентам не будет.')
    try:
        ok_all, rep, secs = await run_selftest()
        lines = ['🔬 Самопроверка цепочек (%.1f с):' % secs]
        for name, okc, detail in rep:
            lines.append('%s %s — %s' % ('✅' if okc else '❌', name, detail))
        lines.append('Все цепочки в порядке. ✨' if ok_all else 'Есть сбои — смотри строки с ❌ выше.')
        await m.answer('\n'.join(lines))
    except Exception as e:
        log.warning('самопроверка не прошла целиком: %r', e)
        await notify_fail('selftest', e)
        await m.answer('❌ Самопроверка упала целиком: %s: %s' % (type(e).__name__, str(e)[:160]))


def _st_static_handlers():
    """Статическая проверка: все декораторы над async def; каждая кнопка имеет обработчик;
    у каждого FSM-состояния есть обработчик. Читает собственный исходник bot.py."""
    try:
        src = open(os.path.abspath(__file__), encoding='utf-8').read()
    except OSError as e:
        return ['исходник bot.py не читается: %r' % e]
    lines = src.split('\n')
    problems = []
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith('@dp.'):
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j >= len(lines) or not lines[j].strip().startswith('async def'):
                problems.append('декоратор %s не над async def (строка %d)' % (s[:40], i + 1))
    cbs = set()
    for line in lines:
        for mt in re.finditer(r"callback_data='([^']*)'", line):
            val = mt.group(1)
            if re.fullmatch(r'[a-z0-9_:%.\-]+', val):
                cbs.add(val)
    handlers = set()
    for line in lines:
        mt = re.search(r"F\.data == '([^']+)'", line)
        if mt:
            handlers.add(mt.group(1))
        mt = re.search(r"F\.data\.startswith\('([^']+)'\)", line)
        if mt:
            handlers.add(mt.group(1))
    for cb in cbs:
        covered = cb in handlers or any(cb.startswith(h) for h in handlers)
        if not covered:
            problems.append('callback «%s» без обработчика' % cb)
    for state_name in ('tech', 'fbreason', 'payamount'):
        if '@dp.message(Book.%s)' % state_name not in src:
            problems.append('состояние Book.%s без обработчика' % state_name)
    return problems


def _st_first_service(st):
    """Первая доступная услуга и её категория — так самотест ходит только по реальным данным."""
    for cat in cats_present():
        main, subs = group_services(cat)
        if main:
            return cat, main[0]
        for sub, items in subs.items():
            if items:
                return cat, items[0]
    return None, None


def _st_client(st, chat_id, name):
    cl = next((c for c in st['clients'] if c.get('tg') == chat_id), None)
    if cl is None:
        cl = {'id': 'st-cl-%s' % chat_id, 'name': name, 'phone': '8985011%04d' % (chat_id % 10000),
              'note': '', 'tg': chat_id, 'inv': {}}
        st['clients'].append(cl)
    return cl


async def _chain_registry(st, ctx):
    """Реестр: все кнопки покрыты обработчиками, FSM-состояния описаны, декораторы на месте."""
    problems = _st_static_handlers()
    if problems:
        return False, '; '.join(problems[:3])
    return True, 'кнопки, состояния и обработчики согласованы'


async def _chain_client_app(st, ctx):
    """Запись ушла в мини-апп: у бота не осталось клиентских кнопок записи,
    а приглашения и меню ведут в мини-приложение. Статическая проверка исходника."""
    try:
        src = open(os.path.abspath(__file__), encoding='utf-8').read()
    except OSError as e:
        return False, 'исходник bot.py не читается: %r' % e
    names = ('book', 'go', 'mine', 'promo', 'svc:', 'day:', 'time:', 'rc:',
             'uph', 'bday', 'me', 'sp:', 'spq:', 'spn:')
    for nm in names:
        if ("callback_" + "data='%s'" % nm) in src:
            return False, 'в боте осталась клиентская кнопка %s' % nm
    n = src.count('web_app=WebAppInfo(url=MINIAPP_URL)')
    if n < 3:
        return False, 'мини-апп должен быть в меню, подсказке /start и приглашениях (найдено %d)' % n
    if '✨ Запись переехала в мини-приложение' not in src:
        return False, 'старые кнопки меню не отвечают подсказкой про мини-апп'
    return True, 'клиентские кнопки записи убраны; мини-апп в меню, /start и приглашениях'


async def _chain_confirm(st, ctx):
    """Подтверждение записи: статус confirmed, клиенту сообщение, кнопки исчезают."""
    cl = _st_client(st, ST_CHAT_B, 'Пётр Тестовый')
    _, svc = _st_first_service(st)
    inbox = ctx['inbox']
    a = {'id': 'st-c1', 'date': bc.shift_ds(bc.now_ds(), 2), 'start': '11:00', 'dur': 30,
         'serviceId': svc['id'] if svc else 'x', 'price': 1000, 'status': 'new', 'note': '',
         'clientId': cl['id'], 'bonusEarned': 0, 'bonusSpent': 0, 'source': 'bot',
         'tg': ST_CHAT_B, 'remind2h': False, 'notified': True}
    st['appointments'].append(a)
    await cb_ok(_STCallback(ST_CHAT_B, 'ok:' + a['id'], inbox))
    if a['status'] != 'confirmed':
        return False, 'статус не перешёл в «confirmed»'
    texts = [x for _, x in inbox]
    if not any('Запись подтверждена' in x for x in texts):
        return False, 'клиенту не отправлено подтверждение'
    return True, 'запись подтверждена, клиент уведомлён'


async def _chain_cancel(st, ctx):
    """Отмена записи: статус canceled, клиенту сообщение, админу уведомление."""
    cl = _st_client(st, ST_CHAT_B, 'Пётр Тестовый')
    _, svc = _st_first_service(st)
    inbox = ctx['inbox']
    a = {'id': 'st-c2', 'date': bc.shift_ds(bc.now_ds(), 3), 'start': '12:00', 'dur': 30,
         'serviceId': svc['id'] if svc else 'x', 'price': 1000, 'status': 'confirmed', 'note': '',
         'clientId': cl['id'], 'bonusEarned': 0, 'bonusSpent': 0, 'source': 'bot',
         'tg': ST_CHAT_B, 'remind2h': False, 'notified': True}
    st['appointments'].append(a)
    await cb_no(_STCallback(ST_CHAT_B, 'no:' + a['id'], inbox))
    if a['status'] != 'canceled':
        return False, 'статус не перешёл в «canceled»'
    texts = [x for _, x in inbox]
    if not any('Запись отменена' in x for x in texts):
        return False, 'клиенту не отправлено сообщение об отмене'
    if not any('отменил запись' in x for x in ctx['admins']):
        return False, 'админ не получил уведомление об отмене'
    return True, 'отмена работает, уведомления доставлены'


async def _chain_bonus_spend(st, ctx):
    """Бонусы: начисление по ставкам видно в балансе; правила /bonus с балансом.
    Списание бонусов теперь только при записи в мини-аппе."""
    cl = _st_client(st, ST_CHAT_B, 'Пётр Тестовый')
    _, svc = _st_first_service(st)
    a = {'id': 'st-b1', 'date': bc.shift_ds(bc.now_ds(), -40), 'start': '14:00', 'dur': 30,
         'serviceId': svc['id'] if svc else 'x', 'price': 1000, 'status': 'done', 'note': '',
         'clientId': cl['id'], 'bonusEarned': 1000, 'bonusSpent': 0, 'source': 'bot',
         'tg': ST_CHAT_B, 'remind2h': False, 'notified': True}
    st['appointments'].append(a)
    bal = bc.bonus_state(st['appointments'], st['settings'], cl)['bal']
    if bal <= 0:
        return False, 'начисление бонусов не видно (баланс %s)' % bc.fmt_money(bal)
    await cmd_bonus(_STMessage(ST_CHAT_B, '/bonus', ctx['inbox']))
    br = [x for _, x in ctx['inbox'] if 'Бонусная программа' in x]
    if not br:
        return False, 'правила бонусной программы не показываются по /bonus'
    if 'баланс' not in br[0].lower():
        return False, 'в /bonus не показан баланс клиента'
    return True, 'баланс %s; правила /bonus с балансом; списание бонусов — при записи в мини-аппе' % bc.fmt_money(bal)


async def _chain_reminders(st, ctx):
    """Напоминание ровно за 24 часа: наступило время — запись в списке; раньше/после — нет."""
    cl = _st_client(st, ST_CHAT_B, 'Пётр Тестовый')
    _, svc = _st_first_service(st)
    a = {'id': 'st-r1', 'date': bc.shift_ds(bc.now_ds(), 1), 'start': '17:00', 'dur': 30,
         'serviceId': svc['id'] if svc else 'x', 'price': 1000, 'status': 'new', 'note': '',
         'clientId': cl['id'], 'bonusEarned': 0, 'bonusSpent': 0, 'source': 'bot',
         'tg': ST_CHAT_B, 'remind2h': False, 'notified': True}
    st['appointments'].append(a)
    at = datetime.strptime('%s 17:00' % a['date'], '%Y-%m-%d %H:%M').replace(tzinfo=bc.MOSCOW)
    if a not in remind24_list(at - timedelta(hours=23)):
        return False, 'запись не попала в напоминание за 24ч (время наступило)'
    if a in remind24_list(at - timedelta(hours=26)):
        return False, 'напоминание ушло раньше, чем за 24ч'
    if a in remind24_list(at + timedelta(hours=1)):
        return False, 'напоминание ушло после визита'
    return True, 'напоминание за 24ч срабатывает точно (17:00 накануне для визита 17:00)'


async def _chain_feedback(st, ctx):
    """Отзыв после сеанса: конец сеанса — вопрос мастеру; отказ — «посетил»+пометка,
    отправка — опрос на «Вы», ответ сохраняется."""
    cl = _st_client(st, ST_CHAT_B, 'Пётр Тестовый')
    _, svc = _st_first_service(st)
    def _a(idn, status):
        return {'id': idn, 'date': bc.now_ds(), 'start': '00:00', 'dur': 30,
                'serviceId': svc['id'] if svc else 'x', 'price': 1000, 'status': status, 'note': '',
                'clientId': cl['id'], 'bonusEarned': 0, 'bonusSpent': 0, 'source': 'bot',
                'tg': ST_CHAT_B, 'remind2h': False, 'remind1d': True, 'notified': True, 'feedback': ''}
    a1 = _a('st-fb1', 'confirmed')
    st['appointments'].append(a1)
    before = len(ctx['admins'])
    await fb_review_request(a1)
    if a1.get('feedback') != 'admin_pending':
        return False, 'конец сеанса не зафиксирован (admin_pending)'
    if len(ctx['admins']) <= before:
        return False, 'вопрос мастеру не отправлен'
    before = len(ctx['admins'])
    await fb_review_request(a1)
    if len(ctx['admins']) > before:
        return False, 'вопрос мастеру отправлен повторно (дубль)'
    await fb_review_decline(a1, ST_CHAT_B)
    if a1.get('status') != 'done':
        return False, 'при отказе статус не стал «посетил»'
    if a1.get('feedback') != 'skipped':
        return False, 'при отказе нет пометки skipped'
    if '🚫 отзыв' not in (a1.get('note') or ''):
        return False, 'пометка об отказе не записана в примечание'
    if not await fb_decline_reason(a1, 'клиент не пришёл'):
        return False, 'причина отказа не сохранилась'
    if 'клиент не пришёл' not in (a1.get('note') or ''):
        return False, 'причина не записана в примечание'
    if 'отзыв не отправлен: клиент не пришёл' not in (cl.get('note') or ''):
        return False, 'комментарий не появился в карточке клиента (п.13)'
    a2 = _a('st-fb2', 'new')
    st['appointments'].append(a2)
    await fb_review_request(a2)
    if a2.get('feedback') != 'admin_pending':
        return False, 'вопрос по второй записи не зафиксирован'
    before = len(ctx['inbox'])
    await fb_review_accept(a2, ST_CHAT_B)
    if a2.get('status') != 'done':
        return False, 'при отправке статус не стал «посетил»'
    if a2.get('feedback') != 'asked':
        return False, 'опрос не помечен asked'
    if not any('Благодарим за визит' in (t or '') for _, t in ctx['inbox'][before:]):
        return False, 'текст опроса не на «Вы»'
    await fb_apply(a2, 'good')
    if a2.get('feedback') != 'good':
        return False, 'ответ клиента не сохранился'
    if not any('Отзыв' in x for x in ctx['admins']):
        return False, 'админ не получил отзыв'
    return True, 'конец сеанса → вопрос мастеру; отказ — «посетил»+пометка, причина и в карточке клиента; отправка — опрос на «Вы»'


async def _chain_payment(st, ctx):
    """П.7: оплата, отмеченная в панели, доходит до админа (способ + сумма)."""
    cl = _st_client(st, ST_CHAT_B, 'Ольга Тестовая')
    _, svc = _st_first_service(st)
    a = {'id': 'st-pay1', 'date': bc.now_ds(), 'start': '17:00', 'dur': 30,
         'serviceId': svc['id'] if svc else 'x', 'price': 1000, 'status': 'done', 'note': '',
         'clientId': cl['id'], 'bonusEarned': 0, 'bonusSpent': 0, 'source': 'panel',
         'tg': ST_CHAT_B, 'remind2h': False, 'notified': True, 'feedback': ''}
    st['appointments'].append(a)
    await payment_announce(a, ('paid', 'cash', 0, ''), ('paid', 'cash', 1000, ''))
    if not any('Оплата' in x for x in ctx['admins']):
        return False, 'уведомление об оплате не дошло админу'
    await payment_announce(a, ('paid', 'cash', 1000, ''), ('paid', 'cert', 0, 'частично сертификатом'))
    if not any('сертификат' in x for x in ctx['admins']):
        return False, 'уведомление о сертификате не дошло'
    await cmd_paytest(_STMessage(SUPPORT_CHAT_ID, '/paytest', ctx['inbox']))
    hit3 = [x for _, x in ctx['inbox'] if '💰 Оплата' in x]
    if len(hit3) < 3:
        return False, 'команда /paytest не показала полный поток (показано: %d)' % len(hit3)
    # П.14: оплата из бота в один заход: конец сеанса → способ (кнопка) → сумма → база → вопрос об отзыве
    a14 = dict(a, id='st-pay2', payment_status='', payment_method='', payment_amount=0, payment_note='')
    st['appointments'].append(a14)
    await pay_review_request(a14)
    if not any('Как оплатили' in x for x in ctx['admins']):
        return False, 'вопрос об оплате не отправлен'
    await cb_pay_method(_STCallback(ST_CHAT_B, 'pay:m:st-pay2:cash', ctx['inbox']))
    if not any('Сколько деньгами' in x for _, x in ctx['inbox']):
        return False, 'вопрос о сумме не отправлен'
    await cb_pay_sum(_STCallback(ST_CHAT_B, 'pay:s:st-pay2:cash:auto', ctx['inbox']), _STFSM())
    if a14.get('payment_status') != 'paid' or a14.get('payment_method') != 'cash' or int(a14.get('payment_amount') or 0) != 1000:
        return False, 'оплата из бота не сохранилась (статус/способ/сумма)'
    if a14.get('feedback') != 'admin_pending':
        return False, 'после оплаты не задан вопрос об отзыве'
    if KNOWN_PAY.get('st-pay2') != ('paid', 'cash', 1000, ''):
        return False, 'KNOWN_PAY не обновлён — дозор пошлёт повторное уведомление'
    # ручной ввод суммы (совмещённый)
    a15 = dict(a, id='st-pay3', payment_status='', payment_method='', payment_amount=0)
    st['appointments'].append(a15)
    await cb_pay_method(_STCallback(ST_CHAT_B, 'pay:m:st-pay3:mixed', ctx['inbox']))
    fsm14 = _STFSM()
    await cb_pay_sum(_STCallback(ST_CHAT_B, 'pay:s:st-pay3:mixed:own', ctx['inbox']), fsm14)
    if fsm14.state is not Book.payamount:
        return False, 'ручной ввод суммы не открыл FSM'
    await h_payamount(_STMessage(ST_CHAT_B, '400', ctx['inbox']), fsm14)
    if a15.get('payment_status') != 'paid' or a15.get('payment_method') != 'mixed' or int(a15.get('payment_amount') or 0) != 400:
        return False, 'ручная сумма не сохранилась'
    return True, 'админ получил: «наличные, 1 000 ₽», «сертификат + примечание» и «оплату убрали»; /paytest показывает весь поток; оплата из бота: способ + сумма → база и сразу вопрос об отзыве'


async def _chain_invite(st, ctx):
    """Возвращение клиентов: давний визит попадает в кандидатов на приглашение.
    Категория и дата визита берутся так же, как их считает invite_candidates:
    тогда цепочка работает при любых услугах и любых настроенных нормах."""
    cl = _st_client(st, ST_CHAT_C, 'Анна Тестовая')
    _, svc = _st_first_service(st)
    cat = (cat_of(svc) if svc else '') or 'other'
    a = {'id': 'st-i1', 'date': bc.shift_ds(bc.now_ds(), -(inv_days(cat) + 5)), 'start': '10:00', 'dur': 30,
         'serviceId': svc['id'] if svc else 'x', 'price': 1000, 'status': 'done', 'note': '',
         'clientId': cl['id'], 'bonusEarned': 0, 'bonusSpent': 0, 'source': 'bot',
         'tg': ST_CHAT_B, 'remind2h': False, 'notified': True}
    st['appointments'].append(a)
    found = [x for x in invite_candidates() if x[0].get('id') == cl['id'] and x[1] == cat]
    if not found:
        return False, 'давний клиент не попадает в кандидатов на приглашение'
    return True, 'кандидат найден: %s, прошло %d дн. (норма %d)' % (CAT_INV_TEXT.get(cat, cat), found[0][2], inv_days(cat))


async def _chain_support(st, ctx):
    """Техподдержка: вопрос клиента уходит в чат поддержки (в журнал), клиенту — ответ."""
    _st_client(st, ST_CHAT_B, 'Пётр Тестовый')
    inbox = ctx['inbox']
    m = _STMessage(ST_CHAT_B, 'Тестовое сообщение в поддержку', inbox, _STUser(ST_CHAT_B, 'Пётр', 'tester'))
    fsm = _STFSM()
    await h_tech(m, fsm)
    sent_to_support = any(x and ('запрос от клиента' in x or 'Вопрос от клиента' in x)
                          for _, x in inbox if x)
    replied = any('Чат' in (x or '') or 'отправлен' in (x or '') for _, x in inbox)
    if not sent_to_support:
        return False, 'запрос поддержки не дошёл до чата поддержки'
    if not replied:
        return False, 'клиент не получил ответ о доставке запроса'
    return True, 'запрос ушёл в поддержку (в журнал), клиенту дан ответ'


async def _chain_bad_input(st, ctx):
    """Защита от поломок: мусорный ввод и старые кнопки меню не роняют бот."""
    inbox = ctx['inbox']
    before = len(inbox)
    m = _STMessage(ST_CHAT_B, '', inbox)
    m.contact = _STUser(ST_CHAT_B, 'Пётр')
    m.contact.phone_number = '123'
    await h_any_contact(m, _STFSM())
    await h_tech(_STMessage(ST_CHAT_B, '   ', inbox), _STFSM())
    await menu_action(_STMessage(ST_CHAT_B, '✨ Записаться', inbox), _STFSM())
    alerts = [x for _, x in inbox[before:] if x and ('Не похоже на телефон' in x
                                                    or 'текстом одним сообщением' in x
                                                    or 'мини-приложение' in x)]
    if len(alerts) < 3:
        return False, 'нет понятных ответов на мусорный ввод (ответов: %d)' % len(alerts)
    return True, 'неверный ввод и старые кнопки меню обрабатываются без падений'


async def _chain_live_data(st, ctx):
    """Живая база: услуги и настройки загружены, дни для записи вычисляются."""
    real_state = ctx.get('real_state') or STATE
    if not (real_state.get('services') or []):
        return False, 'в живой базе нет услуг'
    if real_state.get('settings') in (None, {}, []) and not real_state.get('settings'):
        return False, 'настройки живой базы пусты'
    if not bc.working_days(real_state.get('settings') or {}, 14):
        return False, 'рабочие дни не вычисляются из настроек'
    return True, 'услуг: %d, настройки на месте, дни вычисляются' % len(real_state['services'])


async def _chain_manual(st, ctx):
    """П.11/12: ручные команды — справочник, предпросмотр напоминаний, живой тест сбоя."""
    old_admin = ADMIN_CHAT_ID
    globals()['ADMIN_CHAT_ID'] = ST_CHAT_B
    try:
        cl = _st_client(st, ST_CHAT_B, 'Пётр Тестовый')
        _, svc = _st_first_service(st)
        await cmd_manual(_STMessage(ST_CHAT_B, '/manual', ctx['inbox']))
        if not any((t or '').startswith('🧪 Ручные проверки') for _, t in ctx['inbox']):
            return False, 'справочник /manual не отправлен'
        now = datetime.now(bc.MOSCOW)
        h = now + timedelta(minutes=30)
        start = '%02d:%02d' % (h.hour, h.minute)
        before = len(ctx['inbox'])
        st.setdefault('appointments', []).append({
            'id': 'st-rm1', 'date': bc.now_ds(), 'start': start, 'dur': 30,
            'serviceId': svc['id'] if svc else 'x', 'price': 1000, 'status': 'new', 'note': '',
            'clientId': cl['id'], 'bonusEarned': 0, 'bonusSpent': 0, 'source': 'bot',
            'tg': ST_CHAT_B, 'remind2h': False, 'remind1d': False, 'notified': False, 'feedback': ''})
        await cmd_remindnow(_STMessage(ST_CHAT_B, '/remindnow', ctx['inbox']))
        if not any(start in (t or '') for _, t in ctx['inbox'][before:]):
            return False, 'предпросмотр напоминаний не показал запись'
        before_f = len(ctx['fails'])
        await cmd_testfail(_STMessage(ST_CHAT_B, '/testfail', ctx['inbox']))
        # один проход дозора: контрольная часть ловит ошибку как настоящую
        try:
            await watch_pass()
        except Exception as e:
            await notify_fail('watch', e)
        if not any(k == 'watch' and isinstance(e, RuntimeError) for k, e in ctx['fails'][before_f:]):
            return False, 'контроль не поймал тестовый сбой'
        return True, 'справочник, напоминания и тест сбоя работают вручную'
    finally:
        globals()['ADMIN_CHAT_ID'] = old_admin

async def _chain_mini_diag(st, ctx):
    """Мини-апп: диагностика входа (mini_diag_auth + токен) — чтобы auth-сбои было видно
    в самопроверке, а не только на экране клиента. Проверяет: RPC живёт, матрица вариантов
    подписи ловит валидную и не ловит плохую; токен в mini_secrets — тот же, что в env, и живой (getMe)."""
    if not KULTURA_KEY:
        return True, 'пропущено — живая RPC (нужен KULTURA_KEY)'
    # токен базы: тот же, что env, и Telegram его признаёт (getMe)
    try:
        rows = await sb_get_where('mini_secrets', 'id=eq.1&select=bot_token')
        db_token = ((rows or [{}])[0] or {}).get('bot_token') or ''
    except Exception as e:
        return False, 'mini_secrets недоступна: %s: %s' % (type(e).__name__, str(e)[:90])
    if not db_token:
        return False, 'токен в mini_secrets пуст — Telegram подпись никогда не совпадёт'
    if db_token != BOT_TOKEN:
        return False, 'токен mini_secrets != env BOT_TOKEN — синхронизируй (Telegram подписывает env-токеном)'
    try:
        async with HTTP.get('https://api.telegram.org/bot%s/getMe' % db_token) as r:
            tok_ok = r.status == 200
            if not tok_ok:
                return False, 'getMe -> %s: токен в mini_secrets инвалид (перевыпущен?) — обнови mini_secrets' % r.status
    except Exception as e:
        return False, 'getMe недоступен: %s: %s' % (type(e).__name__, str(e)[:90])
    try:
        r1 = await sb_rpc('mini_diag_auth', {'p_init': mini_sign_init(MINI_TEST_TG)})
    except Exception as e:
        return False, 'mini_diag_auth недоступна: %s: %s' % (type(e).__name__, str(e)[:90])
    if not isinstance(r1, dict) or not r1.get('ok'):
        return False, 'mini_diag_auth не вернула ok: %s' % str(r1)[:120]
    if r1.get('user_id') != MINI_TEST_TG:
        return False, 'user_id не совпал: %r' % r1.get('user_id')
    if not r1.get('sig_ok'):
        return False, 'валидная подпись помечена как плохая — проверь mini_check_init/токен'
    if not (r1.get('matches') or []):
        return False, 'матрица не нашла совпадение для валидной подписи'
    try:
        r2 = await sb_rpc('mini_diag_auth', {'p_init': mini_sign_init(MINI_TEST_TG, bad=True)})
    except Exception:
        r2 = None
    if not isinstance(r2, dict) or not r2.get('ok') or r2.get('sig_ok') is not False:
        return False, 'плохая подпись не детектируется (sig_ok должен быть false)'
    if r2.get('matches'):
        return False, 'матрица нашла совпадение для ПЛОХОЙ подписи — утечка?'
    return True, 'диагностика входа: RPC жив, токен ок (getMe), валидная подпись ✓, плохая ловится'


async def _chain_miniapp_real(st, ctx):
    # Мини-апп: живой E2E по RPC — максимальный набор проверок:
    # вход по подписи initData (+ подделка и пустая строка), каталог и настройки,
    # отказы (прошлое, нерабочий день, мусорное время, вне часов, чужая услуга),
    # создание записи со сверкой цены с расчётом бота, двойная запись, подтверждение
    # (в т.ч. повторное), защита лимита бонусов, отмена (в т.ч. повторная),
    # сохранение профиля со сверкой в базе, доступность страницы на Pages.
    # Единственная цепочка с реальной записью в базу: следы (клиент tg=900000001 и его
    # запись) чистятся и в начале, и в конце прогона.
    global MINI_TEST_LAST_TS, MINI_TEST_LAST_OK, MINI_TEST_LAST_DETAIL
    t0 = time.time()
    ok_all = True
    steps = []

    def step(name, okc, d=''):
        nonlocal ok_all
        ok_all = ok_all and bool(okc)
        steps.append('%s %s%s' % ('✅' if okc else '❌', name, (' — ' + str(d)[:140]) if d else ''))

    def skip(name, why=''):
        steps.append('⏭️ %s%s' % (name, (' — ' + why) if why else ''))

    rs = ctx.get('real_state') or STATE
    rs_st = rs.get('settings') or {}

    async def bail():
        MINI_TEST_LAST_TS, MINI_TEST_LAST_OK, MINI_TEST_LAST_DETAIL = time.time(), False, ' · '.join(steps)
        return False, ' · '.join(steps)

    try:
        await mini_test_cleanup()
        step('чистка следов прошлого прогона', True)
    except Exception as e:
        step('чистка следов прошлого прогона', False, '%s: %s' % (type(e).__name__, e))
        return await bail()

    init = mini_sign_init(MINI_TEST_TG)
    bad = mini_sign_init(MINI_TEST_TG, bad=True)
    book_args = lambda svc, d, t, promo: {'p_init': init, 'p_name': MINI_TEST_NAME,
                                          'p_phone': MINI_TEST_PHONE, 'p_service': svc,
                                          'p_date': d, 'p_time': t, 'p_promo': promo,
                                          'p_bday': '', 'p_silent': True}

    try:
        got = await sb_rpc('mini_check_init', {'p_init': init})
        step('вход по подписи initData', got == MINI_TEST_TG, 'mini_check_init вернул %r' % (got,))
        fake = await sb_rpc('mini_check_init', {'p_init': bad})
        step('защита от подделки (битый hash)', fake is None, 'вернул %r' % (fake,))
        empty = await sb_rpc('mini_check_init', {'p_init': ''})
        step('пустая initData отклоняется', empty is None, 'вернул %r' % (empty,))
    except Exception as e:
        step('связь с RPC мини-аппа', False, '%s: %s' % (type(e).__name__, e))
        return await bail()

    try:
        b_bad = await sb_rpc('mini_bootstrap', {'p_init': bad})
        step('bootstrap не пускает с битой подписью', b_bad.get('ok') is False and str(b_bad.get('error', '')) == 'auth',
             'ответ: %r' % (b_bad,))
        b = await sb_rpc('mini_bootstrap', {'p_init': init})
        step('каталог и настройки (mini_bootstrap)', b.get('ok') is True, str(b.get('error', ''))[:120])
    except Exception as e:
        step('связь с RPC мини-аппа', False, '%s: %s' % (type(e).__name__, e))
        return await bail()
    svcs = b.get('services') or []
    stt = b.get('settings') or {}
    step('услуги в каталоге', len(svcs) > 0, 'услуг: %d' % len(svcs))
    step('настройки содержат рабочие дни', bool(stt.get('days')), 'нет поля days')
    c_tt = b.get('client') or None
    step('клиент по тестовому tg не закреплён', c_tt is None,
         'в каталоге закреплён клиент: %r' % (c_tt,) if c_tt else '')
    if not (b.get('ok') and svcs):
        return await bail()

    svc = svcs[0]
    sd = svc.get('data') or {}
    dur = max(10, int(sd.get('dur') or 30))

    # --- негативные проверки (записи не создают) ---
    try:
        r1 = await sb_rpc('mini_book', book_args(svc['id'], '2020-01-01', '12:00', ''))
        step('запись в прошлое отклоняется',
             r1.get('ok') is False and 'прошла' in str(r1.get('error', '')), 'ответ: %r' % (r1,))
        r2 = await sb_rpc('mini_book', book_args('selftest-nope', bc.shift_ds(bc.now_ds(), 2), '12:00', ''))
        step('несуществующая услуга отклоняется',
             r2.get('ok') is False and 'Услуга не найдена' in str(r2.get('error', '')), 'ответ: %r' % (r2,))
        r3 = await sb_rpc('mini_book', book_args(svc['id'], bc.shift_ds(bc.now_ds(), 2), '99:99', ''))
        step('мусорное время отклоняется («Некорректное время» — маркер нового SQL)',
             r3.get('ok') is False and 'Некорректное время' in str(r3.get('error', '')), 'ответ: %r' % (r3,))
    except Exception as e:
        step('негативные проверки mini_book', False, '%s: %s' % (type(e).__name__, e))

    # нерабочий день: ближайший из 20 дней не из рабочих
    wd = set(bc.working_days(rs_st, 21))
    off = None
    for k in range(1, 21):
        ds_ = bc.shift_ds(bc.now_ds(), k)
        if ds_ not in wd:
            off = ds_
            break
    if off:
        try:
            r4 = await sb_rpc('mini_book', book_args(svc['id'], off, '12:00', ''))
            step('нерабочий день отклоняется',
                 r4.get('ok') is False and 'не ведётся' in str(r4.get('error', '')), 'ответ: %r' % (r4,))
        except Exception as e:
            step('нерабочий день отклоняется', False, '%s: %s' % (type(e).__name__, e))
    else:
        skip('нерабочий день отклоняется', 'все 20 дней рабочие')

    # время вне рабочих часов: до открытия или после закрытия
    day0 = next((d for d in bc.working_days(rs_st, 14) if d > bc.now_ds()), None)
    hh0 = bc.day_hours(rs_st, day0) if day0 else None
    bad_time = None
    if hh0:
        if hh0[0] >= 30:
            bad_time = bc.to_hhmm(hh0[0] - 30)
        elif hh0[1] + 10 <= 1435:
            bad_time = bc.to_hhmm(hh0[1] + 10)
    if day0 and bad_time:
        try:
            r5 = await sb_rpc('mini_book', book_args(svc['id'], day0, bad_time, ''))
            step('время вне рабочих часов отклоняется',
                 r5.get('ok') is False and 'Время вне рабочих часов' in str(r5.get('error', '')),
                 'ответ: %r' % (r5,))
        except Exception as e:
            step('время вне рабочих часов отклоняется', False, '%s: %s' % (type(e).__name__, e))
    else:
        skip('время вне рабочих часов отклоняется', 'не нашлось время до открытия/после закрытия')

    # --- позитивный прогон: одна запись на всё ---
    slot = None
    day = None
    for ds_ in bc.working_days(rs_st, 14):
        if ds_ <= bc.now_ds():
            continue
        cand = bc.slots_for_day(rs_st, ds_, rs.get('appointments') or [], dur, 15)
        if cand:
            day, slot = ds_, cand[0][0]
            break
    step('свободный слот для тестовой записи', bool(slot), 'рабочих дней: %d' % len(bc.working_days(rs_st, 14)))

    aid = None
    if slot:
        try:
            book = await sb_rpc('mini_book', book_args(svc['id'], day, slot, 'SELFTEST-FAKE'))
            step('создание записи (mini_book)', book.get('ok') is True, str(book.get('error', ''))[:120])
            aid = book.get('id')
        except Exception as e:
            step('создание записи (mini_book)', False,
                 '%s: %s — возможно, не выполнен новый SQL (p_silent)' % (type(e).__name__, e))
        if aid:
            try:
                KNOWN_APPTS.add(aid)
                KNOWN_STATUS[aid] = 'new'
            except Exception:
                pass
            try:
                # сверка цены: RPC должен совпасть с расчётом бота (база → тихие часы, промо фейк)
                t_min = bc.to_min(slot)
                pct = bc.quiet_pct(rs_st, t_min)
                expect = bc.price_with_quiet(int(sd.get('price') or 0), pct)
                step('цена совпадает с расчётом бота (база → тихие часы)',
                     int(book.get('price') or -1) == expect,
                     'RPC %s, ожидалось %s' % (book.get('price'), expect))
                step('несуществующий промокод не даёт скидки', int(book.get('promo_pct') or 0) == 0,
                     'promo_pct=%r' % (book.get('promo_pct'),))
                rows = await sb_get_where('appointments', 'id=eq.%s' % aid)
                a0 = (rows[0] or {}).get('data') if rows else None
                step('запись в базе: статус «new», источник «апп», время HH:MM',
                     bool(a0) and a0.get('status') == 'new' and a0.get('source') == 'miniapp'
                     and re.match(r'^\d{1,2}:\d{2}$', str(a0.get('start') or '')) is not None,
                     'status=%r start=%r' % ((a0 or {}).get('status'), (a0 or {}).get('start')))
            except Exception as e:
                step('сверка записи и цены', False, '%s: %s' % (type(e).__name__, e))
            # двойная запись на тот же слот
            try:
                r_dup = await sb_rpc('mini_book', book_args(svc['id'], day, slot, ''))
                step('двойная запись на тот же слот отклоняется',
                     r_dup.get('ok') is False and 'занято' in str(r_dup.get('error', '')), 'ответ: %r' % (r_dup,))
            except Exception as e:
                step('двойная запись на тот же слот отклоняется', False, '%s: %s' % (type(e).__name__, e))
            try:
                conf = await sb_rpc('mini_confirm', {'p_init': init, 'p_id': aid})
                step('подтверждение (mini_confirm)', conf.get('ok') is True, str(conf.get('error', ''))[:120])
                rows = await sb_get_where('appointments', 'id=eq.%s' % aid)
                step('статус «подтверждена» в базе', bool(rows) and (rows[0].get('data') or {}).get('status') == 'confirmed')
                conf2 = await sb_rpc('mini_confirm', {'p_init': init, 'p_id': aid})
                step('повторное подтверждение не ломает запись', conf2.get('ok') is True, 'вернул %r' % (conf2,))
                lim = await sb_rpc('mini_bonus_spend', {'p_init': init, 'p_id': aid, 'p_amount': 999999})
                step('защита лимита бонусов (списать слишком много нельзя)',
                     lim.get('ok') is False and ('бонус' in str(lim.get('error', '')) or 'отключена' in str(lim.get('error', ''))),
                     'ответ: %r' % (lim,))
                zero = await sb_rpc('mini_bonus_spend', {'p_init': init, 'p_id': aid, 'p_amount': 0})
                step('списание нуля не ломает запись', zero.get('ok') is True, str(zero.get('error', ''))[:120])
                canc = await sb_rpc('mini_cancel', {'p_init': init, 'p_id': aid, 'p_silent': True})
                step('отмена записи (mini_cancel)', canc.get('ok') is True, str(canc.get('error', ''))[:120])
                rows = await sb_get_where('appointments', 'id=eq.%s' % aid)
                step('статус «отменена» в базе', bool(rows) and (rows[0].get('data') or {}).get('status') == 'canceled')
                canc2 = await sb_rpc('mini_cancel', {'p_init': init, 'p_id': aid, 'p_silent': True})
                step('повторная отмена честно отклоняется', canc2.get('ok') is False, 'вернул %r' % (canc2,))
                rows = await sb_get_where('appointments', 'id=eq.%s' % aid)
                step('повторная отмена не меняет статус',
                     bool(rows) and (rows[0].get('data') or {}).get('status') == 'canceled')
                KNOWN_STATUS[aid] = 'canceled'
            except Exception as e:
                step('подтверждение/бонусы/отмена', False, '%s: %s' % (type(e).__name__, e))

    if 'admins' in ctx:
        before = len(ctx.get('admins') or [])
        try:
            a_nt = {'id': 'st-mn', 'date': bc.shift_ds(bc.now_ds(), 2), 'start': '12:00', 'dur': 30,
                    'serviceId': svc['id'], 'price': 1000, 'status': 'new', 'note': '',
                    'clientId': 'mselftest', 'source': 'miniapp', 'tg': MINI_TEST_TG, 'notified': False}
            await announce_appt(a_nt)
            step('уведомление мастеру о записи из апа (формат)',
                 any('Новая запись (апп)' in x for x in (ctx.get('admins') or [])[before:]), 'шаблон не совпал')
        except Exception as e:
            step('уведомление мастеру о записи из апа (формат)', False, '%s: %s' % (type(e).__name__, e))
    else:
        skip('уведомление мастеру о записи из апа (формат)', 'проверяется в /selftest')

    try:
        prof = await sb_rpc('mini_profile_save', {'p_init': init, 'p_name': MINI_TEST_NAME,
                                                  'p_phone': MINI_TEST_PHONE, 'p_bday': ''})
        step('сохранение профиля (mini_profile_save)', prof.get('ok') is True, str(prof.get('error', ''))[:120])
        rows = await sb_get_where('clients', sb_json_filter('tg', MINI_TEST_TG))
        c0 = (rows[0] or {}).get('data') if rows else None
        step('профиль записался в базу (имя и телефон)',
             bool(c0) and c0.get('name') == MINI_TEST_NAME and c0.get('phone') == MINI_TEST_PHONE,
             'в базе: name=%r phone=%r' % ((c0 or {}).get('name'), (c0 or {}).get('phone')))
    except Exception as e:
        step('сохранение профиля (mini_profile_save)', False, '%s: %s' % (type(e).__name__, e))

    try:
        async with HTTP.get(MINIAPP_URL) as r:
            page = await r.text()
        step('страница мини-аппа доступна на Pages (HTTP 200)', r.status == 200, 'HTTP %s' % r.status)
        step('страница содержит вызовы RPC записи',
             'mini_book' in page and 'mini_confirm' in page and len(page) > 10000,
             'маркеры не найдены' if 'mini_book' not in page or 'mini_confirm' not in page else '')
    except Exception as e:
        step('страница мини-аппа доступна на Pages (HTTP 200)', False, '%s: %s' % (type(e).__name__, e))

    try:
        await mini_test_cleanup()
        rows = await sb_get_where('clients', sb_json_filter('tg', MINI_TEST_TG))
        step('тестовые данные удалены, база чистая', not rows, 'осталось клиентов по тестовому tg: %d' % len(rows))
    except Exception as e:
        step('тестовые данные удалены', False, '%s: %s' % (type(e).__name__, e))

    detail = ' · '.join(steps) + ' (%.1f с)' % (time.time() - t0)
    MINI_TEST_LAST_TS, MINI_TEST_LAST_OK, MINI_TEST_LAST_DETAIL = time.time(), ok_all, detail
    return ok_all, detail


SELFTEST_CHAINS = [
    ('Реестр кнопок и состояний', _chain_registry),
    ('Запись ушла в мини-апп', _chain_client_app),
    ('Подтверждение записи', _chain_confirm),
    ('Отмена записи', _chain_cancel),
    ('Бонусы и правила', _chain_bonus_spend),
    ('Напоминание-сутки', _chain_reminders),
    ('Возвращение клиентов', _chain_invite),
    ('Техподдержка', _chain_support),
    ('Защита от поломок', _chain_bad_input),
    ('Живая база', _chain_live_data),
    ('Отзыв после визита', _chain_feedback),
    ('Оплата из панели', _chain_payment),
    ('Ручные команды', _chain_manual),
    ('Мини-апп: диагностика входа', _chain_mini_diag),
    ('Мини-апп: живой E2E', _chain_miniapp_real),
]


async def run_selftest():
    """Сухой прогон всех цепочек: изолированная копия данных, все отправки и записи
    в базу перехватываются — ничего не уходит наружу. Возвращает (ok, отчёт, сек)."""
    t0 = time.time()
    real_bot = bot
    st_g = ('bot', 'STATE', 'sb_upsert_one', 'refresh', 'send_admin', 'send_support',
            'notify_fail', 'open_ticket', 'PENDING', 'KNOWN_APPTS', 'KNOWN_STATUS',
            'FEEDBACK_ASKED', 'FBREASON', 'PAY_ASKED', 'SUPPORT_CHAT_ID', 'SUPPORT_LAST')
    saved = {k: globals()[k] for k in st_g}
    st = {
        'services': copy.deepcopy(saved['STATE'].get('services') or []),
        'settings': copy.deepcopy(saved['STATE'].get('settings') or {}),
        'appointments': [],
        'clients': [],
    }
    st['settings'].update({'bonusOn': True, 'bonusRate': 10, 'bonusMaxPct': 15, 'bonusExpireDays': 365})
    ups, admins, fails, inbox = [], [], [], []
    fake_bot = _SelfTestBot(real_bot, inbox)

    async def fake_upsert(table, row):
        ups.append((table, row))

    async def fake_admin(text, reply_markup=None):
        admins.append(text)

    async def fake_support(text):
        admins.append('[поддержка] ' + text)

    async def fake_fail(kind, e, force=False):
        fails.append((kind, e))

    async def fake_refresh():
        pass

    async def fake_ticket(chat_id):
        return (None, True)

    globals().update({
        'bot': fake_bot, 'STATE': st, 'sb_upsert_one': fake_upsert, 'refresh': fake_refresh,
        'send_admin': fake_admin, 'send_support': fake_support, 'notify_fail': fake_fail,
        'open_ticket': fake_ticket, 'PENDING': {}, 'KNOWN_APPTS': set(), 'KNOWN_STATUS': {},
        'FEEDBACK_ASKED': set(), 'TESTFAIL_ARMED': False, 'FBREASON': {}, 'PAY_ASKED': set(),
        'SUPPORT_CHAT_ID': ST_CHAT_B,
    })

    rep = []
    try:
        for name, fn in SELFTEST_CHAINS:
            try:
                okc, detail = await fn(st, {'inbox': inbox, 'ups': ups, 'admins': admins, 'fails': fails,
                                            'real_state': saved['STATE']})
            except Exception as e:
                okc, detail = False, 'упало: %s: %s' % (type(e).__name__, str(e)[:160])
            rep.append((name, okc, detail))
    finally:
        globals().update(saved)
    return all(okc for _, okc, _ in rep), rep, time.time() - t0


async def selftest_loop(interval: float = SELFTEST_INTERVAL):
    """Автопрогон цепочек раз в interval секунд. Всё тихо: только лог — в личку ничего."""
    global SELFTEST_LAST_TS, SELFTEST_LAST_OK, SELFTEST_LAST_REPORT
    while True:
        await asyncio.sleep(interval)
        try:
            ok_all, rep, secs = await run_selftest()
            SELFTEST_LAST_TS = time.time()
            SELFTEST_LAST_OK = ok_all
            SELFTEST_LAST_REPORT = rep
            bad = [n for n, okc, _ in rep if not okc]
            if ok_all:
                log.info('самопроверка: все цепочки ОК (%d, %.1f с)', len(rep), secs)
            else:
                log.warning('самопроверка: сбои в цепочках: %s', ', '.join(bad))
        except Exception as e:
            log.warning('самопроверка не прошла целиком: %r', e)
            await notify_fail('selftest', e)


@dp.message(Command('diag'))
async def cmd_diag(m: Message):
    if m.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        return
    await m.answer('🩺 Запускаю диагностику...')
    lines = ['🩺 Диагностика бота']
    ok_all = True
    db_ok = True
    counts = {}
    t0 = time.time()
    try:
        for table in ('clients', 'services', 'appointments', 'settings'):
            counts[table] = len(await sb_get(table))
        lines.append('1️⃣ База данных: ✅ связь есть (%.1f с)' % (time.time() - t0))
        lines.append('   клиенты: %d · услуги: %d · записи: %d · настройки: %d'
                     % (counts['clients'], counts['services'], counts['appointments'], counts['settings']))
    except Exception as e:
        db_ok = False
        ok_all = False
        lines.append('1️⃣ База данных: ❌ %s: %s' % (type(e).__name__, str(e)[:120]))
    if db_ok and LAST_REFRESH:
        lines.append('2️⃣ Синхронизация: ✅ данные получены %d сек. назад (кэш обновляется автоматически)'
                     % int(time.time() - LAST_REFRESH))
    elif db_ok:
        ok_all = False
        lines.append('2️⃣ Синхронизация: ❌ успешный refresh ещё не зафиксирован')
    else:
        lines.append('2️⃣ Синхронизация: ⚠️ база недоступна — бот работает на старых данных')
    now_ts = time.time()
    def _ago(ts):
        if not ts:
            return 'ещё не было'
        secs = max(0, int(now_ts - ts))
        return 'только что' if secs < 60 else '%d мин назад' % (secs // 60)
    alive = []
    if LAST_EXTERNAL_PING:
        gap = now_ts - LAST_EXTERNAL_PING
        alive.append('%s внешний пинг: %s' % ('✅' if gap <= PING_WARN_AT else '⚠️', _ago(LAST_EXTERNAL_PING)))
        if gap > PING_WARN_AT:
            ok_all = False
    elif now_ts - BOOT_TS > PING_WARN_AT:
        alive.append('⚠️ внешний пинг: ещё не приходил (cron-job.org)')
        ok_all = False
    else:
        alive.append('❔ внешний пинг: ждём первый пинг (cron-job.org)')
    alive.append('%s самопинг: %s' % ('✅' if LAST_SELF_PING else '❔', _ago(LAST_SELF_PING)))
    lines.append('3️⃣ Живость (контроль простоя):')
    lines.append('   ' + ' · '.join(alive))
    parts = []
    for key, name in (('reminders', 'напоминания'), ('invites', 'возвращение клиентов'),
                      ('watch', 'дозор записей'), ('keepalive', 'самопинг'), ('pingwatch', 'сторож пингов'),
                      ('selftest', 'самопроверка'), ('backup', 'автобэкап')):
        t = TASKS.get(key)
        if t is None:
            parts.append('⚠️ %s: не запущена' % name)
            ok_all = False
        elif t.done():
            err = None if t.cancelled() else t.exception()
            parts.append('❌ %s: остановлена (%s)' % (name, type(err).__name__ if err else 'отменена'))
            ok_all = False
        else:
            parts.append('✅ %s' % name)
    lines.append('4️⃣ Фоновые задачи: ' + ' · '.join(parts))
    if not SUPPORT_CHAT_ID:
        ok_all = False
        lines.append('5️⃣ Поддержка: ❌ не настроена (запросы пойдут админу)')
    elif SUPPORT_CHAT_ID == ADMIN_CHAT_ID:
        lines.append('5️⃣ Поддержка: ⚠️ совпадает с админом (id %s) — проверь SUPPORT_CHAT_ID' % SUPPORT_CHAT_ID)
    else:
        try:
            await bot.send_message(SUPPORT_CHAT_ID,
                                   '🧪 Проверка доставки — тест самодиагностики. Если видите это, канал работает.')
            lines.append('5️⃣ Поддержка: ✅ настроена (id %s), тест доставки отправлен — проверьте, что сообщение пришло'
                         % SUPPORT_CHAT_ID)
        except Exception as e:
            ok_all = False
            lines.append('5️⃣ Поддержка: ❌ доставка не удалась: %s: %s' % (type(e).__name__, str(e)[:120]))
    if SELFTEST_LAST_TS:
        st_ok = sum(1 for _, okc, _ in SELFTEST_LAST_REPORT if okc)
        lines.append('7️⃣ Самопроверка: %s %d/%d цепочек — %s'
                     % ('✅' if SELFTEST_LAST_OK else '❌', st_ok, len(SELFTEST_LAST_REPORT), _ago(SELFTEST_LAST_TS)))
        if not SELFTEST_LAST_OK:
            ok_all = False
    else:
        lines.append('7️⃣ Самопроверка: ❔ ещё не запускалась (автопрогон раз в %d мин; вручную — /selftest)'
                     % (SELFTEST_INTERVAL // 60))
    try:
        blines = await backup_diag()
        lines.append('8️⃣ ' + blines[0])
        lines.extend(blines[1:])
    except Exception as e:
        ok_all = False
        lines.append('8️⃣ Бэкапы: ❌ проверка не удалась: %s: %s' % (type(e).__name__, str(e)[:120]))
    if MINI_TEST_LAST_TS:
        lines.append('9️⃣ Мини-апп (живой E2E): %s %s'
                     % ('✅' if MINI_TEST_LAST_OK else '❌', _ago(MINI_TEST_LAST_TS)))
        if MINI_TEST_LAST_OK is False:
            ok_all = False
    else:
        lines.append('9️⃣ Мини-апп (живой E2E): ❔ ещё не запускалась (крутится в самопроверке раз в %d мин)'
                     % (SELFTEST_INTERVAL // 60))
    lines.append('6️⃣ Админ: id %s (уведомления о сбоях)' % ADMIN_CHAT_ID)
    now_msk = datetime.now(timezone(timedelta(hours=3)))
    lines.append('🕐 Время бота: %s МСК' % now_msk.strftime('%H:%M:%S, %d.%m.%Y'))
    lines.append('')
    lines.append('✅ Всё работает.' if ok_all else '❌ Есть проблемы — смотри строки с ❌ выше.')
    report = '\n'.join(lines)
    await m.answer(report)


@dp.message(Command('check'))
async def h_check(m: Message):
    if m.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        return
    await refresh()
    today = bc.now_ds()
    tomorrow = bc.shift_ds(today, 1)
    lines = ['📋 Проверка — %s' % bc.fmt_day(today), '']
    lines.append('⏰ Повторное подтверждение за сутки (завтра — %s):' % bc.fmt_day(tomorrow))
    tom = [a for a in STATE['appointments']
           if a.get('date') == tomorrow and a.get('status') in ('new', 'confirmed')]
    if not tom:
        lines.append('— записей на завтра нет')
    for a in tom:
        cl = find_client(a.get('clientId'))
        svc = find_service(a.get('serviceId'))
        lines.append('• %s · %s — %s — %s — подтверждение: %s'
                     % (he((cl or {}).get('name') or '?'), a.get('start'), he((svc or {}).get('name') or '?'),
                        bc.STATUS_LABELS.get(a.get('status') or '', '?'),
                        'отправлено' if a.get('remind1d') else 'не отправлено'))
    lines.append('')
    h0, h1 = inv_window()
    lines.append('🔁 Приглашения — интервалы в панели; отправка с %d:00 до %d:00 МСК:' % (h0, h1))
    cands = invite_candidates(today)
    if not cands:
        lines.append('— кандидатов нет')
    btns = []
    for cl, cat, days, last in cands[:15]:
        stb = bc.bonus_state(STATE['appointments'], STATE['settings'], cl)
        lines.append('• %s — %s: прошло %d дн. (норма %d) — ПОРА · бонусы %s'
                     % (he(cl.get('name') or '?'), CAT_INV_TEXT.get(cat, cat), days,
                        inv_days(cat), bc.fmt_money(stb['bal'])))
        btns.append([InlineKeyboardButton(
            text='🚀 Отправить: %s · %s' % (cl.get('name') or '?', CAT_INV_TEXT.get(cat, cat)),
            callback_data='try:%s:%s' % (cl.get('id'), cat))])
    lines.append('')
    lines.append('ℹ️ Подтверждения уходят каждые 5 мин, приглашения — каждые 30 мин.')
    rows = btns
    rows.append([InlineKeyboardButton(text='↩ В меню', callback_data='home')])
    await m.answer('\n'.join(lines), reply_markup=kb(rows))


@dp.callback_query(F.data.startswith('try:'))
async def cb_try(c: CallbackQuery):
    if c.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        await c.answer('Только для команды')
        return
    await c.answer()
    _, cid, cat = c.data.split(':', 2)
    cl = find_client(cid)
    if not cl or not cl.get('tg'):
        await c.message.answer('Клиент не найден или у него нет Telegram.')
        return
    days = 0
    for a in STATE['appointments']:
        if a.get('clientId') == cid and a.get('status') == 'done':
            svc = find_service(a.get('serviceId'))
            if svc and cat_of(svc) == cat:
                try:
                    d = (bc.parse_ds(bc.now_ds()) - bc.parse_ds(a.get('date') or '')).days
                    days = max(days, d)
                except (ValueError, TypeError):
                    pass
    ok = await send_invite(cl, cat, days)
    await c.message.answer('✅ Отправлено: %s (%s)' % (he(cl.get('name') or '?'), CAT_INV_TEXT.get(cat, cat))
                           if ok else '❌ Не доставлено — смотри логи.')


KNOWN_APPTS = set()
KNOWN_STATUS = {}


async def announce_appt(a, missed=False):
    cl = next((c for c in STATE['clients'] if c.get('id') == a.get('clientId')), None)
    svc = next((s for s in STATE['services'] if s.get('id') == a.get('serviceId')), None)
    tag = {'bot': 'бот', 'miniapp': 'апп'}.get(a.get('source') or '', 'панель')
    await send_admin('📝 %s (%s): %s, %s — %s, %s %s, %s%s'
                     % ('Догоняющая запись' if missed else 'Новая запись', tag,
                        he((cl or {}).get('name') or '?'), he((cl or {}).get('phone') or '?'),
                        he((svc or {}).get('name') or '?'), bc.fmt_day(a.get('date') or ''),
                        a.get('start') or '', bc.fmt_money(a.get('price') or 0),
                        (' · ' + he(a['note'])) if a.get('note') else ''))


async def mark_notified(a):
    a['notified'] = True
    try:
        await sb_upsert_one('appointments', a)
    except Exception as ue:
        log.warning('не удалось пометить notified: %s', ue)


FEEDBACK_ASKED = set()


async def maybe_feedback(a):
    """Отправить клиенту опрос после визита. Вызывается только по решению мастера
    (fb_review_accept). Флаг — в поле feedback записи: '' — не спрашивали,
    'admin_pending' — ждём решения мастера, 'asked' — опрос отправлен,
    'good'/'bad' — ответ клиента, 'skipped' — мастер отказал. Опрос только
    свежим визитам (сегодня/вчера). Текст — официальный, обращение на «Вы»."""
    if a.get('status') != 'done' or a.get('feedback') or not a.get('tg'):
        return
    if a.get('date') and a['date'] < bc.shift_ds(bc.now_ds(), -1):
        return
    aid = a.get('id') or ''
    a['feedback'] = 'asked'
    try:
        await sb_upsert_one('appointments', a)
    except Exception as ue:
        log.warning('не удалось пометить feedback asked: %s', ue)
    try:
        await bot.send_message(a['tg'],
                               FB_MSG_TXT,
                               reply_markup=kb([[InlineKeyboardButton(text='👍 Понравилось', callback_data='fb:good:' + aid),
                                                 InlineKeyboardButton(text='👎 Не очень', callback_data='fb:bad:' + aid)]]))
        await log_event('bot', 'feedback_asked', 'опрос после визита: %s %s' % (a.get('date'), a.get('start')))
    except Exception as e:
        log.warning('опрос после визита не доставлен: %s', e)


async def fb_apply(a, val):
    """Сохранить ответ клиента на опрос после визита и показать его админу."""
    a['feedback'] = val
    try:
        await sb_upsert_one('appointments', a)
    except Exception as ue:
        log.warning('не удалось сохранить отзыв: %s', ue)
    cl = find_client(a.get('clientId'))
    svc = next((s for s in STATE['services'] if s.get('id') == a.get('serviceId')), None)
    await send_admin('%s Отзыв: %s — %s, %s, %s'
                     % ('👍' if val == 'good' else '👎',
                        'понравилось' if val == 'good' else 'не очень',
                        he((cl or {}).get('name') or '?'), he((svc or {}).get('name') or '?'),
                        bc.fmt_day(a.get('date') or '')))


# Тексты цепочки отзыва после сеанса — общие для настоящей логики и команды /fbtest (не дублируем).
FB_Q_TXT = '⏰ Время сеанса подошло к концу: %s, %s — %s, %s.\nДопустить клиента до отзыва?'
FB_MSG_TXT = 'Здравствуйте! Благодарим за визит в студию «Культура». Как всё прошло? 👇'
FB_THANK_GOOD = 'Благодарим за обратную связь! Будем рады видеть Вас снова 🤍'
# Хвост п.3 (вариант А): блок ссылок после «👍» — Яндекс Карты и ТГ-канал с отзывами.
# Пока пустой: допишем ссылки, как только они появятся (тогда сюда вставить текст с URL) [user 18.12 10:03].
FB_GOOD_LINKS = ''
FB_THANK_BAD = 'Благодарим за честность — всё учтём.'
FB_DECLINE_TXT = ('Готово — клиент отзыва не получит, запись отмечена как «посетил».\n'
                  'Напишите одной строкой, почему — причина сохранится в карточке записи. Можно не отвечать.')
FB_REASON_OK = 'Готово, причина записана в карточке записи.'
FBREASON = {}  # chat_id -> id записи, по которой мастер объясняет отказ от отзыва ('TEST' — тест /fbtest)

# П.14: вопрос об оплате в конце сеанса — мастер отвечает один раз, всё уходит в базу.
PAY_Q_TXT = ('⏰ Время сеанса подошло к концу: %s, %s — %s, %s.\n'
             '💰 К оплате %s. Как оплатили? (если уже отмечено в панели — жми «Пропустить»)')
PAY_SUM_TXT = 'Оплата за: %s\nСпособ: %s. Сколько деньгами?'
PAY_OWN_TXT = 'Введите сумму деньгами одним числом (например, 1000). «отмена» — не записывать.'
PAY_CANCEL_TXT = 'Ок, отменено — ничего не записано.'
PAY_BAD_SUM_TXT = 'Не похоже на сумму. Введите число, например: 1000'
PAY_METHODS_TXT = {'cash': 'наличные', 'transfer': 'перевод', 'promo': 'промокод',
                   'cert': 'сертификат', 'mixed': 'совмещённый'}
PAY_ASKED = set()  # id записей, которым уже задавали вопрос об оплате в конце сеанса


async def pay_review_request(a):
    """П.14: конец сеанса — спросить мастера об оплате (способ и сумма) и сразу за этим
    — об отзыве. Если оплата уже отмечена в панели (payment_status заполнен) — вопрос об
    оплате не показываем. «Пропустить» = не отмечать (можно позже в панели)."""
    aid = a.get('id') or ''
    if a.get('feedback') or a.get('status') in ('canceled', 'noshow'):
        return
    if a.get('payment_status') in ('paid', 'deposit', 'unpaid'):
        await fb_review_request(a)
        return
    if aid in PAY_ASKED:
        return
    if a.get('date') and a['date'] < bc.shift_ds(bc.now_ds(), -1):
        await fb_review_request(a)
        return
    PAY_ASKED.add(aid)
    cl = find_client(a.get('clientId'))
    svc = find_service(a.get('serviceId'))
    price = max(int(a.get('price') or 0) - int(a.get('bonusSpent') or 0), 0)
    try:
        await send_admin(PAY_Q_TXT
                         % (he((cl or {}).get('name') or '?'), he((svc or {}).get('name') or '?'),
                            bc.fmt_day(a.get('date') or ''), a.get('start') or '',
                            bc.fmt_money(price)),
                         reply_markup=kb([
                             [InlineKeyboardButton(text='💵 Наличные', callback_data='pay:m:%s:cash' % aid),
                              InlineKeyboardButton(text='💳 Перевод', callback_data='pay:m:%s:transfer' % aid)],
                             [InlineKeyboardButton(text='🎟 Промокод', callback_data='pay:m:%s:promo' % aid),
                              InlineKeyboardButton(text='🎁 Сертификат', callback_data='pay:m:%s:cert' % aid)],
                             [InlineKeyboardButton(text='🧩 Совмещённый', callback_data='pay:m:%s:mixed' % aid),
                              InlineKeyboardButton(text='⏭ Пропустить', callback_data='pay:m:%s:skip' % aid)]]))
        await log_event('bot', 'payment_review', 'вопрос мастеру об оплате: %s %s' % (a.get('date'), a.get('start')))
    except Exception as e:
        log.warning('вопрос об оплате не доставлен: %s', e)
        await notify_fail('payment_review', e)


async def pay_save(a, method, amount):
    """П.14: сохранить оплату из бота. Повторного уведомления не будет — KNOWN_PAY
    обновляем сами, чтобы дозор не счёл это внешним изменением. Дальше — вопрос об отзыве."""
    aid = a.get('id') or ''
    a['payment_status'] = 'paid'
    a['payment_method'] = method
    a['payment_amount'] = int(amount or 0)
    try:
        await sb_upsert_one('appointments', a)
    except Exception as ue:
        log.warning('не удалось сохранить оплату из бота: %s', ue)
        await notify_fail('payment_save', ue)
    KNOWN_PAY[aid] = ('paid', method, int(amount or 0), a.get('payment_note') or '')
    m_txt = PAY_METHODS_TXT.get(method, method)
    await log_event('bot', 'payment', 'оплата из бота: %s %s: %s %s'
                    % (a.get('date'), a.get('start'), m_txt, bc.fmt_money(int(amount or 0))))
    await fb_review_request(a, lead='✅ Оплата записана: %s, %s.\nДопустить клиента до отзыва?'
                            % (m_txt, bc.fmt_money(int(amount or 0))))


async def fb_review_request(a, lead=None):
    """Конец сеанса: спросить мастера, допустить ли клиента до отзыва.
    Флаг решения — в поле feedback записи: '' -> 'admin_pending'.
    lead — текст заголовка: после оплаты из бота сообщаем «Оплата записана», а не повторяем «⏰»."""
    if a.get('feedback') or a.get('status') in ('canceled', 'noshow') or not a.get('tg'):
        return
    if a.get('date') and a['date'] < bc.shift_ds(bc.now_ds(), -1):
        return
    aid = a.get('id') or ''
    if aid in FEEDBACK_ASKED:
        return
    FEEDBACK_ASKED.add(aid)
    a['feedback'] = 'admin_pending'
    try:
        await sb_upsert_one('appointments', a)
    except Exception as ue:
        log.warning('не удалось пометить admin_pending: %s', ue)
    cl = find_client(a.get('clientId'))
    svc = find_service(a.get('serviceId'))
    if lead is None:
        lead = FB_Q_TXT % (he((cl or {}).get('name') or '?'), he((svc or {}).get('name') or '?'),
                           bc.fmt_day(a.get('date') or ''), a.get('start') or '')
    try:
        await send_admin(lead,
                         reply_markup=kb([[InlineKeyboardButton(text='📨 Отправить отзыв', callback_data='fbr:yes:' + aid),
                                           InlineKeyboardButton(text='🚫 Не отправлять', callback_data='fbr:no:' + aid)]]))
        await log_event('bot', 'feedback_review', 'вопрос мастеру об отзыве: %s %s' % (a.get('date'), a.get('start')))
    except Exception as e:
        log.warning('вопрос об отзыве не доставлен: %s', e)
        await notify_fail('feedback_review', e)


async def fb_review_accept(a, chat):
    """Мастер разрешил отзыв: статус — «посетил», клиенту уходит опрос на «Вы»."""
    if a.get('feedback') != 'admin_pending':
        await bot.send_message(chat, 'Решение уже принято или запись изменилась.')
        return
    if a.get('status') != 'done':
        a['status'] = 'done'
    KNOWN_STATUS[a.get('id')] = 'done'
    a['feedback'] = ''
    try:
        await sb_upsert_one('appointments', a)
    except Exception as ue:
        log.warning('не удалось отметить выполнение записи: %s', ue)
    cl = find_client(a.get('clientId'))
    svc = find_service(a.get('serviceId'))
    who = '%s, %s — %s, %s' % (he((cl or {}).get('name') or '?'), he((svc or {}).get('name') or '?'),
                               bc.fmt_day(a.get('date') or ''), a.get('start') or '')
    if a.get('tg'):
        await maybe_feedback(a)
        await send_admin('📨 Отзыв отправлен: %s' % who)
    else:
        await send_admin('⚠️ Отзыв не отправить: у клиента нет Telegram. Статус записи — «посетил»: %s' % who)
    await log_event('bot', 'feedback_accepted', 'отзыв отправлен по решению мастера: %s %s' % (a.get('date'), a.get('start')))


async def fb_review_decline(a, chat):
    """Мастер решил не отправлять отзыв: статус — «посетил», пометка в примечании."""
    if a.get('feedback') != 'admin_pending':
        await bot.send_message(chat, 'Решение уже принято или запись изменилась.')
        return
    if a.get('status') != 'done':
        a['status'] = 'done'
    KNOWN_STATUS[a.get('id')] = 'done'
    a['feedback'] = 'skipped'
    note = (a.get('note') or '').strip()
    a['note'] = (note + (' · ' if note else '') + '🚫 отзыв: решение мастера')[:480]
    try:
        await sb_upsert_one('appointments', a)
    except Exception as ue:
        log.warning('не удалось сохранить отказ от отзыва: %s', ue)
    FBREASON[chat] = a.get('id') or ''
    try:
        await bot.send_message(chat, FB_DECLINE_TXT)
    except Exception as e:
        log.warning('вопрос о причине не доставлен: %s', e)
    await log_event('bot', 'feedback_skipped', 'отзыв не отправлен по решению мастера: %s %s' % (a.get('date'), a.get('start')))


async def fb_decline_reason(a, text):
    """Причина отказа от отзыва от мастера — в примечание записи (видит только админ)
    и в заметку клиента в базе (п.13: строка с датой, append с новой строки)."""
    reason = (text or '').strip()
    if not a or not reason:
        return False
    note = (a.get('note') or '').strip()
    if '🚫 отзыв: решение мастера' in note:
        a['note'] = note.replace('🚫 отзыв: решение мастера', '🚫 отзыв не отправлен: %s' % reason)
    else:
        a['note'] = (note + (' · ' if note else '') + '🚫 отзыв не отправлен: %s' % reason)[:480]
    try:
        await sb_upsert_one('appointments', a)
    except Exception as ue:
        log.warning('не удалось сохранить причину: %s', ue)
        await notify_fail('feedback_reason', ue)
        return False
    cl = find_client(a.get('clientId'))
    if cl:
        line = '📅 %s · отзыв не отправлен: %s' % (bc.fmt_day(a.get('date') or ''), reason[:200])
        cn = (cl.get('note') or '').strip()
        cl['note'] = (cn + ('\n' if cn else '') + line)[:1000]
        try:
            await sb_upsert_one('clients', cl)
        except Exception as ue:
            log.warning('не удалось записать комментарий в карточку клиента: %s', ue)
            await notify_fail('client_note', ue)
    await log_event('bot', 'feedback_reason', 'причина отказа: %s' % reason[:80])
    return True


KNOWN_PAY = {}  # id записи -> (payment_status, method, amount, note): изменение оплаты шлём админу


async def payment_announce(a, prev, now, target=None):
    """П.7: оплата отмечена в панели — уведомить админа о способе и сумме.
    Поля записи: payment_status ('paid'/'deposit'/'unpaid'/''), payment_method
    ('cash'/'transfer'/'promo'/'cert'/'mixed'/''), payment_amount (int, деньги), payment_note."""
    cl = find_client(a.get('clientId'))
    svc = find_service(a.get('serviceId'))
    who = '%s, %s — %s, %s' % (he(a.get('payName') or (cl or {}).get('name') or '?'),
                               he(a.get('payService') or (svc or {}).get('name') or '?'),
                               bc.fmt_day(a.get('date') or ''), a.get('start') or '')
    async def out(txt):
        if target is None:
            await send_admin(txt)
        else:
            await bot.send_message(target, txt)
    if not now[0] and prev[0]:
        await out('💰 Оплата убрана: %s' % who)
        await log_event('bot', 'payment', 'оплату сняли: %s %s' % (a.get('date'), a.get('start')))
        return
    st_map = {'paid': 'оплачено', 'deposit': 'предоплата', 'unpaid': 'не оплачено'}
    method_map = {'cash': 'наличные', 'transfer': 'перевод', 'promo': 'промокод',
                  'cert': 'сертификат', 'mixed': 'совмещённый'}
    st_txt = st_map.get(now[0], now[0] or 'статус не указан')
    method = method_map.get(now[1], now[1] or '')
    line = '💰 Оплата: %s — %s' % (who, st_txt)
    if method:
        line += ', %s' % method
    if now[2]:
        line += ', %s' % bc.fmt_money(int(now[2]))
    if now[3]:
        line += '\n📝 %s' % he(now[3])
    await out(line)
    await log_event('bot', 'payment', 'оплата отмечена: %s %s: %s %s'
                    % (a.get('date'), a.get('start'), st_txt, method))


async def watch_pass(first=False):
    global TESTFAIL_ARMED
    if TESTFAIL_ARMED and not first:
        TESTFAIL_ARMED = False
        raise RuntimeError('Тестовая проверка /testfail: настоящая ошибка в обходе записей')
    await refresh()
    now_d = bc.now_ds()
    now = datetime.now(bc.MOSCOW)
    for a in list(STATE['appointments']):
        aid = a.get('id')
        if not aid:
            continue
        st = a.get('status')
        if aid not in KNOWN_APPTS:
            KNOWN_APPTS.add(aid)
            KNOWN_STATUS[aid] = st
            if st == 'canceled' or (a.get('date') or '') <= now_d:
                continue
            if not a.get('notified'):
                await announce_appt(a, missed=first)
                await mark_notified(a)
            continue
        prev = KNOWN_STATUS.get(aid)
        KNOWN_STATUS[aid] = st
        if prev and prev != 'canceled' and st == 'canceled':
            svc = next((s for s in STATE['services'] if s.get('id') == a.get('serviceId')), None)
            await send_admin('❌ Запись отменена (панель): %s, %s — %s'
                             % (bc.fmt_day(a.get('date') or ''), a.get('start') or '',
                                he((svc or {}).get('name') or '?')))
        pay_now = (a.get('payment_status') or '', a.get('payment_method') or '',
                   int(a.get('payment_amount') or 0), a.get('payment_note') or '')
        prev_pay = KNOWN_PAY.get(aid)
        KNOWN_PAY[aid] = pay_now
        if prev_pay and prev_pay != pay_now:
            await payment_announce(a, prev_pay, pay_now)
        if st in ('new', 'confirmed', 'done'):
            try:
                end_dt = datetime.strptime('%s %s' % (a.get('date'), a.get('start') or ''),
                                           '%Y-%m-%d %H:%M').replace(tzinfo=bc.MOSCOW) \
                    + timedelta(minutes=int(a.get('dur') or 0))
            except Exception:
                continue
            if now >= end_dt:
                await pay_review_request(a)



# ---------------- авто-выполнение визитов (лояльность) ----------------

AUTO_DONE_DELAY_MIN = 120  # через сколько минут после конца визита помечать «выполнен»
LOYAL_EVERY = 8            # каждый N-й выполненный визит — повышенный процент (как в панели)

async def auto_done_pass():
    """Визиты, время которых прошло, автоматически помечаются «выполнен»,
    и клиенту начисляются бонусы (базовый % или повышенный на каждый 8-й визит).
    Датировано концом визита; за 2 часа после конца мастер ещё успеет
    отметить неявку в панели — тогда статус не меняется."""
    await refresh()
    now_dt = datetime.now(bc.MOSCOW)
    now_d = bc.now_ds()
    st = STATE.get('settings') or {}
    bonus_on = bool(st.get('bonusOn'))
    rate_base = int(st.get('bonusRate') or 0) if bonus_on else 0
    _b = st.get('bonusRateBig')
    rate_big = 15 if _b is None else int(_b or 0)
    changed = 0
    appts = sorted([a for a in STATE.get('appointments') or [] if a.get('status') in ('new', 'confirmed')],
                   key=lambda x: ((x.get('date') or ''), (x.get('start') or '')))
    for a in appts:
        aid = a.get('id')
        if not aid:
            continue
        ds = a.get('date') or ''
        if not ds or ds > now_d:
            continue
        end_dt = None
        try:
            end_dt = datetime.strptime(ds + ' ' + (a.get('start') or '00:00'), '%Y-%m-%d %H:%M') \
                     .replace(tzinfo=bc.MOSCOW) \
                     + timedelta(minutes=int(a.get('dur') or 0))
        except Exception:
            pass
        if end_dt and now_dt < end_dt + timedelta(minutes=AUTO_DONE_DELAY_MIN):
            continue  # визит ещё «свежий» — мастеру оставляем шанс отметить неявку
        cid = a.get('clientId') or ''
        price = int(a.get('price') or 0)
        if bonus_on and cid and price > 0:
            prior = sum(1 for x in STATE.get('appointments') or []
                        if x.get('clientId') == cid and x.get('status') == 'done' and x.get('id') != aid)
            rate = rate_base
            if rate and rate_big and ((prior + 1) % LOYAL_EVERY) == 0:
                rate = rate_big
            a['bonusEarned'] = price * rate // 100
        else:
            a['bonusEarned'] = 0
        a['status'] = 'done'
        KNOWN_STATUS[aid] = 'done'
        try:
            await sb_upsert_one('appointments', a)
            changed += 1
        except Exception as e:
            a['status'] = 'confirmed'
            KNOWN_STATUS[aid] = 'confirmed'
            log.warning('auto-done не сохранён (%s): %s', aid, e)
    if changed:
        log.info('auto-done: %d визитов отмечено выполненными', changed)


async def auto_done_loop():
    while True:
        try:
            await auto_done_pass()
        except Exception as e:
            log.warning('auto-done: %s', e)
            await notify_fail('auto-done', e)
        await asyncio.sleep(300)


async def appts_watch_loop():
    # Первый проход: о будущих записях без отметки notified сообщаем — так дозор
    # «догоняет» уведомления, пропущенные пока бот спал, и записи из панели.
    try:
        await watch_pass(first=True)
    except Exception as e:
        log.warning('первичный обход записей не удался: %s', e)
    while True:
        await asyncio.sleep(60)
        try:
            await watch_pass()
        except Exception as e:
            await notify_fail('watch', e)


async def reminders_loop():
    while True:
        try:
            await refresh()
            now = datetime.now(bc.MOSCOW)
            today = now.strftime('%Y-%m-%d')
            for a in STATE['appointments']:
                if a.get('remind2h') or a.get('date') != today:
                    continue
                if a.get('status') not in ('new', 'confirmed') or not a.get('tg'):
                    continue
                st = (a.get('start') or '').strip()
                if st and ':' not in st:
                    st += ':00'  # запись со временем без минут («12») — считаем «12:00»
                try:
                    dt = datetime.strptime('%s %s' % (a['date'], st), '%Y-%m-%d %H:%M').replace(tzinfo=bc.MOSCOW)
                except Exception:
                    continue  # кривая запись не роняет весь цикл напоминаний
                mins_left = (dt - now).total_seconds() / 60.0
                if 0 <= mins_left <= 120:
                    svc = find_service(a.get('serviceId'))
                    try:
                        await bot.send_message(a['tg'], '🔔 Через пару часов — <b>%s</b> (%s). До встречи!'
                                               % (he((svc or {}).get('name') or 'запись'), st))
                        a['remind2h'] = True
                        await sb_upsert_one('appointments', a)
                        await log_event('bot', 'reminder2h', 'напоминание 2ч: %s %s' % (a.get('date'), a.get('start')))
                    except Exception as e:
                        log.warning('напоминание не доставлено: %s', e)
            # П.5-замена: напоминание ровно за 24 часа (визит - 24ч), а не в начале дня накануне.
            for a in remind24_list(now):
                svc = find_service(a.get('serviceId'))
                when = 'Завтра в %s' % a.get('start') if a.get('date') == bc.shift_ds(today, 1) \
                    else '%s в %s' % (a.get('date'), a.get('start'))
                try:
                    await bot.send_message(a['tg'],
                                           '⏰ %s — <b>%s</b>.\nПодтвердите, что время Вам подходит 👇'
                                           % (when, he((svc or {}).get('name') or 'запись')),
                                           reply_markup=kb([[InlineKeyboardButton(text='✅ Подтверждаю', callback_data='ok:' + a['id']),
                                                             InlineKeyboardButton(text='🚫 Не смогу', callback_data='no:' + a['id'])]]))
                    a['remind1d'] = True
                    await sb_upsert_one('appointments', a)
                    await log_event('bot', 'reminder1d', 'напоминание 24ч: %s %s' % (a.get('date'), a.get('start')))
                except Exception as e:
                    log.warning('напоминание-24ч не доставлено: %s', e)
        except Exception as e:
            log.warning('reminders: %s', e)
            await notify_fail('reminders', e)
        await asyncio.sleep(300)


# ---------------- сторож внешнего пинга (Patch v1.1.8) ----------------


async def ping_watch_loop(interval: float = 60):
    """Следит за внешними пингами (cron-job.org). Если более PING_WARN_AT секунд внешнего
    пинга не было — предупреждение в чат поддержки (не чаще PING_WARN_COOLDOWN)."""
    global PING_LAST_WARN
    while True:
        await asyncio.sleep(interval)
        try:
            if not LAST_EXTERNAL_PING:
                if time.time() - BOOT_TS > 20 * 60 and time.time() - PING_LAST_WARN > PING_WARN_COOLDOWN:
                    PING_LAST_WARN = time.time()
                    await send_support('⚠️ Ошибка пинга cron-job: внешний пинг ещё ни разу не приходил.\n'
                                       'Проверь cron-job.org: включён ли кронджоб, URL и расписание.\n'
                                       'Самопинг пока держит сервис, но не заменяет внешний пингер.')
                    await notify_fail('cronjob', RuntimeError('внешний пинг не приходил ни разу за 20 мин'))
                continue
            gap = time.time() - LAST_EXTERNAL_PING
            if gap > PING_WARN_AT and time.time() - PING_LAST_WARN > PING_WARN_COOLDOWN:
                PING_LAST_WARN = time.time()
                await send_support('⚠️ Ошибка пинга cron-job: внешний пинг не приходит уже %d минут.\n'
                                   'Проверь cron-job.org — кронджоб мог отключиться.\n'
                                   'Пока работает самопинг-страховка, но она не заменяет внешний пингер.'
                                   % int(gap // 60))
                await notify_fail('cronjob', RuntimeError('внешний пинг молчит %d с' % int(gap)))
        except Exception as e:
            log.warning('ping_watch: %s', e)


# ---------------- health-check ----------------
async def health(request):
    """health-check: считаем входящие пинги. Собственный пинг (страховка) помечен
    заголовком X-Kultura-Ping: self; все прочие считаются внешними (cron-job.org, браузер)."""
    global LAST_SELF_PING, LAST_EXTERNAL_PING
    if request.headers.get('X-Kultura-Ping') == 'self':
        LAST_SELF_PING = time.time()
    else:
        LAST_EXTERNAL_PING = time.time()
    return web.Response(text='ok')


async def start_http():
    port = int(os.environ.get('PORT') or 8000)
    app = web.Application()
    app.router.add_get('/', health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', port)
    await site.start()
    log.info('health-check на порту %d', port)


# ---------------- поддержка: чаты ----------------

@dp.message(Command('done'))
async def cmd_done(m: Message):
    if m.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        return
    arg = (m.text or '').split()
    num = int(arg[1]) if len(arg) > 1 and arg[1].isdigit() else None
    rows = await tickets_rows()
    if rows is None:
        await m.answer('❌ Таблица чатов недоступна — нужна таблица support_tickets в Supabase (SQL в моём ответе).')
        return
    open_t = open_tickets_sorted(rows)
    if not open_t:
        await m.answer('🛟 Открытых чатов нет — закрывать нечего.')
        return
    if num is not None:
        t = next((r for r in open_t if ticket_num(r) == num), None)
        if t is None:
            await m.answer('🛟 Открытого чата №%d нет. Список: /tickets' % num)
            return
    else:
        t = open_t[-1]
    await close_ticket(t)
    try:
        await bot.send_message(t['client_id'], '🛟 Вопрос решён — чат №%d закрыт.\nЕсли понадобится помощь — снова нажми 🛟 Техподдержка.' % ticket_num(t))
    except Exception as e:
        log.warning('не удалось уведомить клиента о закрытии: %s', e)
        await m.answer('⚠️ Тикет закрыт, но клиент не уведомлён: %s' % e)
        return
    await m.answer('✅ Чат №%d закрыт, клиент уведомлён.' % ticket_num(t))


@dp.message(Command('close'))
async def cmd_close(m: Message):
    await cmd_done(m)


@dp.message(Command('tickets'))
async def cmd_tickets(m: Message):
    if m.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        return
    rows = await tickets_rows()
    if rows is None:
        await m.answer('❌ Таблица чатов недоступна — нужна таблица support_tickets в Supabase.')
        return
    open_t = open_tickets_sorted(rows)
    if not open_t:
        await m.answer('🛟 Открытых чатов нет. Новые появляются, когда клиент пишет в поддержку.')
        return
    lines = ['🛟 Открытые чаты:']
    for t in open_t:
        cl = find_client_by_tg(t.get('client_id'))
        lines.append('№%d — %s, tg id %s, открыт %s' % (ticket_num(t), he((cl or {}).get('name') or 'клиент'), t.get('client_id'), t.get('created_at') or '?'))
    lines.append('Закрыть: /done [номер] — без номера закроет последний активный.')
    await m.answer('\n'.join(lines))


@dp.message(Command('testfail', ignore_case=True))
async def cmd_testfail(m: Message):
    """П.12: настоящая проверка «🚨 Сбой бота»: обход записей уронится реальной ошибкой,
    контрольная часть поймает её как обычный сбой (с кулдауном 10 минут)."""
    if m.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        return
    global TESTFAIL_ARMED
    TESTFAIL_ARMED = True
    await m.answer('🧪 Взведено: следующий обход записей уронится настоящей ошибкой.\n'
                   'В течение минуты в чат поддержки и тебе прилетит «🚨 Сбой бота [watch]» — ровно так, как при реальном сбое.\n'
                   'Повторная проверка сработает не раньше чем через 10 минут — защита от спама, как у настоящих ошибок.')


MANUAL_TXT = (
    '🧪 Ручные проверки — что и как проверить\n\n'
    '1️⃣ Живость\n'
    '• /diag — база, пинги, фоновые задачи, поддержка. Ожидание: все секции ✅\n'
    '• /selftest — самопроверка всех цепочек бота. Ожидание: ✅ у всех\n'
    '• /testfail — живая проверка «🚨 Сбой бота»: обход записей уронится настоящей ошибкой, уведомление придёт в течение минуты\n\n'
    '• /fbtest — тест цепочки отзыва: настоящая отправка в твой чат\n\n'
    '• /paytest — тест уведомления об оплате: настоящий формат, в твой чат\n\n'
    '• /mtest — живой E2E мини-аппа: около 25 проверок — вход, подделка подписи, каталог,\n'
    '  отказы (прошлое/нерабочий день/мусорное время/чужая услуга), цена по расчёту бота,\n'
    '  двойная запись, подтверждение, бонусы, отмена, профиль, страница на Pages\n\n'
    '2️⃣ Записи\n'
    '• /check — записи на сегодня и завтра + кандидаты на приглашение\n'
    '• Панель → «Все записи»: фильтры, сортировка, группировка по дням, клик → карточка записи и клиента\n\n'
    '3️⃣ Запись клиентом\n'
    '• Мини-апп: у клиента кнопка «🌐 Запись» → услуги → день → время → списание бонусов → подтверждение\n'
    '• Проверка: /start → открыть ап, сделать тест-запись с телефона; ожидание: запись в /check, уведомление «Новая запись (апп)»\n\n'
    '4️⃣ Напоминания\n'
    '• /remindnow — кому уйдут напоминания прямо сейчас (за 24ч и за 2ч). Только предпросмотр, без отправки\n\n'
    '5️⃣ Отзывы после визита\n'
    '• Пометь визит выполненным в панели → клиент получит опрос 👍/👎 → ответ сохранится, тебе прилетит отзыв\n\n'
    '6️⃣ Бонусы\n'
    '• Начисление автоматическое при «выполнен» (панель или авто-закрытие визитов), базовый % и каждый 8-й — из настроек\n'
    '• Правила у клиента: /bonus или в мини-аппе «Программа лояльности»; списание — при записи в мини-аппе\n\n'
    '7️⃣ Поддержка\n'
    '• Клиент пишет в техподдержку → тикет открыт → ответь обычным текстом → клиент получит ответ\n'
    '• /tickets — открытые чаты, /done N — закрыть\n\n'
    '8️⃣ Бэкапы\n'
    '• /backup — дамп в чат + копия на Яндекс Диск\n\n'
    'Регулярность: /diag и /selftest сами крутятся каждые 10 минут. Остальное — когда нужно.')


@dp.message(Command('manual', ignore_case=True))
async def cmd_manual(m: Message):
    """П.11: справочник ручных проверок всех функций по шагам."""
    if m.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        return
    await m.answer(MANUAL_TXT)


@dp.message(Command('remindnow', ignore_case=True))
async def cmd_remindnow(m: Message):
    """П.11: предпросмотр напоминаний — кому уйдут прямо сейчас (без отправки)."""
    if m.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        return
    now = datetime.now(bc.MOSCOW)
    d24 = remind24_list(now)
    d2 = []
    for a in STATE['appointments']:
        if a.get('remind2h') or a.get('status') not in ('new', 'confirmed') or not a.get('tg'):
            continue
        try:
            dt = datetime.strptime('%s %s' % (a['date'], a['start']), '%Y-%m-%d %H:%M').replace(tzinfo=bc.MOSCOW)
        except Exception:
            continue
        if 0 < (dt - now).total_seconds() <= 7200:
            d2.append(a)

    def row(a, mark):
        cl = find_client(a.get('clientId'))
        svc = find_service(a.get('serviceId'))
        return '%s %s · %s — %s %s' % (mark, he((cl or {}).get('name') or '?'), he((svc or {}).get('name') or '?'),
                                       a.get('date'), a.get('start'))
    lines = ['🔔 Предпросмотр напоминаний (без отправки):', '']
    if d24:
        lines.append('⏰ За 24 часа (уйдут в ближайшие 5 мин):')
        lines += [row(a, '•') for a in d24]
    if d2:
        lines.append('')
        lines.append('🔔 За 2 часа (уйдут в ближайшие 5 мин):')
        lines += [row(a, '•') for a in d2]
    if not d24 and not d2:
        lines.append('Сейчас никому не уходит — ближайшие напоминания смотри в /check.')
    lines.append('')
    lines.append('ℹ️ Это только предпросмотр: сами напоминания отправит автоматика.')
    await m.answer('\n'.join(lines))


@dp.message(Command('helpsup', ignore_case=True))
async def cmd_helpsup(m: Message):
    if m.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        return
    await m.answer('🛟 Команды поддержки:\n'
                   '/diag — самодиагностика бота и базы\n'
                   '/selftest — самопроверка всех цепочек бота (на изолированной копии данных)\n'
                   '/tickets — открытые чаты с клиентами\n'
                   '/done [номер] — закрыть чат (без номера — последний активный); /close — синоним\n'
                   '/check — кандидаты на возвращение, с кнопками отправки\n'
                   '/id — узнать chat id\n'
                   '/helpsup — этот список\n'
                   '/manual — ручные проверки всех функций по шагам\n'
                   '/remindnow — кому уйдут напоминания прямо сейчас\n'
                   '/testfail — живая проверка «🚨 Сбой бота»: настоящая ошибка в обходе записей, уведомление в течение минуты\n'
                   '/mtest — живой E2E мини-аппа: реальный прогон RPC (запись → подтверждение → бонусы → отмена → чистка)\n\n'
                   '/bonus — правила бонусной программы (клиентская команда)\n\n'
                   '/fbtest — тест цепочки отзыва: настоящая отправка в твой чат\n\n'
                   '/paytest — тест уведомления об оплате: настоящий формат, в твой чат\n\n'
                   'Ответ клиенту: напиши обычным текстом в этом чате — уйдёт в его открытый чат поддержки.\n\n'
                   'Если бот сломается — здесь появится «🚨 Сбой бота» с деталями.')


@dp.message(F.chat.id == SUPPORT_CHAT_ID)
async def h_support_reply(m: Message):
    """Ответ поддержки: обычное сообщение из чата поддержки пересылаем клиенту.

    Стоит до h_ticket_chat: перехватывает тексты поддержки раньше клиентского хендлера.
    """
    text = (m.text or '').strip()
    if not text:
        await m.answer('🛟 Переслать клиенту можно только текстом.')
        return
    if text.startswith('/'):
        return
    rows = await tickets_rows()
    cid = None
    label = ''
    if rows is not None:
        open_t = open_tickets_sorted(rows)
        if open_t:
            t2 = open_t[-1]
            cid = t2.get('client_id')
            label = '№%d' % ticket_num(t2)
            if len(open_t) > 1:
                await m.answer('🛟 Открытых чатов несколько — отвечаю последнему активному (%s). Список: /tickets' % label)
            t2['updated_at'] = bc.now_ds()
            try:
                await sb_upsert_one('support_tickets', t2)
            except Exception as e:
                log.warning('не удалось обновить тикет: %s', e)
    if cid is None:
        cid = SUPPORT_LAST.get('client')
    if not cid:
        await m.answer('🛟 Активных чатов сейчас нет — сообщение не переслано.')
        return
    await bot.send_message(cid, '🛟 Ответ поддержки:\n%s' % text, parse_mode=None)
    SUPPORT_LAST['client'] = cid
    SUPPORT_LAST['time'] = time.time()
    await m.answer('✅ Ответ отправлен клиенту%s.' % ((' (%s)' % label) if label else ''))


@dp.message()
async def h_ticket_chat(m: Message):
    """Пока у клиента открыт чат поддержки, его обычный текст уходит в поддержку."""
    if m.chat.id == SUPPORT_CHAT_ID:
        return
    text = (m.text or '').strip()
    if not text or text.startswith('/'):
        return
    t = await get_open_ticket(m.chat.id)
    if not t:
        return
    SUPPORT_LAST['client'] = m.chat.id
    SUPPORT_LAST['time'] = time.time()
    cl = find_client_by_tg(m.chat.id)
    body = ('🛟 Чат №%d · клиент пишет\nИмя: %s\nTelegram: id %s\n\n%s'
            % (ticket_num(t), he((cl or {}).get('name') or 'клиент'), m.chat.id, he(text)))
    if SUPPORT_CHAT_ID:
        try:
            await bot.send_message(SUPPORT_CHAT_ID, body)
        except Exception as e:
            log.warning('не удалось переслать в поддержку: %s', e)
            await notify_fail('support', e)
            await send_admin(body + '\n(дубль: поддержка недоступна)')
    else:
        await send_admin(body + '\n(поддержка не настроена — запрос пойдёт админу)')
    await m.answer('🛟 Передано поддержке (чат №%d).' % ticket_num(t))


# ---------------- самопинг (Patch v1.1.8) ----------------


KEEPALIVE_INTERVAL = 600  # секунды между самопингом


async def keep_alive_loop(interval: float = KEEPALIVE_INTERVAL):
    """Раз в interval секунд дёргает собственный URL, чтобы Render Free не усыплял сервис.
    Важно: если инстанс уже уснул, спящий процесс себя пинговать не может — это
    страховка, а не замена внешнего пингера (cron-job.org / UptimeRobot)."""
    url = (os.environ.get('RENDER_EXTERNAL_URL') or os.environ.get('SERVICE_URL') or '').rstrip('/')
    if not url:
        log.info('самопинг выключен: RENDER_EXTERNAL_URL/SERVICE_URL не заданы (не на Render?)')
        return
    while True:
        try:
            async with HTTP.get(url + '/', headers={'X-Kultura-Ping': 'self'}) as resp:
                log.info('самопинг: %s -> %s', url, resp.status)
        except Exception as e:
            log.warning('самопинг не прошёл: %r', e)
        await asyncio.sleep(interval)


# ---------------- запуск ----------------


async def setup_commands():
    """П.10: меню команд Telegram (подсказки при вводе «/»)."""
    # П.10-докрутка 14.12: обычным клиентам в меню только /start; /id — только админу и поддержке.
    common = [BotCommand(command='start', description='Открыть меню')]
    admin = [
        BotCommand(command='start', description='Открыть меню'),
        BotCommand(command='id', description='Показать ID чата'),
        BotCommand(command='diag', description='Диагностика бота и базы'),
        BotCommand(command='selftest', description='Самопроверка всех цепочек'),
        BotCommand(command='backup', description='Бэкап в чат и на Диск'),
        BotCommand(command='check', description='Проверка записей на сегодня'),
        BotCommand(command='done', description='Закрыть чат поддержки №N'),
        BotCommand(command='close', description='Закрыть чат поддержки №N'),
        BotCommand(command='tickets', description='Открытые чаты поддержки'),
        BotCommand(command='helpsup', description='Справка команд поддержки'),
        BotCommand(command='manual', description='Ручные проверки по шагам'),
        BotCommand(command='remindnow', description='Напоминания: предпросмотр'),
        BotCommand(command='testfail', description='Тест «Сбой бота»'),
        BotCommand(command='fbtest', description='Тест отзыва (в твой чат)'),
        BotCommand(command='paytest', description='Тест оплаты (в твой чат)'),
        BotCommand(command='mtest', description='Живой E2E мини-аппа'),
    ]
    try:
        await bot.set_my_commands(common)
        if ADMIN_CHAT_ID:
            await bot.set_my_commands(admin, scope=BotCommandScopeChat(chat_id=ADMIN_CHAT_ID))
        if SUPPORT_CHAT_ID and SUPPORT_CHAT_ID != ADMIN_CHAT_ID:
            await bot.set_my_commands(admin, scope=BotCommandScopeChat(chat_id=SUPPORT_CHAT_ID))
    except Exception as e:
        log.warning('не удалось установить меню команд: %s', e)
    # П.2-фикс 20.12: меню-кнопка бота (кнопка «☰» рядом с полем ввода) открывает
    # мини-апп с initData. Клавиатурные web_app кнопки initData НЕ передают.
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
            text='🌐 Запись', web_app=WebAppInfo(url=MINIAPP_URL)))
        log.info('меню-кнопка бота установлена на мини-апп')
    except Exception as e:
        log.warning('не удалось установить меню-кнопку: %s', e)


async def main():
    global HTTP, bot, TASKS
    if not BOT_TOKEN or not KULTURA_KEY:
        log.error('Нет BOT_TOKEN или KULTURA_KEY — задай их в переменных окружения.')
        return
    HTTP = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode='HTML'))
    await setup_commands()
    try:
        await refresh()
    except Exception as e:
        log.warning('стартовая загрузка не удалась: %s', e)
        await notify_fail('startup', e)
    await start_http()
    TASKS = {
        'backup': asyncio.create_task(backup_loop()),
        'reminders': asyncio.create_task(reminders_loop()),
        'invites': asyncio.create_task(invites_loop()),
        'watch': asyncio.create_task(appts_watch_loop()),
        'autodone': asyncio.create_task(auto_done_loop()),
        'keepalive': asyncio.create_task(keep_alive_loop()),
        'pingwatch': asyncio.create_task(ping_watch_loop()),
        'selftest': asyncio.create_task(selftest_loop()),
    }
    try:
        uname = (await bot.get_me()).username
        log.info('бот запущен: @%s', uname)
        await log_event('bot', 'bot_start', 'бот запущен @' + uname)
        if SUPPORT_CHAT_ID and SUPPORT_CHAT_ID == ADMIN_CHAT_ID:
            sup_note = 'настроена, но совпадает с админом — проверь SUPPORT_CHAT_ID'
        elif SUPPORT_CHAT_ID:
            sup_note = 'настроена'
        else:
            sup_note = 'НЕ настроена (запросы пойдут сюда)'
        start_msg = ('🟢 Бот запущен · @%s · Patch v1.1.8\nПоддержка: %s · Дозор записей: активен'
                     % (uname, sup_note))
        await send_admin(start_msg)
        if SUPPORT_CHAT_ID and SUPPORT_CHAT_ID != ADMIN_CHAT_ID:
            await send_support(start_msg)
    except Exception as e:
        log.warning('стартовое уведомление не отправлено: %s', e)
    await dp.start_polling(bot)


if __name__ == '__main__':
    asyncio.run(main())
