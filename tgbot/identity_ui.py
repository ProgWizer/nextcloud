"""Private-chat account linking and a gate before access to personal data."""
import asyncio
import logging
import time

from aiogram import BaseMiddleware, F, Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, LinkPreviewOptions

import admin_login
import identity
import material_ui as ui
import workflow_store as store
from miniapp_tools import running_in_cabinet

router = Router(name="identity")
LOGIN_PROMPT = "Введите логин Nextcloud:"
PASSWORD_PROMPT = "Введите пароль Nextcloud ответом на это сообщение. Бот удалит ваш ответ."


def keyboard():
    return ui.markup([[ui.button("Войти", "a:request")],
                      [ui.button("Проверить подключение", "a:status")],
                      [ui.button("Отключить доступ бота", "a:disconnect")],
                      [ui.button("Полностью отвязать Telegram", "a:unlink")],
                      [ui.button(ui.HOME, "m:home")]])


async def show(message, user):
    saved = identity.binding(user)
    text = ("Личный Nextcloud\n\n" +
            (f'Сохранён аккаунт: {saved["display_name"]}.\n' if saved else "") +
            "Проекты и файлы доступны в рамках прав этого аккаунта.")
    markup = keyboard()
    if running_in_cabinet.get():
        with store._connect() as db:
            pending = db.execute("""SELECT id FROM identity_flows WHERE telegram_id=? AND chat_id=0
                AND state IN ('pending','polling','verifying','preview') AND created_at>=?
                ORDER BY created_at DESC LIMIT 1""", (user, int(time.time()) - 1200)).fetchone()
        if pending:
            markup.inline_keyboard.insert(0, [ui.button("Продолжить вход", "a:check:" + pending["id"])])
    await message.answer(text, reply_markup=markup, parse_mode=None)


class IdentityMiddleware(BaseMiddleware):
    async def __call__(self, handler, update, data):
        event = update.message or update.callback_query
        if not event or not event.from_user:
            return await handler(update, data)
        user = event.from_user.id
        message = event.message if update.callback_query else event
        if not ui.authorized(user):
            return await handler(update, data)
        if not message or message.chat.type != "private" or message.chat.id != user:
            if message:
                await message.answer("Для личных материалов и подключения Nextcloud откройте личный чат с ботом.")
            if update.callback_query:
                await event.answer()
            return None
        command = ((event.text or "").split()[0].split("@")[0] if not update.callback_query and event.text else "")
        callback = event.data or "" if update.callback_query else ""
        public = ((not update.callback_query and (command == "/admin" or admin_login.is_login_reply(message, event.bot.id))) or command in {"/start", "/help", "/status", "/cancel", "/account", "/cabinet", "/login"} or
                  (not update.callback_query and event.text in {ui.HOME, ui.HELP, ui.MORE, ui.MAIN_MENU}) or
                  callback.startswith("m:section:") or
                  callback.startswith("a:") or callback in {"m:home", "m:help", "m:diagnostics", "m:cancel"})
        with identity.acting_as(user):
            if not public:
                try:
                    await identity.validate_current()
                except Exception as exc:
                    logging.warning("Personal access not confirmed (%s)", type(exc).__name__)
                    if update.callback_query:
                        await event.answer("Личный доступ не подтверждён.")
                    await message.answer("Чтобы открыть записи и задачи, подключите личный Nextcloud.",
                                         reply_markup=ui.markup([[ui.button("Подключить Nextcloud", "a:account")],
                                                                 [ui.button("В главное меню", "m:home")]]))
                    return None
            return await handler(update, data)


def allowed(message, user):
    return bool(message and message.chat.type == "private" and message.chat.id == user and ui.authorized(user))


def is_credential_reply(message, bot_id):
    if not message or not message.from_user or message.chat.type != "private" or message.chat.id != message.from_user.id:
        return False
    prompt = message.reply_to_message
    return bool(prompt and prompt.from_user and prompt.from_user.id == bot_id
                and prompt.text in {LOGIN_PROMPT, PASSWORD_PROMPT})


async def browser_login(message, user, *, cabinet=False):
    if not cabinet:
        await message.answer(
            "Подключитесь к корпоративной сети на устройстве, где будете открывать Nextcloud. "
            "Вне офиса включите корпоративный VPN. Если его нет, используйте /login request UID для заявки администратору.",
            reply_markup=ui.markup([[ui.button("Сеть подключена — открыть вход", "a:ready")]]))
        return
    await issue_login_link(message, user, cabinet=True)


