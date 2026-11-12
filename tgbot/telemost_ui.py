"""Private Telegram controls for the Telemost recorder."""
import logging
import json
import time
import re
from datetime import datetime
from zoneinfo import ZoneInfo
import os
from urllib.parse import urlsplit

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command
from aiogram.types import LinkPreviewOptions, InlineKeyboardButton

import conference_workflow as flow
import history_ui
import identity
import material_ui as ui
import nextcloud_objects as nc
import telemost_jobs as jobs
from telemost_bridge import directory, room_id
import workflow_store as store

router = Router(name="telemost")
PAGE_SIZE = 12
PICKER = "telemost_project"
ACTIVE = "Активные встречи"


def links(message):
    text = message.text or message.caption or ""
    urls = re.findall(r"https?://[^\s<>\"']+", text)
    urls += [entity.url for entity in (message.entities or message.caption_entities or []) if entity.url]
    found = []
    for raw in urls:
        value = urlsplit(raw.rstrip(").,;!?"))
        if value.scheme == "https" and value.netloc == "telemost.yandex.ru" and re.fullmatch(r"/j/[0-9]{8,20}", value.path):
            url = "https://telemost.yandex.ru" + value.path
            if url not in found:
                found.append(url)
    return found


def title(row):
    moment = datetime.fromtimestamp(row["created"], ZoneInfo(os.getenv("MEETING_TIMEZONE","Europe/Moscow")))
    return "Телемост · " + moment.strftime("%d.%m %H:%M") + " · " + row["room"][-4:]


def card_text(row):
    status = jobs.read_status(directory(jobs.spool(),row["id"]))
    text = title(row) + "\n"
    if row["state"] == "failed":
        text += jobs.REASONS.get(row["failure"],jobs.REASONS["browser"])
    elif row["state"] in {"queued","submitted"}:
        text += jobs.PHASES.get(status.get("phase"),"Подключаюсь к встрече.")
    else:
        material = store.get_material(row["material_id"],row["user_id"]) if row["material_id"] else None
        if material and material["status"] in {"queued","transcribing","checking","saving","saving_recording"}:
            text += ui.STATUS_LABELS.get(material["status"],"Готовлю расшифровку.")
        else:
            text += "Запись сохранена. Материалы доступны ниже."
        if row.get("partial"):
            text += "\nНеполная запись: сохранена доступная часть. " + jobs.REASONS.get(row.get("capture_reason"),"Запись прервалась.")
    return text + "\nПроект: " + row["project"]


def controls(row):
    rows = []
    if row["state"] in {"queued","submitted"}:
        rows.append([ui.button("Остановить эту запись","tm:stop:"+row["id"])])
    if row["material_id"] and row["state"] not in {"queued","submitted"}:
        rows.append([ui.button("Открыть материалы","m:open:"+row["material_id"])])
    if row["state"] == "done":
        rows.append([ui.button("Привязать к проекту","tm:assign:"+row["id"]+":0"),
                     ui.button("Оставить во входящих","tm:inbox:"+row["id"])])
    rows += [[InlineKeyboardButton(text="Открыть встречу",url="https://telemost.yandex.ru/j/"+row["room"])],
             [ui.button(ACTIVE,"tm:list:0"),ui.button("Все записи","tm:recent:0")]]
    return ui.markup(rows)


async def send_card(message,user,row):
    from miniapp_tools import running_in_cabinet
    row = await jobs.get_run(user,row["id"])
    text=card_text(row)
    sent = await message.answer(text,reply_markup=controls(row),parse_mode=None,
                                link_preview_options=LinkPreviewOptions(is_disabled=True))
    if running_in_cabinet.get():
        return
    with store._connect() as db:
        db.execute("UPDATE telemost_jobs SET status_message_id=?,last_notice=? WHERE id=? AND user_id=?",
                   (sent.message_id,text,row["id"],user))


