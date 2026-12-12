# -*- coding: utf-8 -*-
# Чистая логика записи «Культура by Alexandrova».
# Форматы данных полностью соответствуют панели (index.html):
#   settings.days = [{dow, on, start:'HH:MM', end:'HH:MM'} x7]  (dow 0 = понедельник)
#   settings.overrides = { 'YYYY-MM-DD': {on, start, end} }
#   settings.breaks = [{date?:'YYYY-MM-DD', dow?:0..6, allDay?:true, start?, end?, label}]
#   appointment = {id, date:'YYYY-MM-DD', start:'HH:MM', dur, serviceId, price,
#                  status:'new|confirmed|done|canceled|noshow', note, clientId,
#                  bonusEarned, bonusSpent, source?, tg?, remind2h?}
#   service = {id, name, dur, price, priceType:'fixed|from|range', priceTo, cat, sub, photo?}
#   client  = {id, name, phone, note, bl?, bday?, tg?, bonusAdjust?}
import math
from datetime import date, datetime, timedelta, timezone

MOSCOW = timezone(timedelta(hours=3))
WD_NAMES = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс']
CAT_LABELS = {'brows': 'Брови', 'lashes': 'Ресницы', 'men': 'Мужское', '': 'Разное'}
STATUS_LABELS = {'new': 'новая', 'confirmed': 'подтверждена', 'done': 'выполнена',
                 'canceled': 'отменена', 'noshow': 'не пришёл'}


def to_min(t):
    p = str(t).split(':')
    return int(p[0]) * 60 + int(p[1])


