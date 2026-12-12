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
import logging
import os
import random
import re
import time
from datetime import datetime

import aiohttp
from aiohttp import web

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, Message,
                           ReplyKeyboardMarkup, ReplyKeyboardRemove)

import booking_core as bc

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('kultura')

BOT_TOKEN = os.environ.get('BOT_TOKEN', '')
KULTURA_KEY = os.environ.get('KULTURA_KEY', '')
ADMIN_CHAT_ID = int(os.environ.get('ADMIN_CHAT_ID') or 0)

SB_URL = 'https://seoysybwquzquszafemm.supabase.co'
SB_KEY = 'sb_publishable_udJ3Xv0qWUWi0p02E_OGiQ_ImVSq6aP'

STATE = {'clients': [], 'services': [], 'appointments': [], 'settings': {}}
PENDING = {}  # user_id -> {'name','phone','serviceId','date','time'}
HTTP = None
bot = None
dp = Dispatcher(storage=MemoryStorage())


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


async def refresh():
    STATE['clients'] = await sb_get('clients')
    STATE['services'] = await sb_get('services')
    STATE['appointments'] = await sb_get('appointments')
    st = await sb_get('settings')
    STATE['settings'] = st[0] if st else {}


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


async def send_admin(text):
    if ADMIN_CHAT_ID:
        try:
            await bot.send_message(ADMIN_CHAT_ID, text)
        except Exception as e:
            log.warning('не удалось отправить уведомление админу: %s', e)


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
    return kb([
        [InlineKeyboardButton(text='✨ Записаться', callback_data='book')],
        [InlineKeyboardButton(text='🗓 Мои записи', callback_data='mine')],
        [InlineKeyboardButton(text='👤 Мой профиль', callback_data='me')],
    ])


def contact_kb():
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text='📱 Поделиться контактом', request_contact=True)],
        [KeyboardButton(text='✍️ Ввести вручную')],
    ], resize_keyboard=True, one_time_keyboard=True)


