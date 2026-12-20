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
    """Критический сбой: уведомление админу и в поддержку. force=True — ручная проверка без кулдауна."""
    if not force and not alert_due('%s:%s' % (source, type(err).__name__)):
        return
    txt = '🚨 Сбой бота [%s]: %s: %s' % (source, type(err).__name__, err)
    await log_event('bot', 'fail', txt)
    await send_admin(txt)
    await send_support(txt)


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


def main_menu():
    # П.6: постоянное меню — кнопки всегда видны внизу чата и не сворачиваются.
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text='✨ Записаться')],
        [KeyboardButton(text='🗓 Мои записи')],
        [KeyboardButton(text='👤 Мой профиль'), KeyboardButton(text='🛟 Техподдержка')],
        [KeyboardButton(text='🌐 Запись в мини-аппе', web_app=WebAppInfo(url=MINIAPP_URL))],
    ], resize_keyboard=True, is_persistent=True,
       input_field_placeholder='Выберите действие 👇')


def contact_kb():
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text='📱 Поделиться контактом', request_contact=True)],
        [KeyboardButton(text='✍️ Ввести вручную')],
    ], resize_keyboard=True, one_time_keyboard=True)


CAT_EMOJI = {'brows': '🪶', 'lashes': '✨', 'men': '💈', '': '✦'}
CAT_INV_DAYS = {'brows': 30, 'lashes': 60, 'men': 30}
CAT_INV_TEXT = {'brows': 'брови', 'lashes': 'ресницы', 'men': 'уход для мужчин'}


async def show_cats(chat):
    cats = cats_present()
    rows = []
    if len(cats) > 1:
        for c in cats:
            label = bc.CAT_LABELS.get(c, c) or 'Разное'
            rows.append([InlineKeyboardButton(text='%s %s' % (CAT_EMOJI.get(c, '✦'), label), callback_data='cat:' + cat_code(c))])
    else:
        await show_services(chat, cats[0] if cats else '')
        return
    rows.append([InlineKeyboardButton(text='↩ В меню', callback_data='home')])
    await bot.send_message(chat, 'Что будем делать? ✨', reply_markup=kb(rows))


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


async def show_services(chat, cat):
    main, subs = group_services(cat)
    label = bc.CAT_LABELS.get(cat, cat) or 'Разное'
    rows = []
    for s in main:
        rows.append([InlineKeyboardButton(
            text='%s · %s' % (s.get('name') or 'Без названия', bc.fmt_price(s)),
            callback_data='svc:%s' % s['id'])])
    for idx, (sub, items) in enumerate(subs.items()):
        rows.append([InlineKeyboardButton(
            text='📂 %s (%d)' % (sub, len(items)),
            callback_data='sub:%s:%d' % (cat_code(cat), idx))])
    if not rows:
        rows.append([InlineKeyboardButton(text='(услуг пока нет)', callback_data='home')])
    rows.append([InlineKeyboardButton(text='↩ В меню', callback_data='home')])
    await bot.send_message(chat, '%s %s — выбираем услугу ✨' % (CAT_EMOJI.get(cat, '✦'), label), reply_markup=kb(rows))
    PENDING.setdefault(chat, {})['back'] = 'cat:%s' % cat_code(cat)


async def show_sub(chat, cat, idx):
    main, subs = group_services(cat)
    keys = list(subs.keys())
    if idx < 0 or idx >= len(keys):
        await show_services(chat, cat)
        return
    sub = keys[idx]
    label = bc.CAT_LABELS.get(cat, cat) or 'Разное'
    rows = []
    for s in subs[sub]:
        rows.append([InlineKeyboardButton(
            text='%s · %s' % (s.get('name') or 'Без названия', bc.fmt_price(s)),
            callback_data='svc:%s' % s['id'])])
    rows.append([InlineKeyboardButton(text='⬅ %s' % label, callback_data='cat:' + cat_code(cat)),
                 InlineKeyboardButton(text='↩ В меню', callback_data='home')])
    await bot.send_message(chat, '%s %s · %s ✨' % (CAT_EMOJI.get(cat, '✦'), label, sub), reply_markup=kb(rows))
    PENDING.setdefault(chat, {})['back'] = 'sub:%s:%d' % (cat_code(cat), idx)


async def show_days(chat):
    st = STATE['settings']
    days = bc.working_days(st, 14)
    rows = []
    for i in range(0, len(days), 3):
        rows.append([InlineKeyboardButton(text=bc.fmt_day(ds), callback_data='day:' + ds) for ds in days[i:i + 3]])
    if not rows:
        await bot.send_message(chat, 'На ближайшие две недели свободных рабочих дней нет.')
        return
    rows.append([InlineKeyboardButton(text='⬅ Назад', callback_data='backcat'),
                 InlineKeyboardButton(text='✕ Отмена', callback_data='home')])
    await bot.send_message(chat, 'Когда удобно? 📅', reply_markup=kb(rows))


async def show_slots(chat, ds):
    await refresh()
    p = PENDING.get(chat, {})
    svc = find_service(p.get('serviceId'))
    if not svc:
        await show_cats(chat)
        return
    dur = int(svc.get('dur') or 30)
    st = STATE['settings']
    slots = bc.slots_for_day(st, ds, STATE['appointments'], dur)
    if ds == bc.now_ds():
        nm = bc.now_min()
        slots = [(t, q) for (t, q) in slots if bc.to_min(t) >= nm]
    if not slots:
        await bot.send_message(chat, 'На %s свободных окон не осталось — посмотрите другой день ✨' % bc.fmt_day(ds))
        await show_days(chat)
        return
    rows = []
    for i in range(0, len(slots), 4):
        rows.append([InlineKeyboardButton(
            text=t if not q else '%s · -%d%%' % (t, q),
            callback_data='time:%s:%s' % (ds, t)) for (t, q) in slots[i:i + 4]])
    rows.append([InlineKeyboardButton(text='⬅ Другой день', callback_data='backday'),
                 InlineKeyboardButton(text='✕ Отмена', callback_data='home')])
    await bot.send_message(chat, '📅 %s — свободные окна:' % bc.fmt_day(ds), reply_markup=kb(rows))


