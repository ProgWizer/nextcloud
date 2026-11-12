"""Private-chat account linking and a gate before access to personal data."""
import asyncio
import logging
import time

from aiogram import BaseMiddleware, F, Router
from aiogram.filters import Command
from aiogram.types import ForceReply, InlineKeyboardButton

import identity
import material_ui as ui
import workflow_store as store
from miniapp_tools import running_in_cabinet

router = Router(name="identity")
LOGIN_PROMPT = "Введите логин Nextcloud:"
PASSWORD_PROMPT = "Введите пароль Nextcloud ответом на это сообщение. Бот удалит ваш ответ."
_login_prompts = {}


def keyboard():
    login = [] if running_in_cabinet.get() else [[ui.button("Войти по логину и паролю", "a:login")]]
    return ui.markup([*login, [ui.button("Войти через браузер", "a:start")],
                      [ui.button("Проверить подключение", "a:status")],
                      [ui.button("Отключить доступ бота", "a:disconnect")],
                      [ui.button("Полностью отвязать Telegram", "a:unlink")],
                      [ui.button(ui.HOME, "m:home")]])


async def show(message, user):
    saved = identity.binding(user)
    text = ("Личный Nextcloud\n\n" +
            (f'Сохранён аккаунт: {saved["display_name"]} ({saved["uid"]}).\n' if saved else "") +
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
        if command in {"/start", "/cancel", "/account"} or callback in {"m:home", "m:cancel"}:
            _login_prompts.pop(user, None)
        public = (command in {"/start", "/help", "/status", "/cancel", "/account", "/cabinet", "/login"} or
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


async def prompt_login(message, user, login=None):
    prompt = await message.answer(LOGIN_PROMPT if login is None else PASSWORD_PROMPT,
                                  reply_markup=ForceReply(force_reply=True))
    _login_prompts[user] = (prompt.message_id, time.monotonic() + 300, login)


@router.message(Command("login"))
async def login_command(message):
    if not message.from_user:
        return
    user = message.from_user.id
    if allowed(message, user):
        _login_prompts.pop(user, None)
        await prompt_login(message, user)
    elif message.chat.type == "private":
        await message.answer("Откройте /start и передайте свой Telegram ID администратору.")


async def credential_reply(message, authorized):
    user = message.from_user.id
    password_reply = message.reply_to_message.text == PASSWORD_PROMPT
    if password_reply:
        try:
            if not await message.delete():
                raise RuntimeError("Telegram did not delete the password reply")
        except Exception as exc:
            _login_prompts.pop(user, None)
            logging.warning("Could not delete Telegram credential reply (%s)", type(exc).__name__)
            await message.answer("Удалите своё сообщение с паролем и начните заново через /login.")
            return
    if not authorized:
        _login_prompts.pop(user, None)
        return
    pending = _login_prompts.get(user)
    if not pending or pending[0] != message.reply_to_message.message_id:
        await message.answer("Этот запрос входа уже закрыт. Чтобы войти, отправьте /login.")
        return
    _, expires, login = _login_prompts.pop(user)
    if expires < time.monotonic():
        await message.answer("Время входа истекло. Начните заново через /login.")
        return
    text = message.text or ""
    if text == "/cancel":
        await message.answer("Вход отменён.")
        return
    if not password_reply:
        login = text.strip()
        if not login or len(login) > 255 or ":" in login or any(ord(char) < 32 for char in login):
            await message.answer("Введите логин одной строкой, ответив на следующий запрос.")
            await prompt_login(message, user)
        else:
            await prompt_login(message, user, login)
        return
    if not text:
        await message.answer("Пароль нужно отправить текстом. Начните заново через /login.")
        return
    try:
        name, uid, restored = await identity.password_login(user, login, text)
        from project_wiki import wake
        wake()
        store.clear_edit_request(user)
        store.cancel_ready_actions(user)
    except identity.IdentityError as exc:
        await message.answer(str(exc), reply_markup=keyboard(), parse_mode=None)
        return
    except Exception as exc:
        logging.warning("Nextcloud password login failed (%s)", type(exc).__name__)
        await message.answer("Не удалось завершить вход. Попробуйте снова через /login.",
                             reply_markup=keyboard())
        return
    note = " Сохранённые материалы и черновики доступны в этом Telegram." if restored else ""
    await message.answer(f"Подключён аккаунт Nextcloud: {name} ({uid}).{note}",
                         reply_markup=ui.menu_keyboard(), parse_mode=None)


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
        if action == "login" and not cabinet:
            _login_prompts.pop(user, None)
            await prompt_login(query.message, user)
        elif action == "start":
            _login_prompts.pop(user, None)
            flow = await identity.start_flow(user, 0 if cabinet else query.message.chat.id)
            await query.message.answer("Откройте Nextcloud и разрешите подключение. Затем здесь появится "
                                       "найденный аккаунт для окончательного подтверждения. Ссылка действует 20 минут.",
                                       reply_markup=ui.markup([
                                           [InlineKeyboardButton(text="Войти в Nextcloud", url=flow["login_url"])],
                                           [ui.button("Проверить вход", "a:check:" + flow["id"])]]))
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
            await query.message.answer(f'Отключить доступ бота к аккаунту {saved["uid"]}? Материалы сохранятся.',
                                       reply_markup=ui.markup([[ui.button("Отключить", f'a:revoke:{saved["revision"]}')],
                                                              [ui.button("Отменить", "a:status")]]))
        elif action == "revoke":
            _login_prompts.pop(user, None)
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
            _login_prompts.pop(user, None)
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
    except identity.IdentityError as exc:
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
