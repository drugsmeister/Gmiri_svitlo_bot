"""Одноразовый запуск: проверить график, ответить на команды, написать об изменениях.

Плюс личные уведомления: пользователь пишет боту в личку, указывает, сколько часов
света подряд ему нужно (например 3,5), и бот сообщает, когда в графике (или в прогнозе
на завтра) группы PERSONAL_GROUP появляется такой промежуток, а также о любом
изменении графика этой группы.
"""
import os, json, time, hashlib, base64, datetime as dt
from zoneinfo import ZoneInfo
import httpx

TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = int(os.environ["CHAT_ID"])
THREAD_ID = int(os.getenv("THREAD_ID") or 0) or None   # ID темы в группе (необязательно)
GROUP = os.getenv("GROUP", "GPV3.2")
PERSONAL_GROUP = os.getenv("PERSONAL_GROUP", "GPV2.1")  # группа для личных уведомлений
URL = os.getenv(
    "DATA_URL",
    "https://raw.githubusercontent.com/Baskerville42/outage-data-ua/main/data/kyiv-region.json",
)
TZ = ZoneInfo("Europe/Kyiv")
API = f"https://api.telegram.org/bot{TOKEN}"
STATE_FILE = "state.json"

MIN_HOURS, MAX_HOURS = 0.5, 24

# Письмо-«будильник» владельцу (для автоматизации «Команды» на iPhone).
# Все значения — секреты репозитория; если их нет, письма просто не отправляются.
SMTP_USER = os.getenv("SMTP_USER", "")          # Gmail-ящик, с которого шлём
SMTP_PASS = os.getenv("SMTP_PASS", "")          # пароль приложения Gmail
ALERT_EMAIL = os.getenv("ALERT_EMAIL", "")      # куда шлём (iCloud-почта на iPhone)
ALERT_CHAT_ID = os.getenv("ALERT_CHAT_ID", "")  # Telegram-ID владельца (команда /id)
ALERT_SUBJECT = "SVITLO ALARM"                  # по этой фразе срабатывает автоматизация
ALERT_LATE_MIN = 60   # «свет только что включился» = не позже чем через 60 мин после начала

HOUR = {
    "yes": ("on", "on"), "no": ("off", "off"),
    "first": ("off", "on"), "second": ("on", "off"),
    "maybe": ("maybe", "maybe"),
    "mfirst": ("maybe", "on"), "msecond": ("on", "maybe"),
}
ICON = {"off": "🔴", "on": "🟢", "maybe": "🟡"}
WEEKDAYS = ["понеділок", "вівторок", "середа", "четвер", "п’ятниця", "субота", "неділя"]

# кнопки в личном чате
BTN_SETUP = "🔔 Налаштувати сповіщення"
BTN_GRAPH = "📅 Графік"
BTN_OFF = "🔕 Вимкнути"
KEYBOARD = {
    "keyboard": [[{"text": BTN_SETUP}], [{"text": BTN_GRAPH}, {"text": BTN_OFF}]],
    "resize_keyboard": True,
    "is_persistent": True,
}


FLOOD_UNTIL = 0.0   # до какого момента Telegram просит бота помолчать (unix-время)


class FloodWait(Exception):
    """Telegram ответил 429 с большой паузой — сейчас отправлять нельзя."""


def tg(method, **params):
    global FLOOD_UNTIL
    for attempt in range(2):
        r = httpx.post(f"{API}/{method}", json=params, timeout=30)
        if r.status_code == 429:
            try:
                wait = int(r.json().get("parameters", {}).get("retry_after", 5))
            except Exception:
                wait = 5
            if wait <= 10 and attempt == 0:   # короткую паузу просто пережидаем
                time.sleep(wait + 1)
                continue
            FLOOD_UNTIL = max(FLOOD_UNTIL, time.time() + wait + 5)
            raise FloodWait(wait)
        r.raise_for_status()
        return r.json()


