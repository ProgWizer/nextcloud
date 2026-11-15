"""Project summary destination selection, complete preview and explicit publication."""
import json
import logging
import re
import time

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton

import history_ui
import identity
import material_ui as ui
import nextcloud_objects as nc
import project_recordings
import project_summary as summary
import rich_ui
import wiki_sources
import workflow_store as store

router = Router(name="project_summary")
LABEL = "Состояние проекта"


async def boards(message, page=0):
    values = await nc.list_boards(include_readonly=True)
    page = min(max(0, page), max(0, (len(values)-1)//15))
    rows = [[ui.button(str(board.get("title") or board["id"]), f'ps:board:{int(board["id"])}')]
            for board in values[page*15:(page+1)*15]]
    if page:
        rows.append([ui.button("← Назад", f"ps:boards:{page-1}")])
    if (page+1)*15 < len(values):
        rows.append([ui.button("Дальше →", f"ps:boards:{page+1}")])
    rows.append([ui.button(ui.HOME, "m:home")])
    await message.answer("Выберите проектную доску.", reply_markup=ui.markup(rows))


async def show(message, user, board_id):
    values = await nc.list_boards(include_readonly=True)
    board = next((entry for entry in values if int(entry["id"]) == board_id), None)
    if not board:
        raise ValueError("Проект недоступен.")
    saved = summary.mapping(board_id)
    rows = [[ui.button("Текущее состояние", f"ps:source:{board_id}:0"),
             ui.button("Записи проекта", f"ps:recordings:{board_id}:0")]]
    text = "Проект: "+str(board.get("title") or board_id)+"\n"
    if saved:
        try:
            entries, _ = await wiki_sources.catalogue(saved["collective_id"])
            page = next((entry for entry in entries if int(entry["page"]["id"]) == saved["page_id"]), None)
            if page:
                document = await wiki_sources.read(page, await wiki_sources.user_folder())
                rows.insert(0, [InlineKeyboardButton(text="Открыть статью состояния", url=document["url"])])
        except Exception:
            text += "Статья Wiki не прочитана; доступ к её содержимому не подтверждён.\n"
        if saved["card_id"]:
            stacks = await nc.list_stacks(board_id)
            card = next((card for stack in stacks for card in stack.get("cards") or []
                         if card.get("id") == saved["card_id"] and not card.get("deletedAt")), None)
            if card:
                rows.insert(0, [InlineKeyboardButton(text="Открыть обзорную карточку",
                                  url=nc._public_url(f'/apps/deck/#/board/{board_id}/card/{saved["card_id"]}'))])
        text += "Для проекта зарегистрированы статья и обзорная карточка; каждый доступ проверяется отдельно."
    else:
        text += "Статья и обзорная карточка пока не связаны. Выберите Wiki и колонку для первой публикации."
    if (board.get("permissions") or {}).get("PERMISSION_EDIT"):
        if saved and saved["phase"] != "ready":
            rows.append([ui.button("Проверить результат", f"ps:check:{board_id}")])
        elif saved:
            rows.append([ui.button("Обновить сводку", f"ps:refresh:{board_id}")])
        else:
            rows.append([ui.button("Выбрать раздел Wiki", f"ps:wikis:{board_id}:0")])
    else:
        text += "\nДоступ к доске только для чтения."
    rows.append([ui.button(ui.HOME, "m:home")])
    await message.answer(text, reply_markup=ui.markup(rows), parse_mode=None)


async def recordings(message, board_id, page=0):
    from display_dates import moment
    board, items = await project_recordings.view(board_id, ui.authorized)
    page = min(max(0, page), max(0, (len(items)-1)//7))
    rows = []
    for stamp, partial, meeting_name, links in items[page*7:(page+1)*7]:
        date = moment(stamp)
        title = project_recordings._meeting_title(meeting_name)
        meeting = f"{date} — {title}" if title else date
        for caption, url in links:
            button = f"{caption} · {meeting}" + (" · неполная" if partial else "")
            if len(button) > 64:
                button = button[:63] + "…"
            rows.append([InlineKeyboardButton(text=button, url=url)])
    if page:
        rows.append([ui.button("Назад", f"ps:recordings:{board_id}:{page-1}")])
    if (page+1)*7 < len(items):
        rows.append([ui.button("Старые записи", f"ps:recordings:{board_id}:{page+1}")])
    rows.append([ui.button("К проекту", f"ps:board:{board_id}")])
    text = f'Записи проекта «{board.get("title") or board_id}»'
    if not items:
        text += "\n\nДоступных вам записей пока нет."
    await message.answer(text, reply_markup=ui.markup(rows), parse_mode=None)


async def preview(message, user, token, page):
    with store._connect() as db:
        row = db.execute("""SELECT value_json FROM object_actions WHERE token=? AND user_id=?
                          AND kind='project_summary' AND phase='ready' AND created_at>=?""",
                         (token, user, int(time.time())-600)).fetchone()
    if not row:
        raise ValueError("Предпросмотр истёк или уже использован. Откройте сводку заново.")
    value = json.loads(row["value_json"])
    if value["uid"] != identity.credentials().uid:
        raise ValueError("Аккаунт изменился. Откройте новый предпросмотр.")
    saved = summary.mapping(value["board_id"])
    targets = await summary.destinations(value["board_id"], value["collective_id"], value["stack_id"], current=saved)
    if (await summary.sources(value["board_id"]))["version"] != value["source"]["version"]:
        raise ValueError("Источники изменились. Откройте новый предпросмотр.")
    wiki = await summary.wiki_snapshot(targets) if targets["page"] else None
    if wiki != value["wiki"]:
        raise ValueError("Статья изменилась. Откройте новый предпросмотр.")
    card_text = summary.overview(value["source"], summary.wiki_link(targets)) if targets["page"] else \
        ("Обзорная карточка получит реальную ссылку на создаваемую статью Wiki.\n"
         f'Текущих задач: {value["source"]["active_count"]}; завершённых: {value["source"]["done_count"]}; '
         f'без личного исполнителя: {value["source"]["unassigned_count"]}.')
    text = "Управляемая часть статьи\n\n"+value["source"]["text"]+"\n\nОбзорная карточка\n\n"+card_text
    pages = ui.pages(text, 3300)
    page = min(max(0, page), len(pages)-1)
    rows, nav = [], []
    if page:
        nav.append(ui.button("← Назад", f"ps:preview:{token}:{page-1}"))
    if page+1 < len(pages):
        nav.append(ui.button("Дальше →", f"ps:preview:{token}:{page+1}"))
    if nav:
        rows.append(nav)
    rows += [[ui.button("Подтвердить сводку", "o:confirm:"+token)], [ui.button("Отменить", "o:cancel:"+token)]]
    await send_project_page(message, "Предпросмотр сводки", pages, page, rows)


async def send_project_page(message, title, pages, page, rows):
    subtitle = f"Страница {page + 1} из {len(pages)}" if len(pages) > 1 else ""
    content = pages[page]
    plain = re.sub(r"(?m)^#{1,6}\s+", "", content)
    plain = re.sub(r"\[([^\]\n]+)\]\((https?://[^\s()]+)\)", r"\1 — \2", plain)
    text = "\n\n".join(part for part in (title, subtitle, plain) if part)
    await rich_ui.send(message, text, ui.markup(rows),
                       html=rich_ui.reading(title, subtitle, content, links=True))


@router.message(Command("project"))
@router.message(F.text == LABEL)
async def entry_message(message):
    user = message.from_user.id
    if not history_ui.allowed(message, user):
        return
    try:
        history_ui.prepare(user)
        args = message.text.split()[1:] if message.text.startswith("/") else []
        if len(args) > 1:
            raise ValueError("Выберите проект кнопкой или укажите ID: /project 12")
        if args:
            await show(message, user, int(args[0]))
        else:
            await boards(message)
    except ValueError as exc:
        await message.answer(str(exc))
    except Exception as exc:
        logging.warning("Project summary unavailable (%s)", type(exc).__name__)
        await message.answer("Не удалось проверить проект, Wiki и личные права.")


@router.callback_query(F.data.startswith("ps:"))
async def callback(query):
    user = query.from_user.id
    if not history_ui.allowed(query.message, user):
        await query.answer("Нет доступа.", show_alert=True)
        return
    await query.answer()
    parts = query.data.split(":")
    try:
        if parts[1] == "preview":
            await preview(query.message, user, parts[2], int(parts[3]))
            return
        history_ui.prepare(user)
        if parts[1] == "wiki":
            from project_wiki import home_link, wake
            link = await home_link()
            if link:
                await query.message.answer("Общий портал проектов", reply_markup=ui.markup([
                    [InlineKeyboardButton(text="Открыть Wiki в Nextcloud", url=link)]]))
            else:
                wake()
                await query.message.answer("Общий портал проектов ещё готовится или у вашего аккаунта нет доступа.",
                                           reply_markup=ui.markup([[ui.button("Проверить Wiki", "ps:wiki")]]))
        elif parts[1] == "boards":
            await boards(query.message, int(parts[2]))
        elif parts[1] == "board":
            await show(query.message, user, int(parts[2]))
        elif parts[1] == "recordings":
            await recordings(query.message, int(parts[2]), int(parts[3]))
        elif parts[1] == "source":
            source = await summary.sources(int(parts[2]))
            pages = ui.pages(source["text"], 3300)
            page = min(max(0, int(parts[3])), len(pages)-1)
            rows = []
            if page:
                rows.append([ui.button("← Назад", f"ps:source:{parts[2]}:{page-1}")])
            if page+1 < len(pages):
                rows.append([ui.button("Дальше →", f"ps:source:{parts[2]}:{page+1}")])
            rows.append([ui.button("К проекту", f"ps:board:{parts[2]}")])
            await send_project_page(query.message, "Состояние проекта", pages, page, rows)
        elif parts[1] in {"refresh", "check"}:
            bid = int(parts[2])
            saved = summary.mapping(bid)
            if not saved:
                raise ValueError("Выберите раздел Wiki и колонку для первой публикации.")
            if parts[1] == "check":
                await query.message.answer(await summary.reconcile(bid))
                await show(query.message, user, bid)
            else:
                await summary.stage(query.message, user, bid, saved["collective_id"], saved["stack_id"])
        elif parts[1] == "wikis":
            bid, page = int(parts[2]), max(0, int(parts[3]))
            if not any(int(board["id"]) == bid for board in await nc.list_boards()):
                raise ValueError("Нет права редактировать выбранную доску.")
            values = await nc.list_collectives()
            page = min(page, max(0, (len(values)-1)//15))
            rows = [[ui.button(entry["name"], f'ps:stacks:{bid}:{int(entry["id"])}')]
                    for entry in values[page*15:(page+1)*15]]
            if page:
                rows.append([ui.button("← Назад", f"ps:wikis:{bid}:{page-1}")])
            if (page+1)*15 < len(values):
                rows.append([ui.button("Дальше →", f"ps:wikis:{bid}:{page+1}")])
            rows.append([ui.button(ui.HOME, "m:home")])
            await query.message.answer("В какой доступный раздел Wiki публиковать состояние проекта?",
                                       reply_markup=ui.markup(rows))
        elif parts[1] == "stacks":
            bid, cid = int(parts[2]), int(parts[3])
            if not any(int(board["id"]) == bid for board in await nc.list_boards()):
                raise ValueError("Нет права редактировать выбранную доску.")
            stacks = await nc.list_stacks(bid)
            page = min(max(0, int(parts[4]) if len(parts) > 4 else 0), max(0, (len(stacks)-1)//15))
            rows = [[ui.button(str(stack.get("title") or stack["id"]), f'ps:stage:{bid}:{cid}:{int(stack["id"])}')]
                    for stack in stacks[page*15:(page+1)*15]]
            if page:
                rows.append([ui.button("← Назад", f"ps:stacks:{bid}:{cid}:{page-1}")])
            if (page+1)*15 < len(stacks):
                rows.append([ui.button("Дальше →", f"ps:stacks:{bid}:{cid}:{page+1}")])
            rows.append([ui.button(ui.HOME, "m:home")])
            await query.message.answer("В какой колонке создать обзорную карточку?", reply_markup=ui.markup(rows))
        elif parts[1] == "stage":
            await summary.stage(query.message, user, *map(int, parts[2:5]))
        else:
            raise ValueError("Откройте состояние проекта заново.")
    except (ValueError, IndexError, KeyError) as exc:
        await query.message.answer(str(exc) if isinstance(exc, ValueError) else "Откройте состояние проекта заново.")
    except Exception as exc:
        logging.warning("Project summary unavailable (%s)", type(exc).__name__)
        await query.message.answer("Не удалось проверить проект, Wiki или права. Если запись началась, проверьте её результат.")
