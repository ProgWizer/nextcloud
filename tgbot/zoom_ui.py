"""Private Telegram controls for one authorized Zoom RTMS capture."""

import logging

from aiogram import F, Router
from aiogram.filters import Command

import conference_workflow as flow
import display_dates
import history_ui
import material_ui as ui
import nextcloud_objects as nc
import workflow_store as store
import zoom_jobs as jobs
from miniapp_tools import running_in_cabinet

router = Router(name="zoom")
START = ("Откройте приложение транскрибатора в этой встрече Zoom и запустите RTMS. "
         "Если Zoom запросит разрешение, организатор должен подтвердить доступ.")


def controls(run):
    return ui.markup([[ui.button("Статус Zoom", f"zr:status:{run}"),
                       ui.button("Отменить запись", f"zr:cancel:{run}")]])


@router.message(Command("zoom"))
async def entry(message):
    user = message.from_user.id if message.from_user else None
    if not history_ui.allowed(message, user):
        return
    try:
        jobs.spool()
        jobs.operator(user)
        parts = message.text.split()
        if len(parts) == 1:
            if running_in_cabinet.get():
                runs = await jobs.recent(user)
                rows = [[ui.button(display_dates.moment(row["created_ms"] / 1000)
                                   + " · " + row["project"], "zr:status:" + row["id"])] for row in runs]
                await message.answer("Последние запросы Zoom" if rows else "Запросов Zoom пока нет.",
                                     reply_markup=ui.markup(rows) if rows else None)
                return
            await message.answer("Отправьте /zoom и ссылку на встречу, чтобы выбрать номер проекта.")
            return
        meeting = jobs.meeting_id(parts[1])
        if len(parts) == 2:
            await flow.account(user)
            boards = await nc.list_boards(include_readonly=True)
            listing = "\n".join(f'{board["id"]} — {str(board["title"])[:80]}' for board in boards[:25])
            await message.answer("Отправьте /zoom, ссылку на встречу и номер проекта.\n\n"
                                 + (listing or "Доступных проектов нет."), parse_mode=None)
            return
        if len(parts) != 3 or not parts[2].isascii() or not parts[2].isdigit() or len(parts[2]) > 12:
            raise ValueError("Отправьте /zoom, ссылку на встречу и номер проекта.")
        token, board = await jobs.stage(user, meeting, int(parts[2]))
        await message.answer(
            f'Проект «{board["title"]}»\nВстреча Zoom {meeting}\n\n'
            "После подтверждения бот будет ждать разрешённый поток 10 минут. "
            "Готовая запись поступит в транскрибатор после завершения потока Zoom.",
            parse_mode=None, reply_markup=ui.markup([[
                ui.button("Подтвердить запись", f"o:confirm:{token}"),
                ui.button("Отмена", f"o:cancel:{token}"),
            ]]),
        )
    except ValueError as exc:
        await message.answer(str(exc), parse_mode=None)
    except Exception as exc:
        logging.warning("Zoom preview unavailable (%s)", type(exc).__name__)
        await message.answer("Не удалось проверить личный аккаунт или проект. Проверьте /account.")


async def confirm(query, claimed, token):
    user = query.from_user.id
    if not history_ui.allowed(query.message, user):
        store.finish_object_action(token, "cancelled")
        return
    try:
        run = await jobs.confirm(user, claimed, token, cabinet=running_in_cabinet.get())
    except ValueError as exc:
        store.finish_object_action(token, "cancelled")
        await query.message.answer(str(exc), parse_mode=None)
    except Exception as exc:
        store.finish_object_action(token, "cancelled")
        logging.warning("Zoom confirmation unavailable (%s)", type(exc).__name__)
        await query.message.answer("Не удалось подтвердить запись Zoom.")
    else:
        await query.message.answer(START, reply_markup=controls(run))


@router.callback_query(F.data.startswith("zr:"))
async def callback(query):
    user = query.from_user.id
    if not history_ui.allowed(query.message, user):
        await query.answer("Нет доступа.", show_alert=True)
        return
    await query.answer()
    try:
        _, action, ident = query.data.split(":")
        row, run = await jobs.own_run(user, ident)
        status = jobs.read_status(run)
        if row["material_id"]:
            text = "Запись передана в транскрибатор. Откройте «Мои материалы»."
        elif row["state"] == "failed" or status.get("phase") == "failed":
            text = jobs.ERRORS.get(row["failure"] or status.get("reason"), jobs.ERRORS["connection"])
        elif action == "cancel":
            jobs.fail(row, run, "cancelled")
            text = "Запрос отменён. Если поток ещё идёт, остановите его в Zoom."
        else:
            text = {"connecting": "Zoom разрешил поток. Подключаюсь к серверу аудио.",
                    "recording": "Получаю звук Zoom. Завершите поток в Zoom, чтобы сохранить запись.",
                    "ready": "Проверяю запись перед отправкой в очередь."}.get(status.get("phase"), START)
        await query.message.answer(text, reply_markup=controls(ident))
    except ValueError as exc:
        await query.message.answer(str(exc), parse_mode=None)
    except Exception as exc:
        logging.warning("Zoom status unavailable (%s)", type(exc).__name__)
        await query.message.answer("Не удалось проверить статус записи Zoom.")