def to_hhmm(m):
    return '%02d:%02d' % (m // 60, m % 60)


def now_ds():
    return datetime.now(MOSCOW).strftime('%Y-%m-%d')


def now_min():
    n = datetime.now(MOSCOW)
    return n.hour * 60 + n.minute


def parse_ds(ds):
    y, m, d = map(int, str(ds).split('-'))
    return date(y, m, d)


def dow0(ds):
    # формат панели: days[0] = понедельник ... days[6] = воскресенье
    # (в JS: (getDay()+6)%7; в Python weekday() даёт ровно тот же порядок)
    return parse_ds(ds).weekday()


def norm_phone(raw):
    digits = ''.join(ch for ch in str(raw or '') if ch.isdigit())
    if not digits:
        return ''
    if len(digits) == 11 and digits[0] in '78':
        digits = digits[1:]
    digits = digits[:10]
    if len(digits) != 10:
        return ''
    return '+7 %s %s-%s-%s' % (digits[0:3], digits[3:6], digits[6:8], digits[8:10])


def day_setting(st, ds):
    ov = st.get('overrides') or {}
    if ds in ov and ov[ds]:
        return ov[ds]
    days = st.get('days') or []
    wd = dow0(ds)
    return days[wd] if wd < len(days) else None


def day_hours(st, ds):
    """(start, end) в минутах или None, если день не рабочий."""
    s = day_setting(st, ds)
    if not s or not s.get('on') or not s.get('start') or not s.get('end'):
        return None
    return (to_min(s['start']), to_min(s['end']))


def breaks_for(st, ds):
    out = []
    wd = dow0(ds)
    for b in (st.get('breaks') or []):
        if b.get('date') == ds or (b.get('dow') is not None and b.get('dow') == wd and not b.get('date')):
            if b.get('allDay'):
                out.append((-1, 24 * 60, b.get('label') or 'закрыто'))
            else:
                out.append((to_min(b['start']), to_min(b['end']), b.get('label') or 'перерыв'))
    return out


def slot_free(st, ds, t, dur, appts, exclude_id=None):
    """Слот [t, t+dur) свободен: в рабочих часах, вне перерывов,
    не пересекается с занятыми и попадает в чужую паузу (как в панели)."""
    hh = day_hours(st, ds)
    if not hh:
        return False
    if t < hh[0] or t + dur > hh[1]:
        return False
    for (bs, be, _label) in breaks_for(st, ds):
        if t < be and bs < t + dur:
            return False
    pause = st.get('pause') or 0
    for a in appts:
        if a.get('date') != ds or a.get('id') == exclude_id:
            continue
        if a.get('status') in ('canceled', 'noshow'):
            continue
        si = to_min(a['start'])
        ei = si + int(a.get('dur') or 30)
        if t < ei + pause and si < t + dur:
            return False
    return True


def quiet_pct(st, t_min):
    qs = st.get('quietStart') or ''
    qe = st.get('quietEnd') or ''
    pct = int(st.get('quietPct') or 0)
    if not qs or not qe or pct <= 0:
        return 0
    if to_min(qs) <= t_min < to_min(qe):
        return pct
    return 0


def price_with_quiet(price, pct):
    return int(math.floor(price * (100 - pct) / 100))


def slots_for_day(st, ds, appts, dur, step=15):
    hh = day_hours(st, ds)
    if not hh:
        return []
    out = []
    t = hh[0]
    while t + dur <= hh[1]:
        if slot_free(st, ds, t, dur, appts):
            out.append((to_hhmm(t), quiet_pct(st, t)))
        t += step
    return out


def working_days(st, n=14, from_date=None):
    d = from_date or parse_ds(now_ds())
    out = []
    for i in range(n):
        dd = d + timedelta(days=i)
        ds = dd.strftime('%Y-%m-%d')
        if day_hours(st, ds) is not None:
            out.append(ds)
    return out


def fmt_day(ds):
    d = parse_ds(ds)
    return '%s %s' % (WD_NAMES[dow0(ds)], d.strftime('%d.%m'))


def fmt_money(n):
    return '{:,} ₽'.format(int(n)).replace(',', ' ')


def fmt_price(s):
    pt = s.get('priceType') or 'fixed'
    p = int(s.get('price') or 0)
    if pt == 'from':
        return 'от %s' % fmt_money(p)
    if pt == 'range':
        p2 = int(s.get('priceTo') or 0)
        if p2 > p:
            return '%s–%s' % (fmt_money(p), fmt_money(p2))
    return fmt_money(p)


def bday_iso_to_ddmmyyyy(b):
    if not b or len(b) != 10:
        return ''
    return '%s.%s.%s' % (b[8:10], b[5:7], b[:4])


def shift_ds(ds, days):
    return (parse_ds(ds) + timedelta(days=int(days))).strftime('%Y-%m-%d')


def phone_key(raw):
    d = ''.join(ch for ch in str(raw or '') if ch.isdigit())
    return d[-10:] if len(d) >= 10 else d


def bday_window_ok(bday, ds, days=3):
    """День рождения в окне: days дней до, сам день и days дней после
    (год не учитывается). Даты формата 'YYYY-MM-DD'."""
    if not bday or len(str(bday)) != 10 or not ds or len(str(ds)) != 10:
        return False
    try:
        b = date(2000, int(bday[5:7]), int(bday[8:10]))
        d = date(2000, int(ds[5:7]), int(ds[8:10]))
    except ValueError:
        return False
    diff = (d - b).days
    if diff > 180:
        diff -= 366
    if diff < -180:
        diff += 366
    return -days <= diff <= days


def bonus_state(appts, settings, client):
    """Точная реплика bonusState из панели: FIFO с горением.

    Начисления — записи status='done' (bonusEarned) и bonusAdjust>0;
    списания — non-canceled/noshow записи (bonusSpent) и bonusAdjust<0.
    Дата события — дата визита/корректировки. Начисление живёт
    bonusExpireDays дней, списания гасят старейшие доступные.
    Возвращает {'bal', 'exp_sum', 'exp_date'}: exp_* — сколько сгорит
    в ближайшие 30 дней и до какой даты."""
    cid = (client or {}).get('id')
    evts = []
    for a in (appts or []):
        if a.get('clientId') != cid:
            continue
        if a.get('status') == 'done' and (a.get('bonusEarned') or 0) > 0:
            evts.append((0, a.get('date') or '', int(a['bonusEarned'])))
        if a.get('status') not in ('canceled', 'noshow') and (a.get('bonusSpent') or 0) > 0:
            evts.append((1, a.get('date') or '', int(a['bonusSpent'])))
    for x in ((client or {}).get('bonusAdjust') or []):
        amt = int(x.get('amount') or 0)
        if amt:
            evts.append((0 if amt > 0 else 1, x.get('date') or '', abs(amt)))
    evts.sort(key=lambda e: (e[1], e[0]))
    exp = int((settings or {}).get('bonusExpireDays') or 0)
    now = now_ds()
    lim = shift_ds(now, 30)
    pool = []
    for kind, d, amt in evts:
        expiry = shift_ds(d, exp) if exp > 0 else None
        if kind == 0:
            pool.append([amt, expiry])
        else:
            pool = [p for p in pool if not p[1] or p[1] > d]
            rest = amt
            for p in pool:
                if rest <= 0:
                    break
                take = min(p[0], rest)
                p[0] -= take
                rest -= take
    bal = 0
    exp_sum = 0
    exp_date = None
    for p in pool:
        if p[1] and p[1] <= now:
            continue
        bal += p[0]
        if p[0] > 0 and p[1] and p[1] <= lim:
            exp_sum += p[0]
            if not exp_date or p[1] < exp_date:
                exp_date = p[1]
    return {'bal': bal, 'exp_sum': exp_sum, 'exp_date': exp_date}


def check_promo(code, settings):
    """Промокод. Пока список промокодов не составлен, всегда (False, 0) —
    бот отвечает «не найден». Когда промокоды составим, достаточно передать
    settings['promos'] = [{'code': 'WELCOME', 'pct': 10, ...}] — регистр кода
    не важен. Возвращает (ок, процент скидки)."""
    code = str(code or '').strip().upper()
    if not code:
        return False, 0
    for pr in ((settings or {}).get('promos') or []):
        if str(pr.get('code') or '').strip().upper() == code:
            return True, int(pr.get('pct') or 0)
    return False, 0