async def show_summary(chat):
    p = PENDING.get(chat, {})
    svc = find_service(p.get('serviceId'))
    if not svc:
        await show_cats(chat)
        return
    t = p['time']
    pct = bc.quiet_pct(STATE['settings'], bc.to_min(t))
    base = int(svc.get('price') or 0)
    price = bc.price_with_quiet(base, pct)
    cl = find_client_by_tg(chat)
    bday_pct = 0
    if cl and cl.get('bday') and bc.bday_window_ok(cl['bday'], p['date']):
        bday_pct = 10
        price = bc.price_with_quiet(price, bday_pct)
    promo_pct = int(p.get('promo_pct') or 0)
    if promo_pct:
        price = bc.price_with_quiet(price, promo_pct)
    lines = ['✨ Проверьте детали:\n\n<b>%s</b>' % (svc.get('name') or ''),
             '📅 %s · ⏰ %s' % (bc.fmt_day(p['date']), t),
             '⏳ %d мин · 💰 %s' % (svc.get('dur') or 30, bc.fmt_money(price))]
    if pct:
        lines[-1] += ' (тихие часы, −%d%%)' % pct
    if bday_pct:
        lines[-1] += ' · 🎂 скидка ДР, −%d%%' % bday_pct
    if promo_pct:
        lines[-1] += ' · 🎟 промокод %s, −%d%%' % (p.get('promo') or '', promo_pct)
    st = STATE['settings']
    rate = int(st.get('bonusRate') or 0) if st.get('bonusOn') else 0
    if rate > 0 and price > 0:
        exp2 = int(st.get('bonusExpireDays') or 0)
        lines.append('✨ Вернётся бонусами: %s (+%d%%)' % (bc.fmt_money(price * rate // 100), rate)
                     + (', сгорают через %s' % exp_human(exp2) if exp2 > 0 else ''))
    lines.append('👤 %s' % (cl.get('name') if cl else p.get('name', '')))
    lines.append('📞 %s' % (cl.get('phone') if cl else p.get('phone', '')))
    rows = [
        [InlineKeyboardButton(text='✅ Записаться', callback_data='go')],
        [InlineKeyboardButton(text='⬅ Изменить время', callback_data='backday')],
        [InlineKeyboardButton(text='🎟 Изменить промокод' if p.get('promo') else '🎟 Промокод',
                              callback_data='promo')],
        [InlineKeyboardButton(text='✕ Отмена', callback_data='home')],
    ]
    await bot.send_message(chat, '\n'.join(lines), reply_markup=kb(rows))


async def do_create(chat):
    p = PENDING.get(chat)
    if not p:
        await show_cats(chat)
        return
    await refresh()
    svc = find_service(p['serviceId'])
    if not svc:
        PENDING.pop(chat, None)
        await bot.send_message(chat, 'Услуга не найдена. Начнём заново:', reply_markup=main_menu())
        return
    t_min = bc.to_min(p['time'])
    dur = int(svc.get('dur') or 30)
    if not bc.slot_free(STATE['settings'], p['date'], t_min, dur, STATE['appointments']):
        await bot.send_message(chat, 'Увы, это время только что заняли. Выберите другое:')
        await show_slots(chat, p['date'])
        return
    pct = bc.quiet_pct(STATE['settings'], t_min)
    price = bc.price_with_quiet(int(svc.get('price') or 0), pct)
    cl = find_client_by_tg(chat)
    bday_pct = 0
    if cl and cl.get('bday') and bc.bday_window_ok(cl['bday'], p['date']):
        bday_pct = 10
        price = bc.price_with_quiet(price, bday_pct)
    promo_pct = int(p.get('promo_pct') or 0)
    promo = p.get('promo') if promo_pct else ''
    if promo_pct:
        price = bc.price_with_quiet(price, promo_pct)
    notes = []
    if bday_pct:
        notes.append('🎂 скидка ДР −10%')
    if promo:
        notes.append('🎟 промокод %s' % promo)
    note = ' · '.join(notes)
    if cl is None:
        cl2 = find_client_by_phone(p.get('phone') or '')
        if cl2 is not None and not cl2.get('bl'):
            cl = cl2
            cl['tg'] = chat
            await sb_upsert_one('clients', cl)
        else:
            cl = {'id': uid(), 'name': p.get('name', ''), 'phone': p.get('phone', ''), 'note': '', 'tg': chat}
            await sb_upsert_one('clients', cl)
            STATE['clients'].append(cl)
    appt = {
        'id': uid(), 'date': p['date'], 'start': p['time'], 'dur': dur,
        'serviceId': svc['id'], 'price': price, 'status': 'new', 'note': note,
        'clientId': cl['id'], 'bonusEarned': 0, 'bonusSpent': 0,
        'source': 'bot', 'tg': chat, 'remind2h': False, 'notified': True,
    }
    await sb_upsert_one('appointments', appt)
    await log_event('bot', 'appt_create', 'новая запись: %s — %s %s %s' % ((cl or {}).get('name') or '?', (svc or {}).get('name') or '?', appt.get('date'), appt.get('start')))
    BK['since'] += 1
    if YADISK_TOKEN and BK['since'] >= BACKUP_EVERY_N and time.time() - BK['last'] > BACKUP_GAP:
        BK['since'] = 0
        try:
            asyncio.create_task(do_backup(manual=False, trigger='records'))
        except Exception:
            pass
    STATE['appointments'].append(appt)
    KNOWN_APPTS.add(appt['id'])
    KNOWN_STATUS[appt['id']] = 'new'
    PENDING.pop(chat, None)
    st2 = STATE['settings']
    rate2 = int(st2.get('bonusRate') or 0) if st2.get('bonusOn') else 0
    exp2 = int(st2.get('bonusExpireDays') or 0)
    bline = ''
    if rate2 > 0 and price > 0:
        bline = ('\n\n✨ За этот визит вернётся %s бонусами (%d%%). '
                 'Бонусы %s — подробная справка: /bonus'
                 % (bc.fmt_money(price * rate2 // 100), rate2,
                    ('действуют %s и затем сгорают' % exp_human(exp2)) if exp2 > 0 else 'не сгорают'))
    msg = ('✨ Готово! Запись создана:\n\n'
           '<b>%s</b> · %s\n'
           '📅 %s · ⏰ %s%s\n\n'
           'Подтвердите, что время Вам подходит 👇'
           % (svc.get('name') or '', bc.fmt_money(price), bc.fmt_day(appt['date']), appt['start'], bline))
    await bot.send_message(chat, msg, reply_markup=kb([
        [InlineKeyboardButton(text='✅ Подтверждаю', callback_data='ok:' + appt['id'])],
        [InlineKeyboardButton(text='🚫 Не смогу', callback_data='no:' + appt['id'])],
    ]))
    extra = ''
    if bday_pct:
        extra += ' · 🎂 скидка ДР'
    if promo:
        extra += ' · 🎟 промокод %s' % promo
    await send_admin('Новая запись (бот): %s, %s — %s, %s %s, %s%s'
                     % (cl.get('name') or '?', cl.get('phone') or '?', svc.get('name') or '?',
                        bc.fmt_day(appt['date']), appt['start'], bc.fmt_money(price), extra))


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
                         % (appt.get('date'), appt.get('start'), (svc or {}).get('name') or '',
                            ' · 💸 бонусы вернутся клиенту' if (appt.get('bonusSpent') or 0) > 0 else ''))


# ---------------- FSM ----------------
class Book(StatesGroup):
    contact = State()
    name = State()
    phone = State()
    bday = State()
    promo = State()
    tech = State()
    spend = State()
    fbreason = State()
    payamount = State()


def header_photo_bytes():
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'header.jpg'), 'rb') as f:
            return f.read()
    except OSError:
        return None