def send(text, thread=None):
    params = {"chat_id": CHAT_ID, "text": text}
    if thread:
        params["message_thread_id"] = thread
    return tg("sendMessage", **params)["result"]["message_id"]


def send_private(chat_id, text, keyboard=True, silent=False):
    params = {"chat_id": chat_id, "text": text}
    if keyboard:
        params["reply_markup"] = KEYBOARD
    if silent:
        params["disable_notification"] = True
    return tg("sendMessage", **params)["result"]["message_id"]


def delete(message_id):
    """Удалить своё сообщение; любая ошибка (старше 48 ч, уже удалено) игнорируется."""
    if not message_id:
        return
    try:
        tg("deleteMessage", chat_id=CHAT_ID, message_id=message_id)
    except Exception as e:
        print("delete failed:", e)


def load_state():
    try:
        return json.load(open(STATE_FILE))
    except Exception:
        return {"hash": "", "status": None, "offset": 0}


def save_state(st):
    json.dump(st, open(STATE_FILE, "w"), indent=1)


# ---------- подписчики (хранятся в state.json в зашифрованном виде) ----------
# Репозиторий публичный, поэтому Telegram-ID подписчиков не пишем открытым текстом.
# Ключ шифрования выводится из BOT_TOKEN — отдельный секрет не нужен.

def _fernet():
    from cryptography.fernet import Fernet
    key = base64.urlsafe_b64encode(hashlib.sha256(("subs:" + TOKEN).encode()).digest())
    return Fernet(key)


def load_subs(st):
    blob = st.get("subs")
    if not blob:
        return {}
    try:
        return json.loads(_fernet().decrypt(blob.encode()))
    except Exception as e:
        print("subs decrypt failed:", e)
        return {}


def store_subs(st, subs):
    st["subs"] = _fernet().encrypt(json.dumps(subs, separators=(",", ":")).encode()).decode()


def fetch():
    r = httpx.get(URL, timeout=30)
    r.raise_for_status()
    return r.json()


def day_slots(data, day, group=None, fact_only=False, with_src=False):
    """48 получасовых слотов суток: on / off / maybe. None, если данных нет.

    with_src=True: вернуть (slots, src), где src = "fact" (график ДТЕК)
    или "preset" (прогноз по типовому шаблону).
    """
    group = group or GROUP
    hours, src = None, None
    for ts, groups in data.get("fact", {}).get("data", {}).items():
        if dt.datetime.fromtimestamp(int(ts), TZ).date() == day and group in groups:
            hours, src = groups[group], "fact"
            break
    if hours is None and not fact_only:
        hours = (data.get("preset", {}).get("data", {}).get(group, {})
                 .get(str(day.isoweekday())))
        src = "preset"
    if not hours:
        return (None, None) if with_src else None
    slots = []
    for h in range(1, 25):
        slots += HOUR.get(hours.get(str(h), "yes"), ("on", "on"))
    return (slots, src) if with_src else slots


def fmt(i):
    return f"{i // 2:02d}:{(i % 2) * 30:02d}"


def dur(n):
    h = n / 2
    s = str(int(h)) if h == int(h) else str(h).replace(".", ",")
    return f"{s} год."


def hours_str(x):
    return (str(int(x)) if x == int(x) else f"{x:g}".replace(".", ","))


def group_name(group):
    return group.replace("GPV", "")


def segments(slots):
    segs, start = [], 0
    for i in range(1, 49):
        if i == 48 or slots[i] != slots[start]:
            segs.append((start, i, slots[start]))
            start = i
    return segs


def day_title(day, title):
    return f"{title} ({day:%d.%m} {WEEKDAYS[day.weekday()]})"


def day_text(data, day, title, group=None, mark=False):
    title = day_title(day, title)
    slots, src = day_slots(data, day, group, with_src=True)
    if mark and src == "preset":
        title += " — прогноз"
    if not slots:
        return f"{title}: даних немає"
    lines = []
    for a, b, k in segments(slots):
        end = fmt(b) if b < 48 else "24:00"
        tail = " можливо" if k == "maybe" else ""
        lines.append(f"{ICON[k]} {fmt(a)}–{end} ({dur(b - a)}){tail}")
    off = sum(1 for s in slots if s == "off")
    if off:
        lines.append(f"Без світла: {dur(off)}")
    return f"{title}:\n" + "\n".join(lines)