async def update_cards(bot,allowed):
    with store._connect() as db:
        rows=[dict(row) for row in db.execute(f"""SELECT t.* FROM telemost_jobs t
            WHERE (auto=1 OR status_message_id IS NOT NULL) AND NOT ({jobs.CABINET_ORIGIN})
            ORDER BY created DESC LIMIT 100""")]
    for row in rows:
        if row["user_id"] not in allowed:
            continue
        try:
            with identity.acting_as(row["user_id"]):
                current=identity.credentials()
                if (current.base.rstrip("/"),current.uid)!=(row["server"],row["actor_uid"]):
                    continue
                text=card_text(row)
                if text==row["last_notice"]:
                    continue
                if row["status_message_id"]:
                    await bot.edit_message_text(chat_id=row["user_id"],message_id=row["status_message_id"],
                                                text=text,reply_markup=controls(row),parse_mode=None,
                                                link_preview_options=LinkPreviewOptions(is_disabled=True))
                else:
                    sent=await bot.send_message(row["user_id"],text,reply_markup=controls(row),parse_mode=None,
                                                link_preview_options=LinkPreviewOptions(is_disabled=True))
                    row["status_message_id"]=sent.message_id
                with store._connect() as db:
                    db.execute("UPDATE telemost_jobs SET status_message_id=?,last_notice=? WHERE id=? AND user_id=?",
                               (row["status_message_id"],text,row["id"],row["user_id"]))
        except Exception as error:
            if row["status_message_id"] and any(part in str(error).lower() for part in
                                                ("message to edit not found","message can't be edited")):
                with store._connect() as db:
                    db.execute("UPDATE telemost_jobs SET status_message_id=NULL WHERE id=? AND user_id=?",
                               (row["id"],row["user_id"]))
            logging.warning("Meeting card update deferred (%s)",type(error).__name__)


@router.message(Command("meetings"))
@router.message(F.text == ACTIVE)
async def active_entry(message):
    user=message.from_user.id if message.from_user else None
    if history_ui.allowed(message,user):
        await listing(message,user)