START_CAPTION = ('❓ Что умеет этот бот?\n'
                 'Этот бот поможет вам самостоятельно записаться на услуги!\n\n'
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
    await m.answer('Здравствуйте! ✨ Бот онлайн-записи «КУЛЬТУРА by Alexandrova».\n\n'
                   'Выберите услугу, день и время — всё займёт пару тапов.',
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


async def show_profile(chat):
    cl = find_client_by_tg(chat)
    if not cl:
        await bot.send_message(chat, 'Профиля пока нет — запишитесь на услугу, и он появится автоматически ✨',
                               reply_markup=main_menu())
        return
    bs = bc.bonus_state(STATE['appointments'], STATE['settings'], cl)
    bday = cl.get('bday') or ''
    lines = ['👤 Ваш профиль\n',
             'Имя: %s' % (cl.get('name') or '—'),
             '📞 %s' % (cl.get('phone') or '—')]
    if bday:
        lines.append('🎂 Дата рождения: %s' % bc.bday_iso_to_ddmmyyyy(bday))
    lines.append('✨ Бонусы: %s' % bc.fmt_money(max(bs['bal'], 0)))
    if bs['exp_sum'] > 0 and bs['exp_date']:
        lines.append('⌛️ Сгорит %s до %s' % (bc.fmt_money(bs['exp_sum']), bc.fmt_day(bs['exp_date'])))
    rows = [
        [InlineKeyboardButton(text='🎂 ' + ('Изменить дату рождения' if bday else 'Добавить дату рождения'),
                              callback_data='bday')],
        [InlineKeyboardButton(text='📱 Обновить телефон', callback_data='uph')],
        [InlineKeyboardButton(text='✨ Записаться', callback_data='book')],
        [InlineKeyboardButton(text='↩ В меню', callback_data='home')],
    ]
    text = '\n'.join(lines)
    if not bday:
        text += '\n\n🎂 Укажите дату рождения — в Ваш день рождения скидка 10% ✨'
    await bot.send_message(chat, text, reply_markup=kb(rows))


async def act_me(chat_id):
    """П.6: общий «Мой профиль» — для inline-кнопки и для постоянного меню."""
    await refresh()
    await show_profile(chat_id)


@dp.callback_query(F.data == 'me')
async def cb_me(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await act_me(c.from_user.id)


@dp.callback_query(F.data == 'uph')
async def cb_uph(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.clear()
    await c.message.answer('Нажмите кнопку ниже — Telegram пришлёт Ваш контакт одним тапом,\n'
                           'и я сохраню номер телефона в Вашем профиле 👇',
                           reply_markup=contact_kb())


@dp.callback_query(F.data == 'bday')
async def cb_bday(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(Book.bday)
    await c.message.answer('Введите дату рождения в формате ДД.ММ.ГГГГ\n(например, 12.05.1990):')


@dp.message(Book.bday)
async def h_bday(m: Message, state: FSMContext):
    if await menu_action(m, state):
        return
    s = (m.text or '').strip()
    mt = re.match(r'^(\d{1,2})[.\-/ ](\d{1,2})[.\-/ ](\d{4})$', s)
    iso = ''
    if mt:
        dd, mm, yy = int(mt.group(1)), int(mt.group(2)), int(mt.group(3))
        try:
            datetime(yy, mm, dd)
            iso = '%04d-%02d-%02d' % (yy, mm, dd)
        except ValueError:
            iso = ''
    if not iso:
        await m.answer('Не похоже на дату. Формат: ДД.ММ.ГГГГ, например 12.05.1990')
        return
    cl = find_client_by_tg(m.chat.id)
    if not cl:
        await state.clear()
        await m.answer('Профиля пока нет — запишитесь на услугу, и он появится.', reply_markup=main_menu())
        return
    cl['bday'] = iso
    await sb_upsert_one('clients', cl)
    await state.clear()
    await m.answer('Готово! 🎂 Дата рождения сохранена. В Ваш день рождения — скидка 10% ✨')
    await show_profile(m.chat.id)


async def act_book(chat_id, state: FSMContext):
    """П.6: общая логика «Записаться» — для inline-кнопки и для постоянного меню."""
    await state.clear()
    PENDING.pop(chat_id, None)
    cl = find_client_by_tg(chat_id)
    if cl is not None and cl.get('bl'):
        await bot.send_message(chat_id, 'Онлайн-запись для Вас закрыта. Напишите администратору — всё решим.')
        return
    if cl is None:
        await state.set_state(Book.contact)
        await bot.send_message(chat_id, 'Для записи нужны имя и телефон — поделитесь контактом одним тапом 👇',
                               reply_markup=contact_kb())
        return
    await show_cats(chat_id)


@dp.callback_query(F.data == 'book')
async def cb_book(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await act_book(c.from_user.id, state)


@dp.message(Book.contact)
async def h_contact(m: Message, state: FSMContext):
    if m.text and await menu_action(m, state):
        return
    if m.contact and m.contact.phone_number:
        ph = bc.norm_phone(m.contact.phone_number)
        if not ph:
            await m.answer('Не похоже на телефон. Введите номер вручную, например: 8 985 011-93-96')
            await state.set_state(Book.phone)
            return
        name = (m.contact.first_name or m.from_user.first_name or '').strip()[:60]
        cl2 = find_client_by_phone(ph)
        if cl2 is not None and not cl2.get('bl'):
            cl2['tg'] = m.chat.id
            await sb_upsert_one('clients', cl2)
            await state.clear()
            await m.answer('Рады видеть Вас снова, %s! Выберите услугу.' % (cl2.get('name') or ''),
                       reply_markup=main_menu())
            await show_cats(m.chat.id)
            return
        PENDING[m.chat.id] = {'name': name, 'phone': ph}
        await state.clear()
        await m.answer('Спасибо, %s! Теперь выберите услугу.' % (name or 'гость'),
                       reply_markup=main_menu())
        await show_cats(m.chat.id)
        return
    text = (m.text or '').strip()
    if text and text != '✍️ Ввести вручную':
        await state.set_state(Book.name)
        await h_name(m, state)
        return
    await state.set_state(Book.name)
    await m.answer('Как Вас зовут? ✨', reply_markup=ReplyKeyboardRemove())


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
    name = (ct.first_name or m.from_user.first_name or '').strip()[:60]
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
        await show_profile(m.chat.id)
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
    await show_profile(m.chat.id)


@dp.message(Book.name)
async def h_name(m: Message, state: FSMContext):
    if await menu_action(m, state):
        return
    name = (m.text or '').strip()[:60]
    if not name:
        await m.answer('Напишите имя текстом 🙂')
        return
    PENDING[m.chat.id] = {'name': name}
    await state.set_state(Book.phone)
    await m.answer('Приятно познакомиться, %s! Телефон для связи (в любом формате):' % name,
                   reply_markup=ReplyKeyboardRemove())


@dp.message(Book.phone)
async def h_phone(m: Message, state: FSMContext):
    if await menu_action(m, state):
        return
    ph = bc.norm_phone(m.text or '')
    if not ph:
        await m.answer('Не похоже на телефон. Попробуйте ещё раз, например: 8 985 011-93-96')
        return
    PENDING.setdefault(m.chat.id, {})['phone'] = ph
    await state.clear()
    await m.answer('Спасибо! Теперь выберите услугу.', reply_markup=main_menu())
    await show_cats(m.chat.id)


@dp.message(Book.promo)
async def h_promo(m: Message, state: FSMContext):
    if await menu_action(m, state):
        return
    code = (m.text or '').strip().upper()
    await state.clear()
    p = PENDING.get(m.chat.id) or {}
    if not p.get('serviceId'):
        await m.answer('Промокод вводится при записи: выберите услугу и до «Записаться» нажмите «🎟 Промокод».',
                       reply_markup=main_menu())
        return
    ok, pct = bc.check_promo(code, STATE['settings'])
    if ok:
        p['promo'] = code
        p['promo_pct'] = pct
        await m.answer('🎟 Промокод применён: −%d%%' % pct, reply_markup=main_menu())
    else:
        await m.answer('Такого промокода нет ✨ Проверьте написание — возможно, акция ещё не началась.',
                       reply_markup=main_menu())
    await show_summary(m.chat.id)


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
    Вызывается и из обычных хендлеров, и из FSM-вводов, чтобы кнопка меню
    никогда не попадала в поле ввода (имя, телефон и т.д.)."""
    t = (m.text or '').strip()
    if t == '✨ Записаться':
        await act_book(m.chat.id, state)
        return True
    if t == '🗓 Мои записи':
        await state.clear()
        await act_mine(m.chat.id)
        return True
    if t == '👤 Мой профиль':
        await state.clear()
        await act_me(m.chat.id)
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
            % (head, (cl or {}).get('name') or m.from_user.full_name, (cl or {}).get('phone') or '—',
               uname, m.chat.id, text))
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


@dp.callback_query(F.data.startswith('cat:'))
async def cb_cat(c: CallbackQuery):
    await c.answer()
    await show_services(c.message.chat.id, cat_by_code(c.data.split(':', 1)[1]))


@dp.callback_query(F.data == 'backcat')
async def cb_backcat(c: CallbackQuery):
    await c.answer()
    PENDING.get(c.from_user.id, {}).pop('serviceId', None)
    back = PENDING.get(c.from_user.id, {}).get('back') or ''
    if back.startswith('sub:'):
        _, code, idx = back.split(':', 2)
        await show_sub(c.message.chat.id, cat_by_code(code), int(idx))
    elif back.startswith('cat:'):
        await show_services(c.message.chat.id, cat_by_code(back.split(':', 1)[1]))
    else:
        await show_cats(c.message.chat.id)


@dp.callback_query(F.data.startswith('sub:'))
async def cb_sub(c: CallbackQuery):
    await c.answer()
    _, code, idx = c.data.split(':', 2)
    await show_sub(c.message.chat.id, cat_by_code(code), int(idx))


@dp.callback_query(F.data == 'backday')
async def cb_backday(c: CallbackQuery):
    await c.answer()
    PENDING.get(c.from_user.id, {}).pop('date', None)
    await show_days(c.message.chat.id)


@dp.callback_query(F.data == 'promo')
async def cb_promo(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(Book.promo)
    await c.message.answer('🎟 Напишите промокод одним сообщением:', reply_markup=ReplyKeyboardRemove())


@dp.callback_query(F.data.startswith('svc:'))
async def cb_svc(c: CallbackQuery):
    await c.answer()
    sid = c.data.split(':', 1)[1]
    svc = find_service(sid)
    if not svc:
        await c.message.answer('Услуга не найдена.')
        return
    PENDING.setdefault(c.from_user.id, {})['serviceId'] = sid
    cap = '%s · %s · %d мин' % (svc.get('name') or '', bc.fmt_price(svc), svc.get('dur') or 30)
    img = photo_bytes(svc.get('photo'))
    if img:
        await c.message.answer_photo(photo=BufferedInputFile(img, filename='svc.jpg'), caption=cap)
    else:
        await c.message.answer(cap)
    await show_days(c.message.chat.id)


@dp.callback_query(F.data.startswith('day:'))
async def cb_day(c: CallbackQuery):
    await c.answer()
    ds = c.data.split(':', 1)[1]
    PENDING.setdefault(c.from_user.id, {})['date'] = ds
    await show_slots(c.message.chat.id, ds)


@dp.callback_query(F.data.startswith('time:'))
async def cb_time(c: CallbackQuery):
    await c.answer()
    _, ds, tt = c.data.split(':', 2)
    PENDING.setdefault(c.from_user.id, {}).update({'date': ds, 'time': tt})
    await show_summary(c.message.chat.id)


@dp.callback_query(F.data == 'go')
async def cb_go(c: CallbackQuery):
    await c.answer()
    try:
        await do_create(c.from_user.id)
    except Exception as e:
        log.warning('ошибка создания записи: %s', e)
        await notify_fail('booking', e)
        await c.message.answer('⛔ Не получилось оформить запись. Попробуйте ещё раз через пару минут.',
                               reply_markup=main_menu())


def bonus_max_pct():
    """Доля цены, которую можно закрыть бонусами за визит, % — из настройки
    «максимум списания» (bonusMaxPct); нет настройки — 15%. Настройка не может поднять лимит выше 15%."""
    raw = (STATE.get('settings') or {}).get('bonusMaxPct')
    return 15 if raw is None else min(15, max(0, int(raw)))


def bonus_max_spend(price, bal):
    """Максимум списания бонусов за визит: не больше баланса,
    не больше цены и не больше лимита из настройки (дефолт 15%)."""
    price = int(price or 0)
    return max(0, min(int(bal or 0), price, price * bonus_max_pct() // 100))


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


@dp.callback_query(F.data.startswith('ok:'))
async def cb_ok(c: CallbackQuery):
    await c.answer()
    appt_id = c.data.split(':', 1)[1]
    await set_status(c, appt_id, 'confirmed', 'подтверждена')
    appt = next((a for a in STATE['appointments'] if a.get('id') == appt_id), None)
    if not appt or appt.get('status') != 'confirmed':
        return
    if (appt.get('bonusSpent') or 0) > 0:
        return
    price = int(appt.get('price') or 0)
    if price <= 0:
        return
    cl = next((x for x in STATE['clients'] if x.get('id') == appt.get('clientId')), None)
    if not cl or not cl.get('tg'):
        return
    bal = bc.bonus_state(STATE['appointments'], STATE['settings'], cl)['bal']
    if bal <= 0:
        return
    ms = bonus_max_spend(price, bal)
    if ms <= 0:
        return
    await c.message.answer('💸 У Вас бонусы: %s. Запись стоит %s.\nБонусами можно закрыть до %d%% стоимости — не больше %s.\nСписать бонусы с этой записи?'
                           % (bc.fmt_money(bal), bc.fmt_money(price), bonus_max_pct(), bc.fmt_money(ms)),
                           reply_markup=kb([
                               [InlineKeyboardButton(text='💸 Списать %s' % bc.fmt_money(ms), callback_data='sp:' + appt_id)],
                               [InlineKeyboardButton(text='✍️ Указать сумму', callback_data='spq:' + appt_id)],
                               [InlineKeyboardButton(text='❌ Без списания', callback_data='spn:' + appt_id)],
                           ]))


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
    who = '%s, %s — %s, %s' % ((cl or {}).get('name') or '?', (svc or {}).get('name') or '?',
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
    """П.3-докрутка: настоящая отправка цепочки отзыва, но весь поток — в чат поддержки.
    Данные тестовые, базу не трогаем; тексты и кнопки — как в настоящей цепочке."""
    if m.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        return
    to = SUPPORT_CHAT_ID or m.chat.id
    txt = ('🧪 Тест цепочки отзыва (данные тестовые):\n\n'
           + FB_Q_TXT % ('Тест-клиент', 'Оформление бровей', bc.now_ds(), '17:00'))
    try:
        await bot.send_message(to, txt,
                               reply_markup=kb([[InlineKeyboardButton(text='📨 Отправить отзыв', callback_data='tbr:yes'),
                                                 InlineKeyboardButton(text='🚫 Не отправлять', callback_data='tbr:no')]]))
        await log_event('bot', 'fbtest', 'запущен тест цепочки отзыва')
        if m.chat.id != to:
            await m.answer('🧪 Тест запущен — весь поток пришёл в чат поддержки.')
    except Exception as e:
        await m.answer('(тест) Не получилось отправить: %s' % e)


@dp.callback_query(F.data == 'tbr:yes')
async def cb_tbr_yes(c: CallbackQuery):
    """Тест: этап 2 — настоящий опрос, но в чат поддержки."""
    await c.answer()
    to = SUPPORT_CHAT_ID or c.from_user.id
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    try:
        await bot.send_message(to, FB_MSG_TXT,
                               reply_markup=kb([[InlineKeyboardButton(text='👍 Понравилось', callback_data='tb:good'),
                                                 InlineKeyboardButton(text='👎 Не очень', callback_data='tb:bad')]]))
        await bot.send_message(to, '(тест) В настоящем режиме этот опрос уходит клиенту, ответ сохранится в базе.')
        await log_event('bot', 'fbtest', 'этап 2: опрос доставлен в чат поддержки')
    except Exception as e:
        await bot.send_message(to, '(тест) Не получилось: %s' % e)


@dp.callback_query(F.data == 'tbr:no')
async def cb_tbr_no(c: CallbackQuery, state: FSMContext):
    """Тест: этап 2 — настоящий запрос причины, но в чат поддержки (причина не сохраняется)."""
    await c.answer()
    to = SUPPORT_CHAT_ID or c.from_user.id
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await state.set_state(Book.fbreason)
    FBREASON[c.from_user.id] = 'TEST'
    try:
        await bot.send_message(to, FB_DECLINE_TXT)
        await log_event('bot', 'fbtest', 'этап 2: запрос причины доставлен в чат поддержки')
    except Exception as e:
        await bot.send_message(to, '(тест) Не получилось: %s' % e)


@dp.callback_query(F.data == 'tb:good')
async def cb_tb_good(c: CallbackQuery):
    await _cb_tbr_fb(c, 'good')


@dp.callback_query(F.data == 'tb:bad')
async def cb_tb_bad(c: CallbackQuery):
    await _cb_tbr_fb(c, 'bad')


async def _cb_tbr_fb(c: CallbackQuery, val: str):
    """Тест: настоящий ответ на 👍/👎, но в чат поддержки."""
    await c.answer()
    to = SUPPORT_CHAT_ID or c.from_user.id
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await bot.send_message(to, (FB_THANK_GOOD if val == 'good' else FB_THANK_BAD)
                           + '\n(тест завершён — настоящая отправка работает)')


@dp.message(Command('paytest', ignore_case=True))
async def cmd_paytest(m: Message):
    """П.7-докрутка: настоящая отправка уведомления об оплате, но весь поток — в чат поддержки.
    Данные тестовые, базу не трогаем; формат — как в настоящем уведомлении."""
    if m.from_user.id not in (ADMIN_CHAT_ID, SUPPORT_CHAT_ID):
        return
    to = SUPPORT_CHAT_ID or m.chat.id
    a = {'id': 'TESTPAY', 'date': bc.now_ds(), 'start': '17:00',
         'payName': 'Тест-клиент', 'payService': 'Оформление бровей'}
    try:
        await payment_announce(a, ('paid', 'cash', 0, ''), ('paid', 'cash', 1000, ''), to)
        await payment_announce(a, ('paid', 'cash', 1000, ''), ('paid', 'cert', 0, 'частично сертификатом'), to)
        await payment_announce(a, ('paid', 'cash', 1000, ''), ('', '', 0, ''), to)
        await bot.send_message(to, '(тест) В настоящем режиме уведомления приходят, когда ты отмечаешь оплату у записи в панели — в течение минуты.')
        await log_event('bot', 'paytest', 'запущен тест цепочки оплаты')
        if m.chat.id != to:
            await m.answer('🧪 Тест запущен — весь поток пришёл в чат поддержки.')
    except Exception as e:
        await m.answer('(тест) Не получилось отправить: %s' % e)


async def do_spend(chat, appt_id, spend):
    """Списать бонусы с записи: уменьшает цену записи и пишет appt.bonusSpent."""
    appt = next((a for a in STATE['appointments'] if a.get('id') == appt_id), None)
    if not appt or appt.get('tg') != chat:
        await bot.send_message(chat, 'Запись не найдена.')
        return
    if appt.get('status') in ('canceled', 'noshow', 'done'):
        await bot.send_message(chat, 'Эту запись менять нельзя.')
        return
    price = int(appt.get('price') or 0)
    cl = next((x for x in STATE['clients'] if x.get('id') == appt.get('clientId')), None)
    bal = bc.bonus_state(STATE['appointments'], STATE['settings'], cl or {})['bal'] if cl else 0
    max_spend = bonus_max_spend(price, bal)
    if max_spend <= 0:
        await bot.send_message(chat, 'Бонусы уже списаны или закончились.')
        return
    spend = max(0, int(spend))
    if spend > max_spend:
        spend = max_spend
    old_price = price
    appt['bonusSpent'] = spend
    appt['price'] = price - spend
    try:
        await sb_upsert_one('appointments', appt)
        await log_event('bot', 'bonus_spend', 'списано бонусов %s: %s %s' % (spend, appt.get('date'), appt.get('start')))
    except Exception as e:
        appt['bonusSpent'] = None
        appt['price'] = old_price
        log.warning('не удалось сохранить списание: %s', e)
        await notify_fail('spend', e)
        await bot.send_message(chat, 'Не получилось списать бонусы. Попробуйте ещё раз.')
        return
    await bot.send_message(chat, '💸 Списано %s бонусами. К оплате: %s.'
                           % (bc.fmt_money(spend), bc.fmt_money(appt['price'])), reply_markup=main_menu())
    await send_admin('💸 Клиент %s списал %s бонусов: %s, %s %s — к оплате %s'
                     % ((cl or {}).get('name') or '?', bc.fmt_money(spend),
                        (find_service(appt.get('serviceId')) or {}).get('name') or '?',
                        bc.fmt_day(appt['date']), appt.get('start'), bc.fmt_money(appt['price'])))


@dp.callback_query(F.data.startswith('sp:'))
async def cb_spend(c: CallbackQuery):
    await c.answer()
    appt_id = c.data.split(':', 1)[1]
    appt = next((a for a in STATE['appointments'] if a.get('id') == appt_id), None)
    if not appt or appt.get('tg') != c.from_user.id:
        await c.answer('Запись не найдена', show_alert=True)
        return
    cl = next((x for x in STATE['clients'] if x.get('id') == appt.get('clientId')), None)
    bal = bc.bonus_state(STATE['appointments'], STATE['settings'], cl or {})['bal'] if cl else 0
    await do_spend(c.from_user.id, appt_id, bonus_max_spend(int(appt.get('price') or 0), bal))


@dp.callback_query(F.data.startswith('spq:'))
async def cb_spq(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(Book.spend)
    await state.update_data(spend_id=c.data.split(':', 1)[1])
    await c.message.answer('✍️ Напишите сумму списания одним числом (0 — без списания):')


@dp.callback_query(F.data.startswith('spn:'))
async def cb_spn(c: CallbackQuery):
    await c.answer()
    appt = next((a for a in STATE['appointments'] if a.get('id') == c.data.split(':', 1)[1]), None)
    if appt:
        await c.message.answer('Ок — оплата при визите: %s.' % bc.fmt_money(int(appt.get('price') or 0)))


@dp.message(Book.spend)
async def h_spend(m: Message, state: FSMContext):
    if await menu_action(m, state):
        return
    data = await state.get_data()
    appt_id = data.get('spend_id')
    appt = next((a for a in STATE['appointments'] if a.get('id') == appt_id), None)
    if not appt or appt.get('tg') != m.chat.id:
        await state.clear()
        await m.answer('Запись не найдена. Откройте «🗓 Мои записи» и подтвердите заново.',
                       reply_markup=main_menu())
        return
    try:
        s = int(str(m.text or '').strip().replace(' ', ''))
    except ValueError:
        await m.answer('Напишите сумму числом, например: 300')
        return
    if s < 0:
        await m.answer('Напишите положительное число или 0 — без списания.')
        return
    if s == 0:
        await state.clear()
        await m.answer('Ок — без списания. Оплата при визите: %s.' % bc.fmt_money(int(appt.get('price') or 0)),
                       reply_markup=main_menu())
        return
    cl = next((x for x in STATE['clients'] if x.get('id') == appt.get('clientId')), None)
    bal = bc.bonus_state(STATE['appointments'], STATE['settings'], cl or {})['bal'] if cl else 0
    ms = bonus_max_spend(int(appt.get('price') or 0), bal)
    if s > ms:
        await m.answer('Можно списать не больше %s — лимит %d%% стоимости записи.'
                       % (bc.fmt_money(ms), bonus_max_pct()))
        return
    await state.clear()
    await do_spend(m.chat.id, appt_id, s)


async def act_mine(chat):
    """П.6: общие «Мои записи» — для inline-кнопки и для постоянного меню."""
    await refresh()
    cl = find_client_by_tg(chat)
    rows_appts = [] if not cl else [a for a in STATE['appointments']
                                    if a.get('clientId') == cl['id'] and a.get('date') >= bc.now_ds()
                                    and a.get('status') in ('new', 'confirmed')]
    if not rows_appts:
        await bot.send_message(chat, 'Записей пока нет ✨ Запишитесь, когда будет удобно.',
                               reply_markup=main_menu())
        return
    rows_appts.sort(key=lambda a: (a['date'], a['start']))
    lines = []
    kbrows = []
    for a in rows_appts:
        svc = find_service(a.get('serviceId'))
        lines.append('%s · %s — %s (%s)' % (bc.fmt_day(a['date']), a['start'],
                                            (svc or {}).get('name') or '?', bc.STATUS_LABELS.get(a.get('status'), '')))
        kbrows.append([InlineKeyboardButton(text='✕ Отменить: %s, %s' % (bc.fmt_day(a['date']), a['start']),
                                            callback_data='rc:' + a['id'])])
    await bot.send_message(chat, '🗓 Ваши записи:\n\n' + '\n'.join(lines), reply_markup=kb(kbrows))


@dp.callback_query(F.data == 'mine')
async def cb_mine(c: CallbackQuery):
    await c.answer()
    await act_mine(c.from_user.id)


@dp.callback_query(F.data.startswith('rc:'))
async def cb_rc(c: CallbackQuery):
    await c.answer()
    aid = c.data.split(':', 1)[1]
    appt = next((a for a in STATE['appointments'] if a.get('id') == aid), None)
    if not appt or appt.get('tg') != c.from_user.id:
        await c.message.answer('Запись не найдена.')
        return
    await c.message.answer('Отменяем %s, %s?' % (bc.fmt_day(appt['date']), appt['start']),
                           reply_markup=kb([
                               [InlineKeyboardButton(text='✕ Да, отменить', callback_data='rc2:' + aid)],
                               [InlineKeyboardButton(text='↩ Оставить', callback_data='mine')],
                           ]))


@dp.callback_query(F.data.startswith('rc2:'))
async def cb_rc2(c: CallbackQuery):
    await c.answer()
    aid = c.data.split(':', 1)[1]
    appt = next((a for a in STATE['appointments'] if a.get('id') == aid), None)
    if not appt or appt.get('tg') != c.from_user.id:
        await c.message.answer('Запись не найдена.')
        return
    appt['status'] = 'canceled'
    await sb_upsert_one('appointments', appt)
    await log_event('bot', 'appt_status', 'клиент отменил: %s %s' % (appt.get('date'), appt.get('start')))
    await c.message.answer('Запись отменена ✨ Когда будете готовы — обращайтесь.',
                           reply_markup=main_menu())
    await send_admin('Клиент отменил запись: %s, %s' % (appt.get('date'), appt.get('start')))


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
    прошло CAT_INV_DAYS дней после последнего выполненного визита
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
            cat = cat_of(svc) if svc else ''
            if cat not in CAT_INV_DAYS:
                continue
            if cat not in last_by_cat or (a.get('date') or '') > last_by_cat[cat]:
                last_by_cat[cat] = a.get('date') or ''
        future_cats = set()
        for a in STATE['appointments']:
            if a.get('clientId') != cid or a.get('status') not in ('new', 'confirmed'):
                continue
            if (a.get('date') or '') >= today:
                svc = find_service(a.get('serviceId'))
                cat = cat_of(svc) if svc else ''
                if cat in CAT_INV_DAYS:
                    future_cats.add(cat)
        inv = cl.get('inv') or {}
        for cat, last in sorted(last_by_cat.items()):
            try:
                days = (bc.parse_ds(today) - bc.parse_ds(last)).days
            except (ValueError, TypeError):
                continue
            if days < CAT_INV_DAYS[cat] or cat in future_cats:
                continue
            if inv.get(cat) and inv[cat] >= last:
                continue
            out.append((cl, cat, days, last))
    return out


def invite_text(cl, cat, bal):
    return ('%s, давно не виделись! 👋 Пора обновить %s ✨\n'
            'На балансе у Вас бонусы: %s — применим при записи.\n'
            'Показать свободные даты? 👇'
            % (cl.get('name') or 'Здравствуйте', CAT_INV_TEXT.get(cat, 'услуги'), bc.fmt_money(bal)))


async def send_invite(cl, cat, days):
    st = bc.bonus_state(STATE['appointments'], STATE['settings'], cl)
    try:
        await bot.send_message(cl['tg'], invite_text(cl, cat, st['bal']),
                               reply_markup=kb([[InlineKeyboardButton(text='📅 Показать даты', callback_data='book')]]))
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
    for state_name in ('contact', 'name', 'phone', 'bday', 'promo', 'tech', 'spend', 'fbreason', 'payamount'):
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


async def _chain_booking(st, ctx):
    """Полный флоу записи: меню -> услуга -> день -> время -> запись -> данные.
    Проверяется и создание, и уведомление клиенту, и уведомление админу."""
    inbox = ctx['inbox']
    cat, svc = _st_first_service(st)
    if not svc:
        return False, 'в базе нет ни одной услуги — записаться некуда'
    days = bc.working_days(st['settings'], 14)
    ds, slots = None, []
    for d in days:
        sl = bc.slots_for_day(st['settings'], d, st['appointments'], int(svc.get('dur') or 30))
        if sl:
            ds, slots = d, sl
            break
    if not slots:
        return False, 'не нашлось ни одного свободного окна на 14 дней'
    t = slots[0][0]

    fsm = _STFSM()
    await cb_book(_STCallback(ST_CHAT_A, 'book', inbox), fsm)
    if fsm.state is not Book.contact:
        return False, 'после «Записаться» для нового клиента должен открываться ввод контакта'
    m = _STMessage(ST_CHAT_A, 'Мария Тестовая', inbox)
    await h_contact(m, fsm)
    if fsm.state is not Book.phone:
        return False, 'после имени должен запрашиваться телефон'
    m.text = '89850119396'
    await h_phone(m, fsm)
    if fsm.state is not None:
        return False, 'после телефона FSM должен сбрасываться'
    await cb_cat(_STCallback(ST_CHAT_A, 'cat:' + cat_code(cat), inbox))
    await cb_svc(_STCallback(ST_CHAT_A, 'svc:' + svc['id'], inbox))
    await cb_day(_STCallback(ST_CHAT_A, 'day:' + ds, inbox))
    await cb_time(_STCallback(ST_CHAT_A, 'time:%s:%s' % (ds, t), inbox))
    texts = [x for _, x in inbox]
    if not any('Проверьте детали' in x for x in texts):
        return False, 'перед записью не показана сводка'
    await cb_go(_STCallback(ST_CHAT_A, 'go', inbox))
    mine = [a for a in st['appointments'] if a.get('tg') == ST_CHAT_A]
    if len(mine) != 1:
        return False, 'запись не создалась (записей в тесте: %d)' % len(mine)
    texts = [x for _, x in inbox]
    if not any('Готово! Запись создана' in x for x in texts):
        return False, 'клиенту не отправлено уведомление о записи'
    if not any('Новая запись (бот)' in x for x in ctx['admins']):
        return False, 'админ не получил уведомление о записи'
    return True, '«%s», %s %s → запись создана, уведомления доставлены (в журнал)' % (svc.get('name') or '?', bc.fmt_day(ds), t)


async def _chain_repeat_client(st, ctx):
    """Повторный клиент: после контакта сразу выбор услуги, без повторного ввода данных."""
    _st_client(st, ST_CHAT_B, 'Пётр Тестовый')
    inbox = ctx['inbox']
    cb = _STCallback(ST_CHAT_B, 'book', inbox)
    fsm = _STFSM()
    await cb_book(cb, fsm)
    texts = [x for _, x in inbox]
    if not any(('Что будем делать' in x or 'выбираем услугу' in x) for x in texts):
        return False, 'повторному клиенту не показан выбор услуг'
    if fsm.state is not None:
        return False, 'для знакомого клиента FSM не должен открываться'
    return True, 'повторный клиент сразу попадает на выбор услуг'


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


async def _chain_cancel_via_mine(st, ctx):
    """Отмена из «Моих записей»: список записей -> подтверждение отмены."""
    cl = _st_client(st, ST_CHAT_B, 'Пётр Тестовый')
    _, svc = _st_first_service(st)
    inbox = ctx['inbox']
    a = {'id': 'st-c3', 'date': bc.shift_ds(bc.now_ds(), 4), 'start': '13:00', 'dur': 30,
         'serviceId': svc['id'] if svc else 'x', 'price': 1000, 'status': 'confirmed', 'note': '',
         'clientId': cl['id'], 'bonusEarned': 0, 'bonusSpent': 0, 'source': 'bot',
         'tg': ST_CHAT_B, 'remind2h': False, 'notified': True}
    st['appointments'].append(a)
    await cb_mine(_STCallback(ST_CHAT_B, 'mine', inbox))
    texts = [x for _, x in inbox]
    if not any('Ваши записи' in x for x in texts):
        return False, '«Мои записи» не показывает запись'
    await cb_rc(_STCallback(ST_CHAT_B, 'rc:' + a['id'], inbox))
    if not any('Отменяем' in x for x in [x for _, x in inbox]):
        return False, 'не спрашивается подтверждение отмены'
    await cb_rc2(_STCallback(ST_CHAT_B, 'rc2:' + a['id'], inbox))
    if a['status'] != 'canceled':
        return False, 'отмена из «Моих записей» не сработала'
    return True, 'список записей и отмена через него работают'


async def _chain_bonus_spend(st, ctx):
    """Списание бонусов: начисление -> лимит 15% (не поднимается настройкой) -> списание точно по лимиту."""
    cl = _st_client(st, ST_CHAT_B, 'Пётр Тестовый')
    _, svc = _st_first_service(st)
    inbox = ctx['inbox']
    a = {'id': 'st-b1', 'date': bc.shift_ds(bc.now_ds(), -40), 'start': '14:00', 'dur': 30,
         'serviceId': svc['id'] if svc else 'x', 'price': 1000, 'status': 'done', 'note': '',
         'clientId': cl['id'], 'bonusEarned': 1000, 'bonusSpent': 0, 'source': 'bot',
         'tg': ST_CHAT_B, 'remind2h': False, 'notified': True}
    st['appointments'].append(a)
    bal = bc.bonus_state(st['appointments'], st['settings'], cl)['bal']
    if bal <= 0:
        return False, 'начисление бонусов не видно (баланс %s)' % bc.fmt_money(bal)
    st['settings']['bonusMaxPct'] = 30  # проверка: настройка не поднимает лимит выше 15%
    a2 = {'id': 'st-b2', 'date': bc.shift_ds(bc.now_ds(), 5), 'start': '15:00', 'dur': 30,
          'serviceId': svc['id'] if svc else 'x', 'price': 1000, 'status': 'confirmed', 'note': '',
          'clientId': cl['id'], 'bonusEarned': 0, 'bonusSpent': 0, 'source': 'bot',
          'tg': ST_CHAT_B, 'remind2h': False, 'notified': True}
    st['appointments'].append(a2)
    await do_spend(ST_CHAT_B, 'st-b2', 500)
    if a2['bonusSpent'] != 150 or a2['price'] != 850:
        return False, 'лимит не применился (списано %s, к оплате %s)' % (a2['bonusSpent'], a2['price'])
    texts = [x for _, x in inbox]
    if not any('Списано' in x for x in texts):
        return False, 'клиенту не отправлено подтверждение списания'
    m = _STMessage(ST_CHAT_B, '500', inbox)
    fsm = _STFSM()
    fsm._data = {'spend_id': 'st-b3'}
    st['appointments'].append({'id': 'st-b3', 'date': bc.shift_ds(bc.now_ds(), 6), 'start': '16:00',
                               'dur': 30, 'serviceId': svc['id'] if svc else 'x', 'price': 1000,
                               'status': 'confirmed', 'note': '', 'clientId': cl['id'],
                               'bonusEarned': 0, 'bonusSpent': 0, 'source': 'bot', 'tg': ST_CHAT_B,
                               'remind2h': False, 'notified': True})
    n0 = len(inbox)
    await h_spend(m, fsm)
    fresh = [x for _, x in inbox[n0:]]
    if any('Списано' in (x or '') for x in fresh):
        return False, 'ручная сумма прошла выше лимита'
    if not any('не больше' in (x or '') for x in fresh):
        return False, 'нет отказа при превышении лимита'
    await cmd_bonus(_STMessage(ST_CHAT_B, '/bonus', ctx['inbox']))
    br = [x for _, x in ctx['inbox'] if 'Бонусная программа' in x]
    if not br:
        return False, 'правила бонусной программы не показываются по /bonus'
    if 'баланс' not in br[0].lower():
        return False, 'в /bonus не показан баланс клиента'
    return True, 'баланс %s, списано 150 из 1000 (лимит 15%%), ручная сумма защищена; /bonus показывает правила с балансом' % bc.fmt_money(bal)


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
    """Возвращение клиентов: давний визит попадает в кандидатов на приглашение."""
    cl = _st_client(st, ST_CHAT_C, 'Анна Тестовая')
    cat = _st_first_service(st)[0] or 'brows'
    if cat not in CAT_INV_DAYS:
        cat = next((c for c in cats_present() if c in CAT_INV_DAYS), 'brows')
    _, svc = _st_first_service(st)
    a = {'id': 'st-i1', 'date': bc.shift_ds(bc.now_ds(), -60), 'start': '10:00', 'dur': 30,
         'serviceId': svc['id'] if svc else 'x', 'price': 1000, 'status': 'done', 'note': '',
         'clientId': cl['id'], 'bonusEarned': 0, 'bonusSpent': 0, 'source': 'bot',
         'tg': ST_CHAT_B, 'remind2h': False, 'notified': True}
    st['appointments'].append(a)
    found = [x for x in invite_candidates() if x[0].get('id') == cl['id'] and x[1] == cat]
    if not found:
        return False, 'давний клиент не попадает в кандидатов на приглашение'
    return True, 'кандидат найден: %s, прошло %d дн. (норма %d)' % (cat, found[0][2], CAT_INV_DAYS.get(cat, 0))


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
    """Защита от поломок: несуществующие записи и мусорный ввод не роняют бот."""
    inbox = ctx['inbox']
    before = len(inbox)
    await cb_ok(_STCallback(ST_CHAT_B, 'ok:нет-такой', inbox))
    await cb_spend(_STCallback(ST_CHAT_B, 'sp:нет-такой', inbox))
    m = _STMessage(ST_CHAT_B, 'не телефон вообще', inbox)
    fsm = _STFSM()
    fsm.state = Book.phone
    await h_phone(m, fsm)
    alerts = [x for _, x in inbox[before:] if x and ('Запись не найдена' in x or 'Не похоже на телефон' in x)]
    if len(alerts) < 2:
        return False, 'нет понятного отказа на неверный ввод (ответов: %d)' % len(alerts)
    return True, 'неверный ввод обрабатывается без падений'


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


SELFTEST_CHAINS = [
    ('Реестр кнопок и состояний', _chain_registry),
    ('Запись от начала до конца', _chain_booking),
    ('Повторный клиент', _chain_repeat_client),
    ('Подтверждение записи', _chain_confirm),
    ('Отмена записи', _chain_cancel),
    ('Отмена из «Моих записей»', _chain_cancel_via_mine),
    ('Бонусы и лимит 15%', _chain_bonus_spend),
    ('Напоминание-сутки', _chain_reminders),
    ('Возвращение клиентов', _chain_invite),
    ('Техподдержка', _chain_support),
    ('Защита от поломок', _chain_bad_input),
    ('Живая база', _chain_live_data),
    ('Отзыв после визита', _chain_feedback),
    ('Оплата из панели', _chain_payment),
    ('Ручные команды', _chain_manual),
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
    lines.append('6️⃣ Админ: id %s (отчёт продублирован в поддержку)' % ADMIN_CHAT_ID)
    now_msk = datetime.now(timezone(timedelta(hours=3)))
    lines.append('🕐 Время бота: %s МСК' % now_msk.strftime('%H:%M:%S, %d.%m.%Y'))
    lines.append('')
    lines.append('✅ Всё работает.' if ok_all else '❌ Есть проблемы — смотри строки с ❌ выше.')
    report = '\n'.join(lines)
    await m.answer(report)
    if SUPPORT_CHAT_ID and SUPPORT_CHAT_ID != ADMIN_CHAT_ID and m.chat.id != SUPPORT_CHAT_ID:
        await send_support(report)


@dp.message(Command('check'))
async def h_check(m: Message):
    if m.chat.id != ADMIN_CHAT_ID:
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
                     % ((cl or {}).get('name') or '?', a.get('start'), (svc or {}).get('name') or '?',
                        bc.STATUS_LABELS.get(a.get('status') or '', '?'),
                        'отправлено' if a.get('remind1d') else 'не отправлено'))
    lines.append('')
    lines.append('🔁 Приглашения (брови/мужское — 1 мес, ресницы — 2 мес):')
    cands = invite_candidates(today)
    if not cands:
        lines.append('— кандидатов нет')
    btns = []
    for cl, cat, days, last in cands[:15]:
        stb = bc.bonus_state(STATE['appointments'], STATE['settings'], cl)
        lines.append('• %s — %s: прошло %d дн. (норма %d) — ПОРА · бонусы %s'
                     % ((cl.get('name') or '?'), CAT_INV_TEXT.get(cat, cat), days,
                        CAT_INV_DAYS[cat], bc.fmt_money(stb['bal'])))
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
    if c.from_user.id != ADMIN_CHAT_ID:
        await c.answer('Только для администратора')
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
    await c.message.answer('✅ Отправлено: %s (%s)' % (cl.get('name') or '?', CAT_INV_TEXT.get(cat, cat))
                           if ok else '❌ Не доставлено — смотри логи.')


KNOWN_APPTS = set()
KNOWN_STATUS = {}


async def announce_appt(a, missed=False):
    cl = next((c for c in STATE['clients'] if c.get('id') == a.get('clientId')), None)
    svc = next((s for s in STATE['services'] if s.get('id') == a.get('serviceId')), None)
    tag = {'bot': 'бот', 'miniapp': 'апп'}.get(a.get('source') or '', 'панель')
    await send_admin('📝 %s (%s): %s, %s — %s, %s %s, %s%s'
                     % ('Догоняющая запись' if missed else 'Новая запись', tag,
                        (cl or {}).get('name') or '?', (cl or {}).get('phone') or '?',
                        (svc or {}).get('name') or '?', bc.fmt_day(a.get('date') or ''),
                        a.get('start') or '', bc.fmt_money(a.get('price') or 0),
                        (' · ' + a['note']) if a.get('note') else ''))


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
                        (cl or {}).get('name') or '?', (svc or {}).get('name') or '?',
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
                         % ((cl or {}).get('name') or '?', (svc or {}).get('name') or '?',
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
        lead = FB_Q_TXT % ((cl or {}).get('name') or '?', (svc or {}).get('name') or '?',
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
    who = '%s, %s — %s, %s' % ((cl or {}).get('name') or '?', (svc or {}).get('name') or '?',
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
    who = '%s, %s — %s, %s' % (a.get('payName') or (cl or {}).get('name') or '?',
                               a.get('payService') or (svc or {}).get('name') or '?',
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
        line += '\n📝 %s' % now[3]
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
                                (svc or {}).get('name') or '?'))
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
                dt = datetime.strptime('%s %s' % (a['date'], a['start']), '%Y-%m-%d %H:%M').replace(tzinfo=bc.MOSCOW)
                mins_left = (dt - now).total_seconds() / 60.0
                if 0 <= mins_left <= 120:
                    svc = find_service(a.get('serviceId'))
                    try:
                        await bot.send_message(a['tg'], '🔔 Через пару часов — <b>%s</b> (%s). До встречи!'
                                               % ((svc or {}).get('name') or 'запись', a['start']))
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
                                           % (when, (svc or {}).get('name') or 'запись'),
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
        lines.append('№%d — %s, tg id %s, открыт %s' % (ticket_num(t), (cl or {}).get('name') or 'клиент', t.get('client_id'), t.get('created_at') or '?'))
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
    '• /fbtest — тест цепочки отзыва: настоящая отправка, но в чат поддержки\n\n'
    '• /paytest — тест уведомления об оплате: настоящий формат, но в чат поддержки\n\n'
    '2️⃣ Записи\n'
    '• /check — записи на сегодня и завтра + кандидаты на приглашение\n'
    '• Панель → «Все записи»: фильтры, сортировка, группировка по дням, клик → карточка записи и клиента\n\n'
    '3️⃣ Запись клиентом (полный путь)\n'
    '• /start → ✨ Записаться → услуга → день → время → имя и телефон → подтверждение\n'
    '• Ожидание: запись появилась в /check, тебе прилетело уведомление\n\n'
    '4️⃣ Напоминания\n'
    '• /remindnow — кому уйдут напоминания прямо сейчас (за 24ч и за 2ч). Только предпросмотр, без отправки\n\n'
    '5️⃣ Отзывы после визита\n'
    '• Пометь визит выполненным в панели → клиент получит опрос 👍/👎 → ответ сохранится, тебе прилетит отзыв\n\n'
    '6️⃣ Бонусы\n'
    '• У клиента с балансом подтверди запись → появится меню списания (лимит 15%)\n\n'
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
        return '%s %s · %s — %s %s' % (mark, (cl or {}).get('name') or '?', (svc or {}).get('name') or '?',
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
                   '/testfail — живая проверка «🚨 Сбой бота»: настоящая ошибка в обходе записей, уведомление в течение минуты\n\n'
                   '/bonus — правила бонусной программы (клиентская команда)\n\n'
                   '/fbtest — тест цепочки отзыва: настоящая отправка, но в чат поддержки\n\n'
                   '/paytest — тест уведомления об оплате: настоящий формат, но в чат поддержки\n\n'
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
            % (ticket_num(t), (cl or {}).get('name') or 'клиент', m.chat.id, text))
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
        BotCommand(command='fbtest', description='Тест отзыва (в поддержку)'),
        BotCommand(command='paytest', description='Тест оплаты (в поддержку)'),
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