def full_text(data, group=None, mark=False):
    group = group or GROUP
    today = dt.datetime.now(TZ).date()
    return (f"⚡ Група {group_name(group)}, Київська обл.\n\n"
            + day_text(data, today, "Сьогодні", group, mark) + "\n\n"
            + day_text(data, today + dt.timedelta(days=1), "Завтра", group, mark))


def status_now(data, now):
    """Описание текущего статуса: состояние, длительность, когда сменится, что было до этого."""
    today = now.date()
    y = day_slots(data, today - dt.timedelta(days=1))
    t = day_slots(data, today)
    if not t:
        return None
    n = day_slots(data, today + dt.timedelta(days=1))
    slots = (y or []) + t + (n or [])
    base = len(y or [])
    i = base + now.hour * 2 + (now.minute >= 30)
    cur = slots[i]

    a = i
    while a > 0 and slots[a - 1] == cur:
        a -= 1
    b = i + 1
    while b < len(slots) and slots[b] == cur:
        b += 1

    until = None
    if b < len(slots):
        k = b - base
        until = fmt(k % 48) + (" (завтра)" if k >= 48 else "")
    # длительность показываем, только если известны оба края интервала
    dur_n = (b - a) if (a > 0 and b < len(slots)) else None

    prev_kind = prev_dur = None
    if a > 0:
        prev_kind = slots[a - 1]
        c = a - 1
        while c > 0 and slots[c - 1] == prev_kind:
            c -= 1
        if c > 0:
            prev_dur = a - c

    return {"cur": cur, "until": until, "dur": dur_n,
            "prev_kind": prev_kind, "prev_dur": prev_dur}


def status_text(info):
    cur, until, dur_n = info["cur"], info["until"], info["dur"]
    tail = f" (тривалість {dur(dur_n)})" if dur_n else ""
    if cur == "off":
        s = "🔴 Світла немає"
        if until:
            s += f", увімкнення о {until}"
        return s + tail
    if cur == "on":
        s = "🟢 Світло є"
        if until:
            s += f", відключення о {until}"
        s += tail
        if info["prev_kind"] == "off" and info["prev_dur"]:
            s += f"\nБез світла було {dur(info['prev_dur'])}"
        return s
    return "🟡 Можливе відключення"


# ---------- личные уведомления ----------

def parse_hours(text):
    """'3,5' / '3.5' / '3' / '3,5 год' -> 3.5; None, если это не число в допустимых пределах."""
    t = (text or "").strip().lower().replace(",", ".")
    for suffix in ("годин", "години", "година", "год.", "год", "часов", "часа", "час", "ч.", "ч", "h"):
        if t.endswith(suffix):
            t = t[: -len(suffix)].strip()
            break
    try:
        x = float(t)
    except ValueError:
        return None
    if not (MIN_HOURS <= x <= MAX_HOURS) or x != x:
        return None
    return x