async def listing(message,user,page=0,recent=False,*,compact=False,query=None):
    from miniapp_tools import running_in_cabinet
    rows=await jobs.own_runs(user,active_only=not recent)
    page=min(max(0,page),max(0,(len(rows)-1)//8))
    keyboard=[]
    for row in rows[page*8:(page+1)*8]:
        keyboard.append([ui.button(title(row),"tm:status:"+row["id"])])
        if not compact and row["state"] in {"queued","submitted"}:
            keyboard.append([ui.button("Остановить · "+row["room"][-4:],"tm:stop:"+row["id"])])
    route = "m:active" if compact else "tm:recent" if recent else "tm:list"
    if page:keyboard.append([ui.button("← Назад",f"{route}:{page-1}")])
    if (page+1)*8<len(rows):keyboard.append([ui.button("Дальше →",f"{route}:{page+1}")])
    if running_in_cabinet.get():
        keyboard.append([ui.button("Активные встречи" if recent else "Все записи",
                                   "tm:list:0" if recent else "tm:recent:0")])
    keyboard.append([ui.button("Обновить",f"{route}:{page}"),ui.button("В главное меню" if compact else ui.HOME,"m:home")])
    if compact:
        text = ("Активные записи\n\nНажмите на запись, чтобы проверить статус или остановить её."
                if rows else "Сейчас записей нет. Пришлите ссылку на Телемост, чтобы начать запись.")
    else:
        text = (("Все записи встреч." if recent else "Активные встречи. Остановка действует только на выбранную встречу.")
                if rows else "Активных встреч нет. Отправьте ссылку на Телемост — я подключусь и начну запись.")
    if query:
        await ui.present(query, text, ui.markup(keyboard))
    else:
        await message.answer(text, reply_markup=ui.markup(keyboard), parse_mode=None)


async def project_choices(message,user,run,page=0):
    row=await jobs.get_run(user,run)
    if row["state"]!="done":
        raise ValueError("Сначала дождитесь завершения записи.")
    boards=await nc.list_boards(include_readonly=True)
    page=min(max(0,page),max(0,(len(boards)-1)//12))
    keyboard=[[ui.button(str(board["title"]),f'tm:set_project:{run}:{board["id"]}')]
              for board in boards[page*12:(page+1)*12]]
    if page:keyboard.append([ui.button("← Назад",f"tm:assign:{run}:{page-1}")])
    if (page+1)*12<len(boards):keyboard.append([ui.button("Дальше →",f"tm:assign:{run}:{page+1}")])
    keyboard.append([ui.button("Позже","tm:status:"+run)])
    await message.answer("К какому проекту отнести сохранённую встречу?",reply_markup=ui.markup(keyboard),parse_mode=None)


def buttons(run):
    return ui.markup([
        [ui.button("Статус записи", f"tm:status:{run}"), ui.button("Остановить", f"tm:stop:{run}")],
    ])


def pending(user):
    current = identity.credentials()
    with store._connect() as db:
        rows = db.execute("""SELECT token,value_json,created_at FROM conference_views
            WHERE user_id=? AND server=? AND actor_uid=? ORDER BY created_at DESC,rowid DESC""",
            (user, current.base.rstrip("/"), current.uid)).fetchall()
    for row in rows:
        value = json.loads(row["value_json"])
        if value.get("kind") == PICKER:
            if row["created_at"] < time.time() - 600:
                return None
            return row["token"], value
    return None


def selection(user, token):
    saved = pending(user)
    if store.get_input_mode(user) != "telemost" or not saved or saved[0] != token:
        raise ValueError("Выбор проекта устарел. Отправьте ссылку на встречу Телемоста ещё раз.")
    return saved[1]


async def projects(message, user, token, page=0):
    saved = selection(user, token)
    await flow.account(user)
    boards = [board for board in await nc.list_boards(include_readonly=True)
              if int(board["id"]) in saved["boards"]]
    page = min(max(0, page), max(0, (len(boards) - 1) // PAGE_SIZE))
    rows = [[ui.button(f'{board["title"]} · {board["id"]}', f'tm:project:{token}:{board["id"]}')]
            for board in boards[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]]
    nav = []
    if page:
        nav.append(ui.button("← Назад", f"tm:page:{token}:{page - 1}"))
    if (page + 1) * PAGE_SIZE < len(boards):
        nav.append(ui.button("Дальше →", f"tm:page:{token}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([ui.button("Отменить подключение", f"tm:cancel:{token}")])
    await message.answer(
        "К какому проекту относится встреча? Нажмите кнопку проекта. Затем подтвердите подключение и запись."
        if boards else "Доступных проектов нет. Проверьте права в Nextcloud или отмените подключение.",
        reply_markup=ui.markup(rows), parse_mode=None)


async def choose_project(message, user, token, board_id):
    saved = selection(user, token)
    if board_id not in saved["boards"]:
        raise ValueError("Такого проекта нет в списке. Нажмите кнопку доступного проекта.")
    await preview(message, user, saved["url"], board_id)
    store.set_input_mode(user, None)


async def preview(message, user, url, board_id):
    token, board = await jobs.stage(user, url, board_id)
    await message.answer(
        f'Проект: {board["title"]}\nВстреча: {url}\n\n'
        "После подтверждения бот войдёт в Телемост гостем и начнёт запись, когда в звонке появится участник. "
        "Готовый текст появится в «Моих расшифровках».",
        parse_mode=None, link_preview_options=LinkPreviewOptions(is_disabled=True),
        reply_markup=ui.markup([[ui.button("Подключить и записать", f"o:confirm:{token}"),
                                 ui.button("Отмена", f"o:cancel:{token}")]]))


async def begin(message, user, url):
    from telegram_receipts import text_key
    row,_=await jobs.auto_start(user,url,receipt_key=text_key(message,user)+":"+room_id(url))
    history_ui.prepare(user)
    await send_card(message,user,row)


@router.message(Command("telemost"))
async def entry(message):
    user = message.from_user.id if message.from_user else None
    if not history_ui.allowed(message, user):
        return
    parts = message.text.split()
    try:
        jobs.spool()
        if len(parts) == 1:
            history_ui.prepare(user)
            # Remove previous choices so a number cannot select an earlier link.
            with store._connect() as db:
                db.execute("DELETE FROM conference_views WHERE user_id=? AND json_extract(value_json,'$.kind')=?",
                           (user, PICKER))
            store.set_input_mode(user, "telemost")
            await message.answer("Пришлите ссылку на встречу Телемоста — я сразу подключусь и начну запись. Проект можно выбрать после созвона.",
                                 reply_markup=ui.markup([[ui.button("Отменить подключение", "tm:cancel:wait")]]))
            return
        room_id(parts[1])
        if len(parts) == 2:
            await begin(message, user, parts[1])
            return
        if len(parts) != 3 or not parts[2].isascii() or not parts[2].isdigit() or len(parts[2]) > 12:
            raise ValueError("Формат команды: /telemost ссылка номер_проекта")
        await preview(message, user, parts[1], int(parts[2]))
        store.set_input_mode(user, None)
    except ValueError as error:
        await message.answer(str(error), parse_mode=None)
    except Exception as error:
        logging.warning("Telemost preview unavailable (%s)", type(error).__name__)
        await message.answer("Не удалось проверить личный аккаунт или проект. Проверьте /account.")


@router.message(F.text | F.caption)
async def selection_message(message):
    text = (message.text or message.caption or "").strip()
    user = message.from_user.id if message.from_user else None
    if text.startswith("/") or text in ui.MENU_LABELS:
        raise SkipHandler()
    urls=links(message)
    is_link=bool(urls)
    mode = store.get_input_mode(user)
    looks_like_link = text.startswith(("https://telemost.yandex.ru/", "http://telemost.yandex.ru/"))
    if not is_link and not looks_like_link and mode != "telemost":
        raise SkipHandler()
    if not history_ui.allowed(message, user):
        return
    try:
        if is_link or looks_like_link:
            for url in urls or [text]:
                await begin(message, user, url)
            return
        saved = pending(user)
        if saved and text.isascii() and text.isdigit() and len(text) <= 12:
            await choose_project(message, user, saved[0], int(text))
        elif saved:
            await projects(message, user, saved[0])
        else:
            await message.answer("Пришлите ссылку на встречу Телемоста ещё раз, чтобы выбрать проект.",
                                 reply_markup=ui.markup([[ui.button("Отменить подключение", "tm:cancel:wait")]]))
    except ValueError as error:
        await message.answer(str(error), parse_mode=None)
    except Exception as error:
        logging.warning("Telemost project selection unavailable (%s)", type(error).__name__)
        await message.answer("Не удалось проверить личный аккаунт или проект. Проверьте /account.")


async def confirm(query, claimed, token):
    user = query.from_user.id
    if not history_ui.allowed(query.message, user):
        store.finish_object_action(token, "cancelled")
        return
    try:
        run = await jobs.confirm(user, claimed, token)
    except ValueError as error:
        store.finish_object_action(token, "cancelled")
        await query.message.answer(str(error), parse_mode=None)
    except Exception as error:
        store.finish_object_action(token, "cancelled")
        logging.warning("Telemost start unavailable (%s)", type(error).__name__)
        await query.message.answer("Не удалось подтвердить запуск записи.")
    else:
        await query.message.answer("Запись Телемоста поставлена в очередь подключения.", reply_markup=buttons(run))


@router.callback_query(F.data.startswith("tm:"))
async def callback(query):
    user = query.from_user.id
    if not history_ui.allowed(query.message, user):
        await query.answer("Нет доступа.", show_alert=True)
        return
    await query.answer()
    try:
        parts = query.data.split(":")
        action, run = parts[1:3]
        if action in {"list","recent"}:
            await listing(query.message,user,int(run),recent=action=="recent")
            return
        if action == "assign":
            await project_choices(query.message,user,run,int(parts[3]))
            return
        if action == "set_project":
            await jobs.assign_project(user,run,int(parts[3]))
            await send_card(query.message,user,await jobs.get_run(user,run))
            return
        if action == "inbox":
            await jobs.get_run(user,run)
            await query.message.answer("Встреча остаётся в материалах. Выбрать проект можно позже.")
            return
        if action == "cancel":
            if run != "wait":
                selection(user, run)
            elif store.get_input_mode(user) != "telemost" or pending(user):
                raise ValueError("Этот выбор уже завершён. Отправьте ссылку на встречу Телемоста ещё раз.")
            store.set_input_mode(user, None)
            await query.message.answer("Подключение к встрече отменено.", reply_markup=ui.menu_keyboard())
            return
        if action == "page":
            await projects(query.message, user, run, int(parts[3]))
            return
        if action == "project":
            await choose_project(query.message, user, run, int(parts[3]))
            return
        row = await jobs.get_run(user, run)
        path = directory(jobs.spool(), run)
        if action == "status":
            await send_card(query.message,user,row)
            return
        if row["material_id"] and row["state"] == "done":
            await query.message.answer("Запись в очереди. Готовый текст появится в «Моих расшифровках».")
            return
        result = jobs.read_status(path)
        if row["state"] == "failed" or result.get("phase") == "failed":
            await query.message.answer(jobs.REASONS.get(row["failure"] or result.get("reason"), jobs.REASONS["browser"]))
            return
        if action == "stop":
            if not jobs.request_stop(row):
                await send_card(query.message,user,row)
                return
            await query.message.answer("Запрошена остановка. Проверьте статус записи.", reply_markup=buttons(run))
        elif action == "status":
            await query.message.answer(jobs.PHASES.get(result.get("phase"), "Ожидаю запуска Chrome."),
                                       reply_markup=buttons(run))
    except ValueError as error:
        await query.message.answer(str(error), parse_mode=None)
    except Exception as error:
        logging.warning("Telemost status unavailable (%s)", type(error).__name__)
        await query.message.answer("Не удалось проверить статус записи.")