async def issue_login_link(message, user, *, cabinet=False):
    flow = await identity.start_flow(user, 0 if cabinet else message.chat.id)
    instructions = (
        "Введите учётные данные только на странице Nextcloud. Не отправляйте их в Telegram. "
        "После входа подтвердите найденный аккаунт. Ссылка действует 20 минут."
    )
    if not cabinet:
        instructions += (
            "\n\nЕсли кнопка не открывается, скопируйте адрес в браузер рабочего устройства. "
            "Не пересылайте ссылку другим людям.\n" + flow["login_url"]
        )
    await message.answer(
        instructions, parse_mode=None, link_preview_options=LinkPreviewOptions(is_disabled=True),
        reply_markup=ui.markup([
            [InlineKeyboardButton(text="Войти в Nextcloud", url=flow["login_url"])],
            [ui.button("Проверить вход", "a:check:" + flow["id"])]]))


@router.message(Command("start"))
async def start_login(message):
    from aiogram.dispatcher.event.bases import SkipHandler

    if not message.from_user or not allowed(message, message.from_user.id):
        raise SkipHandler
    saved = identity.binding(message.from_user.id)
    if saved and saved["status"] == "active":
        raise SkipHandler
    await message.answer("Подключите свой аккаунт Nextcloud, чтобы открыть проекты и материалы.",
                         reply_markup=ui.markup([[ui.button("Войти", "a:request")]]))


@router.message(Command("login"))
async def login_command(message):
    if message.from_user and allowed(message, message.from_user.id):
        await admin_login.prompt(message)


@router.message(Command("admin"))
async def admin_command(message):
    if message.from_user and allowed(message, message.from_user.id) and message.from_user.id in admin_login.admins():
        await admin_login.list_requests(message)


@router.message(F.reply_to_message.text == admin_login.PROMPT)
async def login_reply(message):
    if (message.from_user and allowed(message, message.from_user.id)
            and admin_login.is_login_reply(message, message.bot.id)):
        await admin_login.submit(message, message.from_user.id, (message.text or "").strip())


async def credential_reply(message, authorized):
    # Intercept replies to prompts sent by older versions before receipt storage.
    try:
        await message.delete()
    except Exception as exc:
        logging.warning("Could not delete legacy credential reply (%s)", type(exc).__name__)
    if authorized:
        await message.answer("Ввод в чате отключён. Удалите ответ, если он остался, и откройте /login.")


@router.message(Command("account"))
async def account_command(message):
    if message.from_user and allowed(message, message.from_user.id):
        await show(message, message.from_user.id)