def light_blocks(data, now, need_hours):
    """Промежутки «🟢 світло» длиной от need_hours, которые ещё не закончились.

    Сегодня и завтра: фактический график ДТЕК, а если его ещё нет — прогноз
    (типовой шаблон). «🟡 можливо» светом не считается. Промежуток через полночь
    считается одним целым. Возвращает список (start_dt, end_dt, open_end, forecast):
    open_end=True — дальше графика нет, forecast=True — промежуток (частично) по прогнозу.
    """
    today = now.date()
    slots, fc = [], []
    for k in range(2):
        d = today + dt.timedelta(days=k)
        s, src = day_slots(data, d, PERSONAL_GROUP, with_src=True)
        if not s:
            break                     # дальше дня без данных не идём
        slots += s
        fc += [src == "preset"] * 48
    if not slots:
        return []
    start_of_today = dt.datetime.combine(today, dt.time(), TZ)
    now_i = now.hour * 2 + (now.minute >= 30)
    need = need_hours * 2             # в получасовых слотах

    res, i = [], 0
    while i < len(slots):
        if slots[i] != "on":
            i += 1
            continue
        j = i
        while j < len(slots) and slots[j] == "on":
            j += 1
        if j - i >= need - 1e-9 and j > now_i:
            a = start_of_today + dt.timedelta(minutes=30 * i)
            b = start_of_today + dt.timedelta(minutes=30 * j)
            res.append((a, b, j == len(slots), any(fc[i:j])))
        i = j
    return res