CAT_EMOJI = {'brows': '🪶', 'lashes': '✨', 'men': '💈', '': '✦'}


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
        lines.append('✨ Вернётся бонусами: %s (+%d%%)' % (bc.fmt_money(price * rate // 100), rate))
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
        'source': 'bot', 'tg': chat, 'remind2h': False,
    }
    await sb_upsert_one('appointments', appt)
    STATE['appointments'].append(appt)
    PENDING.pop(chat, None)
    msg = ('✨ Готово! Запись создана:\n\n'
           '<b>%s</b> · %s\n'
           '📅 %s · ⏰ %s\n\n'
           'Подтвердите, что время Вам подходит 👇'
           % (svc.get('name') or '', bc.fmt_money(price), bc.fmt_day(appt['date']), appt['start']))
    await bot.send_message(chat, msg, reply_markup=kb([
        [InlineKeyboardButton(text='✅ Подтверждаю', callback_data='ok:' + appt['id'])],
        [InlineKeyboardButton(text='🚫 Не смогу', callback_data='no:' + appt['id'])],
    ]))
    await send_admin('Новая запись (бот): %s, %s — %s, %s %s, %s%s'
                     % (cl.get('name') or '?', cl.get('phone') or '?', svc.get('name') or '?',
                        bc.fmt_day(appt['date']), appt['start'], bc.fmt_money(price),
                        ' · 🎂 скидка ДР' if bday_pct else '',
                        ' · 🎟 промокод %s' % promo if promo else ''))


async def set_status(c, appt_id, status, word):
    appt = next((a for a in STATE['appointments'] if a.get('id') == appt_id), None)
    if not appt or appt.get('tg') != c.from_user.id:
        await c.answer('Запись не найдена', show_alert=True)
        return
    appt['status'] = status
    await sb_upsert_one('appointments', appt)
    svc = find_service(appt.get('serviceId'))
    await c.message.edit_reply_markup(reply_markup=None)
    await c.message.answer('Запись %s.' % word)
    if status == 'canceled':
        await send_admin('Клиент отменил запись: %s, %s %s'
                         % (appt.get('date'), appt.get('start'), (svc or {}).get('name') or ''))


# ---------------- FSM ----------------
class Book(StatesGroup):
    contact = State()
    name = State()
    phone = State()
    bday = State()
    promo = State()


@dp.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    PENDING.pop(m.chat.id, None)
    await m.answer('Здравствуйте! ✨ Бот онлайн-записи «КУЛЬТУРА by Alexandrova».\n\n'
                   'Выберите услугу, день и время — всё займёт пару тапов.',
                   reply_markup=main_menu())


@dp.message(Command('id'))
async def cmd_id(m: Message):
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
        [InlineKeyboardButton(text='✨ Записаться', callback_data='book')],
        [InlineKeyboardButton(text='↩ В меню', callback_data='home')],
    ]
    text = '\n'.join(lines)
    if not bday:
        text += '\n\n🎂 Укажите дату рождения — в Ваш день рождения скидка 10% ✨'
    await bot.send_message(chat, text, reply_markup=kb(rows))


@dp.callback_query(F.data == 'me')
async def cb_me(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await refresh()
    await show_profile(c.from_user.id)


@dp.callback_query(F.data == 'bday')
async def cb_bday(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(Book.bday)
    await c.message.answer('Введите дату рождения в формате ДД.ММ.ГГГГ\n(например, 12.05.1990):')


@dp.message(Book.bday)
async def h_bday(m: Message, state: FSMContext):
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


@dp.callback_query(F.data == 'book')
async def cb_book(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.clear()
    PENDING.pop(c.from_user.id, None)
    cl = find_client_by_tg(c.from_user.id)
    if cl is not None and cl.get('bl'):
        await c.message.answer('Онлайн-запись для Вас закрыта. Напишите администратору — всё решим.')
        return
    if cl is None:
        await state.set_state(Book.contact)
        await c.message.answer('Для записи нужны имя и телефон — поделитесь контактом одним тапом 👇',
                               reply_markup=contact_kb())
        return
    await show_cats(c.message.chat.id)


@dp.message(Book.contact)
async def h_contact(m: Message, state: FSMContext):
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
                           reply_markup=ReplyKeyboardRemove())
            await show_cats(m.chat.id)
            return
        PENDING[m.chat.id] = {'name': name, 'phone': ph}
        await state.clear()
        await m.answer('Спасибо, %s! Теперь выберите услугу.' % (name or 'гость'),
                       reply_markup=ReplyKeyboardRemove())
        await show_cats(m.chat.id)
        return
    text = (m.text or '').strip()
    if text and text != '✍️ Ввести вручную':
        await state.set_state(Book.name)
        await h_name(m, state)
        return
    await state.set_state(Book.name)
    await m.answer('Как Вас зовут? ✨', reply_markup=ReplyKeyboardRemove())


@dp.message(Book.name)
async def h_name(m: Message, state: FSMContext):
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
    ph = bc.norm_phone(m.text or '')
    if not ph:
        await m.answer('Не похоже на телефон. Попробуйте ещё раз, например: 8 985 011-93-96')
        return
    PENDING.setdefault(m.chat.id, {})['phone'] = ph
    await state.clear()
    await m.answer('Спасибо! Теперь выберите услугу.', reply_markup=ReplyKeyboardRemove())
    await show_cats(m.chat.id)


@dp.message(Book.promo)
async def h_promo(m: Message, state: FSMContext):
    code = (m.text or '').strip().upper()
    await state.clear()
    p = PENDING.get(m.chat.id) or {}
    if not p.get('serviceId'):
        await m.answer('Промокод вводится при записи: выберите услугу и до «Записаться» нажмите «🎟 Промокод».',
                       reply_markup=ReplyKeyboardRemove())
        return
    ok, pct = bc.check_promo(code, STATE['settings'])
    if ok:
        p['promo'] = code
        p['promo_pct'] = pct
        await m.answer('🎟 Промокод применён: −%d%%' % pct, reply_markup=ReplyKeyboardRemove())
    else:
        await m.answer('Такого промокода нет ✨ Проверьте написание — возможно, акция ещё не началась.',
                       reply_markup=ReplyKeyboardRemove())
    await show_summary(m.chat.id)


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
    await do_create(c.from_user.id)


@dp.callback_query(F.data.startswith('ok:'))
async def cb_ok(c: CallbackQuery):
    await c.answer()
    await set_status(c, c.data.split(':', 1)[1], 'confirmed', 'подтверждена')


@dp.callback_query(F.data.startswith('no:'))
async def cb_no(c: CallbackQuery):
    await c.answer()
    await set_status(c, c.data.split(':', 1)[1], 'canceled', 'отменена')


@dp.callback_query(F.data == 'mine')
async def cb_mine(c: CallbackQuery):
    await c.answer()
    chat = c.from_user.id
    await refresh()
    cl = find_client_by_tg(chat)
    rows_appts = [] if not cl else [a for a in STATE['appointments']
                                    if a.get('clientId') == cl['id'] and a.get('date') >= bc.now_ds()
                                    and a.get('status') in ('new', 'confirmed')]
    if not rows_appts:
        await c.message.answer('Записей пока нет ✨ Запишитесь, когда будет удобно.',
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
    await c.message.answer('🗓 Ваши записи:\n\n' + '\n'.join(lines), reply_markup=kb(kbrows))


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
    await c.message.answer('Запись отменена ✨ Когда будете готовы — обращайтесь.',
                           reply_markup=main_menu())
    await send_admin('Клиент отменил запись: %s, %s' % (appt.get('date'), appt.get('start')))


# ---------------- напоминания ----------------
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
                    except Exception as e:
                        log.warning('напоминание не доставлено: %s', e)
        except Exception as e:
            log.warning('reminders: %s', e)
        await asyncio.sleep(300)


# ---------------- health-check ----------------
async def health(request):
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


# ---------------- запуск ----------------
async def main():
    global HTTP, bot
    if not BOT_TOKEN or not KULTURA_KEY:
        log.error('Нет BOT_TOKEN или KULTURA_KEY — задай их в переменных окружения.')
        return
    HTTP = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode='HTML'))
    await refresh()
    await start_http()
    asyncio.create_task(reminders_loop())
    log.info('бот запущен: @%s', (await bot.get_me()).username)
    await dp.start_polling(bot)


if __name__ == '__main__':
    asyncio.run(main())
