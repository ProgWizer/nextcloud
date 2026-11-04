"""Private Telegram controls for the Telemost recorder."""
import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import LinkPreviewOptions

import conference_workflow as flow
import history_ui
import material_ui as ui
import nextcloud_objects as nc
import telemost_jobs as jobs
from telemost_bridge import directory, room_id, write_json
import workflow_store as store

router = Router(name="telemost")


def buttons(run):
    return ui.markup([
        [ui.button("Статус записи", f"tm:status:{run}"), ui.button("Остановить", f"tm:stop:{run}")],
    ])


@router.message(Command("telemost"))
async def entry(message):
    user = message.from_user.id if message.from_user else None
    if not history_ui.allowed(message, user):
        return
    parts = message.text.split()
    try:
        jobs.spool()
        if len(parts) == 1:
            await message.answer("Отправьте /telemost, ссылку на встречу и номер проекта. "
                                 "Чтобы увидеть номера проектов, отправьте /telemost со ссылкой.")
            return
        room_id(parts[1])
        if len(parts) == 2:
            await flow.account(user)
            boards = await nc.list_boards(include_readonly=True)
            listing = "\n".join(f'{board["id"]} — {str(board["title"])[:80]}' for board in boards[:25])
            await message.answer(
                "Отправьте ссылку и номер проекта в одной команде /telemost.\n\n" +
                (listing or "Доступных проектов нет."), parse_mode=None
            )
            return
        if len(parts) != 3 or not parts[2].isascii() or not parts[2].isdigit():
            raise ValueError("Формат команды: /telemost ссылка номер_проекта")
        token, board = await jobs.stage(user, parts[1], int(parts[2]))
        await message.answer(
            f'Проект: {board["title"]}\nВстреча: {parts[1]}\n\n'
            "Бот войдёт гостем и включит штатную запись, когда в звонке появится участник. "
            "После завершения файл поступит в транскрибатор.",
            parse_mode=None, link_preview_options=LinkPreviewOptions(is_disabled=True),
            reply_markup=ui.markup([[ui.button("Подключить и записать", f"o:confirm:{token}"),
                                     ui.button("Отмена", f"o:cancel:{token}")]]),
        )
    except ValueError as error:
        await message.answer(str(error), parse_mode=None)
    except Exception as error:
        logging.warning("Telemost preview unavailable (%s)", type(error).__name__)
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
        _, action, run = query.data.split(":")
        row = await jobs.get_run(user, run)
        path = directory(jobs.spool(), run)
        if row["material_id"]:
            await query.message.answer("Запись передана в транскрибатор. Откройте «Мои материалы».")
            return
        result = jobs.read_status(path)
        if row["state"] == "failed" or result.get("phase") == "failed":
            await query.message.answer(jobs.REASONS.get(row["failure"] or result.get("reason"), jobs.REASONS["browser"]))
            return
        if action == "stop":
            path.mkdir(mode=0o2770, exist_ok=True)
            path.chmod(0o2770)
            write_json(path / "stop.json", {})
            await query.message.answer("Запрошена остановка. Проверьте статус записи.", reply_markup=buttons(run))
        elif action == "status":
            await query.message.answer(jobs.PHASES.get(result.get("phase"), "Ожидаю запуска Chrome."),
                                       reply_markup=buttons(run))
    except ValueError as error:
        await query.message.answer(str(error), parse_mode=None)
    except Exception as error:
        logging.warning("Telemost status unavailable (%s)", type(error).__name__)
        await query.message.answer("Не удалось проверить статус записи.")