@router.callback_query(F.data.startswith("a:"))
async def callback(query):
    cabinet = running_in_cabinet.get()
    user = query.from_user.id
    if not allowed(query.message, user):
        await query.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await query.answer()
    parts = query.data.split(":")
    try:
        action = parts[1]
        if action in {"approve", "reject"}:
            if user in admin_login.admins() and not cabinet and len(parts) == 3:
                await admin_login.decide(query.message, parts[2], action == "approve")
        elif action == "request" and not cabinet:
            await admin_login.prompt(query.message)
        elif action in {"login", "start"}:
            await browser_login(query.message, user, cabinet=cabinet)
        elif action == "ready" and not cabinet:
            await issue_login_link(query.message, user)
        elif action == "check":
            flow = identity.flow(parts[2], user)
            if not flow:
                raise identity.IdentityError("Вход истёк. Начните подключение заново.")
            if flow["state"] == "preview":
                await preview(query.message, flow)
            else:
                pending = flow["state"] in {"pending", "polling", "verifying"}
                await query.message.answer("Ожидаю вход в браузере." if pending else "Вход завершён или прерван. Начните вход заново.",
                    reply_markup=ui.markup([[ui.button("Проверить вход", "a:check:" + flow["id"])]])
                    if cabinet and pending else keyboard() if cabinet else None)
        elif action == "confirm":
            restored = await identity.confirm_flow(parts[2], user)
            from project_wiki import wake
            wake()
            store.clear_edit_request(user)
            store.cancel_ready_actions(user)
            note = " Сохранённые материалы и черновики доступны в этом Telegram." if restored else ""
            await query.message.answer("Личный аккаунт подключён. Можно открыть проекты и материалы." + note, reply_markup=ui.menu_keyboard())
        elif action == "disconnect":
            saved = identity.binding(user)
            if not saved or saved["status"] != "active":
                raise identity.IdentityError("Активного подключения нет. Для смены Telegram выберите «Полностью отвязать Telegram».")
            await query.message.answer(f'Отключить доступ бота к аккаунту {saved["display_name"]}? Материалы сохранятся.',
                                       reply_markup=ui.markup([[ui.button("Отключить", f'a:revoke:{saved["revision"]}')],
                                                              [ui.button("Отменить", "a:status")]]))
        elif action == "revoke":
            with identity.acting_as(user):
                credential = identity.credentials()
            if not identity.disconnect(user, int(parts[2])):
                raise identity.IdentityError("Подключение уже изменилось.")
            store.clear_edit_request(user)
            store.cancel_ready_actions(user)
            try:
                await identity.revoke(credential)
                note = "Ключ приложения отозван в Nextcloud."
            except Exception:
                note = "Отзыв ключа на сервере не подтверждён. Его можно удалить в Nextcloud: личные настройки → безопасность."
            await query.message.answer("Доступ бота отключён. Привязка Telegram сохранена. " + note, reply_markup=keyboard())
        elif action == "unlink":
            saved = identity.binding(user)
            if not saved:
                raise identity.IdentityError("К этому Telegram не привязан аккаунт Nextcloud.")
            await query.message.answer(
                f'Полностью отвязать Telegram от аккаунта {saved["uid"]}?\n\n'
                "Доступ из этого Telegram будет закрыт. Материалы и черновики сохранятся. "
                "Чтобы открыть их в другом Telegram, подключите там этот же аккаунт Nextcloud. "
                "Ожидающие подтверждения действий будут отменены.",
                reply_markup=ui.markup([[ui.button("Подтвердить полную отвязку", f'a:release:{saved["revision"]}')],
                                        [ui.button("Отменить", "a:account")]]), parse_mode=None)
        elif action == "release":
            saved = identity.binding(user)
            credential = None
            if saved and saved["status"] == "active":
                try:
                    with identity.acting_as(user):
                        credential = identity.credentials()
                except identity.IdentityError:
                    pass
            if not identity.unlink(user, int(parts[2])):
                raise identity.IdentityError("Привязка уже изменилась. Откройте /account заново.")
            from review_ui import _deck_edit_requests
            _deck_edit_requests.pop(user, None)
            note = ""
            if saved and saved["status"] == "active" and not credential:
                note = " Удалите старый ключ приложения в Nextcloud: личные настройки → безопасность."
            if credential:
                try:
                    await identity.revoke(credential)
                except Exception:
                    note = " Отзыв ключа в Nextcloud не подтверждён; удалите его в личных настройках → безопасность."
            await query.message.answer(
                "Telegram полностью отвязан. Материалы и черновики сохранены. "
                "Теперь можно подключить этот аккаунт Nextcloud в другом Telegram через /account." + note,
                reply_markup=keyboard())
        elif action == "status":
            with identity.acting_as(user):
                await identity.validate_current()
            await query.message.answer("Личный доступ подтверждён.", reply_markup=keyboard())
        else:
            await show(query.message, user)
    except (ValueError, identity.IdentityError) as exc:
        await query.message.answer(str(exc), reply_markup=keyboard(), parse_mode=None)
    except Exception as exc:
        logging.warning("Account operation failed (%s)", type(exc).__name__)
        await query.message.answer("Не удалось завершить подключение. Проверьте доступность Nextcloud и откройте /account.",
                                   reply_markup=keyboard())


async def preview(message, flow):
    await message.answer(f'Найден аккаунт: {flow["display_name"]} ({flow["uid"]})\n'
                         f'Сервер: {flow["server"]}\n\nСвязать его с вашим Telegram?',
                         reply_markup=ui.markup([[ui.button("Подтвердить аккаунт", "a:confirm:" + flow["id"])],
                                                [ui.button("Начать заново", "a:start")]]), parse_mode=None)


async def serve(bot, allowed_user_ids):
    while True:
        identity.expire_flows()
        with store._connect() as db:
            verifying = db.execute("SELECT * FROM identity_flows WHERE state='verifying' ORDER BY created_at LIMIT 1").fetchone()
        job = dict(verifying) if verifying else identity.claim_pending()
        if not job:
            await asyncio.sleep(2)
            continue
        if job["telegram_id"] not in allowed_user_ids():
            identity.fail_flow(job["id"])
            continue
        try:
            if job["state"] != "verifying":
                if not await identity.poll_once(job):
                    continue
                job = identity.flow(job["id"], job["telegram_id"])
            if job and await identity.verify_flow(job) and job["chat_id"]:
                completed = identity.flow(job["id"], job["telegram_id"])
                class Reply:
                    async def answer(self, text, **kwargs):
                        await bot.send_message(completed["chat_id"], text, **kwargs)
                try:
                    await preview(Reply(), completed)
                except Exception as exc:
                    logging.warning("Account preview notification unavailable (%s)", type(exc).__name__)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.warning("Personal login check failed (%s)", type(exc).__name__)
            identity.fail_flow(job["id"])
            if job["chat_id"]:
                try:
                    await bot.send_message(job["chat_id"], "Подключение Nextcloud не завершилось. Начните вход заново через /account.")
                except Exception:
                    pass