def current_on_block(data, now):
    """Промежуток «🟢 світло», который идёт прямо сейчас: (start_dt, end_dt) или None.
    Учитывает вчерашний день, чтобы свет «с вечера» не считался начавшимся в 00:00."""
    y, t, n = (day_slots(data, now.date() + dt.timedelta(days=k), PERSONAL_GROUP)
               for k in (-1, 0, 1))
    if not t:
        return None
    slots = (y or []) + t + (n or [])
    base = dt.datetime.combine(now.date() - dt.timedelta(days=1 if y else 0), dt.time(), TZ)
    i = int((now - base).total_seconds() // 1800)
    if i >= len(slots) or slots[i] != "on":
        return None
    a = i
    while a > 0 and slots[a - 1] == "on":
        a -= 1
    b = i + 1
    while b < len(slots) and slots[b] == "on":
        b += 1
    return base + dt.timedelta(minutes=30 * a), base + dt.timedelta(minutes=30 * b)


def light_on_alert(data, now, sub):
    """Свет по графику только что включился и продлится от sub['h'] часов?
    Возвращает (start, end) один раз на каждый такой промежуток, иначе None."""
    blk = current_on_block(data, now)
    if not blk:
        return None
    a, e = blk
    if (e - a).total_seconds() < sub["h"] * 3600 - 1:
        return None
    if (now - a).total_seconds() > ALERT_LATE_MIN * 60:
        return None
    key = f"{a:%Y-%m-%dT%H:%M}"
    if key in sub.get("alerted", []):
        return None
    sub["alerted"] = (sub.get("alerted", []) + [key])[-5:]
    return a, e


def send_email(subject, body):
    import smtplib
    from email.message import EmailMessage
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = SMTP_USER, ALERT_EMAIL, subject
    msg.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
        smtp.login(SMTP_USER, SMTP_PASS)
        smtp.send_message(msg)


def block_key(b):
    return f"{b[0]:%Y-%m-%dT%H:%M}/{b[1]:%Y-%m-%dT%H:%M}"


def block_line(b, now):
    a, e, open_end, forecast = b
    n = int((e - a).total_seconds() // 1800)
    def label(t):                     # время внутри дня, к которому относится промежуток
        if t.date() == a.date():
            return fmt(t.hour * 2 + t.minute // 30)
        if t.date() == a.date() + dt.timedelta(days=1) and t.hour == 0 and t.minute == 0:
            return "24:00"
        return f"{fmt(t.hour * 2 + t.minute // 30)} ({t:%d.%m})"
    tail = " і далі (графіка на наступну добу ще немає)" if open_end else ""
    if forecast:
        tail += " — прогноз"
    return f"🟢 {label(a)}–{label(e)} ({dur(n)}){tail}"


def blocks_text(blocks, now):
    by_day = {}
    for b in blocks:
        by_day.setdefault(b[0].date(), []).append(b)
    parts = []
    for d in sorted(by_day):
        title = "Сьогодні" if d == now.date() else "Завтра" if d == now.date() + dt.timedelta(days=1) else f"{d:%d.%m}"
        parts.append(day_title(d, title) + ":\n" + "\n".join(block_line(b, now) for b in by_day[d]))
    return "\n\n".join(parts)


def check_sub(data, now, sub, force=False):
    """Текст уведомления для подписчика или None. Обновляет sub['known']."""
    blocks = light_blocks(data, now, sub["h"])
    cur = {block_key(b) for b in blocks}
    now_key = f"{now:%Y-%m-%dT%H:%M}"
    # известные промежутки, которые ещё не закончились
    known = {k for k in sub.get("known", []) if k.split("/")[1] > now_key}
    added, removed = cur - known, known - cur
    sub["known"] = sorted(cur)
    g, h = group_name(PERSONAL_GROUP), hours_str(sub["h"])

    if blocks and (added or force):
        head = (f"💡 Група {g}: світло від {h} год. поспіль" if not removed or force
                else f"🔔 Графік групи {g} змінився. Світло від {h} год. поспіль")
        return head + "\n\n" + blocks_text(blocks, now)
    if removed and not blocks:
        return f"⚠️ Графік групи {g} змінився: проміжків зі світлом від {h} год. поспіль більше немає."
    if removed:
        return (f"🔔 Графік групи {g} змінився. Світло від {h} год. поспіль\n\n"
                + blocks_text(blocks, now))
    if force:
        return (f"Зараз у графіку групи {g} немає світла від {h} год. поспіль. "
                f"Щойно з’явиться — напишу.")
    return None


def handle_private(m, data, now, subs):
    """Обработка сообщения в личке. Возвращает список (chat_id, text) для отправки."""
    chat = str(m["chat"]["id"])
    text = (m.get("text") or "").strip()
    cmd = text.split()[0].split("@")[0].lower() if text else ""
    g = group_name(PERSONAL_GROUP)
    sub = subs.get(chat)

    if cmd in ("/start", "/help"):
        msg = (f"Привіт! Я стежу за графіком відключень групи {g} (Київська обл.).\n\n"
               f"Натисніть «{BTN_SETUP}» і напишіть, скільки годин світла поспіль вам потрібно "
               f"(від 1 до 10, можна 3,5 або 3.5). Коли в графіку чи в прогнозі на завтра "
               f"з’явиться такий проміжок, я надішлю вам повідомлення. Також повідомлю, "
               f"якщо графік групи {g} зміниться.\n\n"
               f"Відповідаю із затримкою до кількох хвилин.")
        if sub and sub.get("h"):
            msg += f"\n\nЗараз сповіщення увімкнені: від {hours_str(sub['h'])} год."
        return [(chat, msg)]

    if text == BTN_SETUP or cmd == "/notify":
        subs.setdefault(chat, {})["wait"] = True
        return [(chat, "Скільки годин світла поспіль чекати?\n"
                       "Напишіть число від 1 до 10, наприклад: 3,5 або 3.5")]

    if text == BTN_OFF or cmd in ("/stop", "/off"):
        subs.pop(chat, None)
        return [(chat, "🔕 Сповіщення вимкнено. Увімкнути знову — кнопка "
                       f"«{BTN_SETUP}».")]

    if text == BTN_GRAPH or cmd in ("/today", "/grafik"):
        return [(chat, full_text(data, PERSONAL_GROUP, mark=True))]

    if cmd == "/id":
        return [(chat, f"Ваш Telegram ID: {chat}")]

    if cmd == "/status":
        if sub and sub.get("h"):
            return [(chat, f"Сповіщення увімкнені: світло від {hours_str(sub['h'])} год. поспіль, група {g}.")]
        return [(chat, "Сповіщення вимкнені.")]

    x = parse_hours(text)
    if x is not None:
        sub = subs.setdefault(chat, {})
        sub.update({"h": x, "wait": False, "known": []})
        out = [(chat, f"✅ Готово! Напишу, коли в графіку групи {g} буде світло "
                      f"від {hours_str(x)} год. поспіль.")]
        first = check_sub(data, now, sub, force=True)
        if first:
            out.append((chat, first))
        return out

    if sub and sub.get("wait"):
        return [(chat, "Не зрозумів число 🙂 Напишіть від 1 до 10, наприклад: 3,5 або 3.5")]
    return [(chat, f"Натисніть «{BTN_SETUP}», щоб отримувати сповіщення про світло.")]


def send_private_batch(outbox, subs):
    for chat, text in outbox:
        try:
            send_private(int(chat), text)
        except FloodWait:
            print("flood wait — личные сообщения отложены")
            return False
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            print("private send failed:", code)
            if code in (400, 403):   # бот заблокирован / чат удалён — отписываем
                subs.pop(chat, None)
        except Exception as e:
            print("private send failed:", e)
        time.sleep(0.05)
    return True


def sched_sig(data, now):
    """Отпечаток графика PERSONAL_GROUP на сегодня и завтра: {дата: 48 символов}."""
    code = {"on": "1", "off": "0", "maybe": "?"}
    sig = {}
    for k in range(2):
        d = now.date() + dt.timedelta(days=k)
        s = day_slots(data, d, PERSONAL_GROUP)
        if s:
            sig[d.isoformat()] = "".join(code[x] for x in s)
    return sig


def notify_personal(data, st, now):
    # 1) изменился ли график группы (сравниваем только даты, известные и раньше, —
    #    поэтому смена суток в полночь изменением не считается)
    new_sig = sched_sig(data, now)
    old_sig = st.get("p_sched")
    changed = bool(old_sig) and any(d in old_sig and old_sig[d] != v
                                    for d, v in new_sig.items())
    st["p_sched"] = new_sig

    subs = load_subs(st)
    if not subs:
        return
    sched_text = full_text(data, PERSONAL_GROUP, mark=True) if changed else None
    outbox, emails = [], []
    for chat, sub in subs.items():
        if not sub.get("h"):
            continue
        before = list(sub.get("known", []))
        try:
            text = check_sub(data, now, sub)
        except Exception as e:
            print("check_sub failed:", e)
            continue
        if changed:
            text = ((text + "\n\n" + sched_text) if text else
                    f"🔔 Графік групи {group_name(PERSONAL_GROUP)} змінився\n\n" + sched_text)
        if text:
            outbox.append((chat, text, before))
        try:
            on = light_on_alert(data, now, sub)
        except Exception as e:
            print("light_on_alert failed:", e)
            on = None
        if on:
            a, e = on
            n = int((e - a).total_seconds() // 1800)
            if e.date() > a.date() and e.time() == dt.time():
                end = "24:00"
            else:
                end = f"{e:%H:%M}" + (" (завтра)" if e.date() > a.date() else "")
            alert = (f"💡 Світло увімкнулося! Група {group_name(PERSONAL_GROUP)}\n"
                     f"🟢 {a:%H:%M}–{end} ({dur(n)}) — за графіком")
            outbox.append((chat, alert, None))
            if chat == ALERT_CHAT_ID and SMTP_USER and SMTP_PASS and ALERT_EMAIL:
                emails.append((f"{ALERT_SUBJECT}: світло {a:%H:%M}–{end}, {dur(n)}", alert))
    # сохраняем «уже отправлено» ДО отправки — лучше пропустить, чем заспамить
    store_subs(st, subs)
    save_state(st)
    for n, (chat, text, before) in enumerate(outbox):
        try:
            send_private(int(chat), text)
        except FloodWait:
            print("flood wait — личные уведомления отложены")
            for c, _, b in outbox[n:]:            # не доставлено — повторим позже
                if c in subs and b is not None:
                    subs[c]["known"] = b
            break
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            print("personal notify failed:", code)
            if code in (400, 403):
                subs.pop(chat, None)
            elif code >= 500 and chat in subs and before is not None:
                subs[chat]["known"] = before
        except Exception as e:
            print("personal notify failed:", e)
        time.sleep(0.05)
    store_subs(st, subs)
    for subject, body in emails:
        try:
            send_email(subject, body)
        except Exception as e:
            print("email failed:", type(e).__name__)   # без подробностей — там может быть логин


def handle_commands(data, st, now):
    ups = tg("getUpdates", offset=st.get("offset", 0), timeout=0,
             allowed_updates=["message"])["result"]
    todo = {}
    subs = load_subs(st)
    outbox = []
    for u in ups:
        st["offset"] = u["update_id"] + 1
        m = u.get("message") or {}
        chat = m.get("chat", {})
        if chat.get("type") == "private":
            try:
                outbox += handle_private(m, data, now, subs)
            except Exception as e:
                print("private handling failed:", e)
            continue
        if chat.get("id") != CHAT_ID:
            continue
        words = (m.get("text") or "").split()
        cmd = words[0].split("@")[0].lower() if words else ""
        if cmd in ("/today", "/grafik", "/now"):
            kind = "now" if cmd == "/now" else "today"
            todo[(kind, m.get("message_thread_id"))] = None  # одинаковые команды = один ответ

    store_subs(st, subs)
    save_state(st)  # offset сохраняем ДО отправки, чтобы сбой не вызвал повторных ответов

    if outbox:
        send_private_batch(outbox, subs)
        store_subs(st, subs)

    new_ids = []
    for kind, thread in todo:
        try:
            if kind == "today":
                mid = send(full_text(data), thread)
            else:
                info = status_now(data, now)
                mid = send(status_text(info) if info else "Даних немає", thread)
            new_ids.append(mid)
        except FloodWait:
            print("flood wait — остальные ответы пропущены")
            break
        except Exception as e:
            print("send failed:", e)
        time.sleep(1.5)

    if new_ids:  # прошлые ответы бота на команды удаляем
        for old_id in st.get("reply_msgs", []):
            delete(old_id)
        st["reply_msgs"] = new_ids


def main():
    st = load_state()
    if st.get("blocked_until", 0) > time.time():
        print("Telegram просит подождать (flood wait) — запуск пропущен")
        return
    data = fetch()
    now = dt.datetime.now(TZ)

    try:
        handle_commands(data, st, now)
    except Exception as e:
        print("commands failed:", e)

    # 1) график изменился
    text = full_text(data)
    h = hashlib.md5(text.encode()).hexdigest()
    if h != st.get("hash"):
        prev_hash = st.get("hash")
        st["hash"] = h
        save_state(st)  # «график отправлен» фиксируем ДО отправки: лучше пропустить, чем засыпать чат
        new_id = None
        try:
            new_id = send("🔔 Графік оновлено\n\n" + text, THREAD_ID)
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            print("schedule send failed:", code)
            if code == 429 or code >= 500:  # точно не доставлено — повторим на следующем запуске
                st["hash"] = prev_hash
                save_state(st)
        except FloodWait:  # Telegram просит подождать: не доставлено, повторим после паузы
            print("schedule send: flood wait")
            st["hash"] = prev_hash
            save_state(st)
        except Exception as e:  # таймаут и т.п.: неясно, дошло ли — повтор не делаем
            print("schedule send failed:", e)
        if new_id:
            delete(st.get("schedule_msg"))  # предыдущее такое же сообщение — убираем
            st["schedule_msg"] = new_id
            save_state(st)

    # 2) свет по графику включился / выключился
    try:
        info = status_now(data, now)
        if info and info["cur"] in ("on", "off") and info["cur"] != st.get("status"):
            if st.get("status") is not None:
                new_id = send(status_text(info), THREAD_ID)
                delete(st.get("status_msg"))
                st["status_msg"] = new_id
            st["status"] = info["cur"]
    except Exception as e:
        print("status failed:", e)

    # 3) личные уведомления по группе PERSONAL_GROUP
    try:
        notify_personal(data, st, now)
    except Exception as e:
        print("personal notify failed:", e)

    if FLOOD_UNTIL:
        st["blocked_until"] = FLOOD_UNTIL
    save_state(st)


if __name__ == "__main__":
    main()
