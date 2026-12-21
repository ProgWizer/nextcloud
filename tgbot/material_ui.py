"""Phone-friendly navigation and durable material views."""
import asyncio
import logging
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.methods import SendDocument
from aiogram.types import (BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup, WebAppInfo)

from cabinet_config import cabinet_paused, cabinet_url
import rich_ui
import workflow_store as store
from display_dates import moment

router = Router(name='materials')
CARD, MEETING, MATERIALS, HELP, HOME = 'Создать карточку', 'Обработать встречу', 'Мои материалы', 'Помощь', 'Меню'
EVENT = 'Создать событие'
TRANSCRIPTS, RECORDINGS, MORE = 'Мои расшифровки', 'Активные записи', 'Ещё'
MAIN_MENU = 'Главное меню'
TASKS = 'Задачи'
INPUT_PROMPTS = {
    'card': 'Напишите, что нужно сделать, или отправьте голосовое сообщение.\n\n'
            'Например: «Анна, обнови график поставок к пятнице». Сначала я покажу черновик.',
    'event': 'Напишите название, дату и время начала.\n\n'
             'Например: «Обсуждение поставок; начало: завтра в 14:00». '
             'По умолчанию встреча длится час. В черновике можно изменить длительность и выбрать календарь.',
    'meeting': 'Прикрепите аудио или видео. Готовый текст появится в «Моих расшифровках».',
}
PROTOCOL_REGION_UNAVAILABLE = ('OpenAI отклонил запрос из региона, где работает бот. Расшифровка сохранена. '
                               'Администратору нужно проверить условия доступа к генератору.')
PROTOCOL_KEY_UNAVAILABLE = ('OpenAI отклонил ключ API. Расшифровка сохранена. '
                            'Повторите подготовку протокола после замены ключа администратором.')
MENU_LABELS = {CARD, MEETING, MATERIALS, HELP, HOME, EVENT, TRANSCRIPTS, RECORDINGS, MORE, MAIN_MENU, TASKS,
               'Конференции', 'Мне выполнить', 'Мне проверить',
               'Активные встречи',
               'Встречи сегодня', 'Свободное время', 'Спросить Wiki', 'История проектов',
               'Отчёт проектного офиса', 'Отчёт по сотруднику', 'Состояние проекта'}
STATUS_LABELS = {'received':'Получено','queued':'В очереди','transcribing':'Распознаю речь',
                 'connecting':'Подключаюсь к встрече','recording':'Идёт запись',
                 'draft':'Черновик',
                 'checking':'Проверяю текст','passed':'Проверка завершена',
                 'saving':'Сохраняю результаты',
                 'review_queued':'Повторная проверка в очереди',
                 'rechecking':'Повторно проверяю текст',
                 'saving_recording':'Сохраняю запись',
                 'flagged':'Фрагменты скрыты; требуется проверка',
                 'review':'Проверку завершить не удалось','failed':'Обработка прервана',
                 'cancelled':'Отменено'}


def authorized(user_id: int) -> bool:
    if str(user_id) in {part.strip() for part in os.getenv('ALLOWED_TELEGRAM_USER_IDS','').split(',')}:
        return True
    import identity
    return user_id in identity.managed_telegram_ids()


def cabinet_keyboard(material_id=None):
    url = cabinet_url()
    if not url:
        return None
    if material_id:
        url += "?material=" + material_id
    label = "Открыть результат" if material_id else "Открыть кабинет"
    return markup([[InlineKeyboardButton(text=label, web_app=WebAppInfo(url=url))]])


def menu_keyboard() -> ReplyKeyboardMarkup:
    rows = [[KeyboardButton(text=MATERIALS), KeyboardButton(text=RECORDINGS)],
            [KeyboardButton(text=MAIN_MENU)]]
    return ReplyKeyboardMarkup(keyboard=rows,
                               resize_keyboard=True,is_persistent=True,
                               input_field_placeholder='Прикрепите запись или вставьте ссылку')


def button(text: str, callback: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text[:60],callback_data=callback)


def markup(rows: list) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def home_text() -> str:
    return ('Транскрибатор\n\n'
            'Прикрепите аудио или видео для расшифровки. Чтобы записать созвон, пришлите ссылку на Телемост.\n\n'
            'Готовые записи, расшифровки и протоколы находятся в «Моих материалах».')


HELP_COMMANDS = {
    "Начало работы": [("login", "Ввести логин Nextcloud и отправить заявку на вход"),
                      ("account", "Посмотреть или отвязать подключённый аккаунт"),
                      ("start", "Открыть главное меню"), ("help", "Открыть помощь"),
                      ("cancel", "Отменить текущий ввод")],
    "Встречи и записи": [("telemost", "Записать встречу по ссылке"), ("meetings", "Показать активные записи"),
                        ("schedule", "Настроить автозапись из Nextcloud Calendar"),
                        ("conference", "Открыть комнаты и записи Talk"),
                        ("materials", "Открыть записи, расшифровки и протоколы"),
                        ("transcripts", "Открыть расшифровки"), ("reprocess", "Найти записи без расшифровки")],
}


def reference_text() -> str:
    return "Команды бота\n\n" + "\n\n".join(
        title + "\n" + "\n".join(f"/{command} — {meaning}" for command, meaning in rows)
        for title, rows in HELP_COMMANDS.items()
    )


def guide_text() -> str:
    return ("Как пользоваться\n\n"
            "Подключите Nextcloud\nНаберите /login, введите логин и дождитесь подтверждения администратора. "
            "Вход нужен, чтобы открывать свои записи и файлы.\n\n"
            "Расшифруйте готовую запись\nОтправьте голосовое сообщение, аудио, видео, кружок или файл записи. "
            "Бот сам поставит запись в очередь. Результат появится в «Моих материалах».\n\n"
            "Запишите встречу сейчас\nПришлите ссылку Телемоста. Можно добавить название, например «Логистика — план недели». "
            "Следите за статусом в «Активных записях». Когда участники уйдут, бот завершит запись сам. "
            "Для ручной остановки нажмите «Остановить эту запись». Комнаты и записи Nextcloud Talk доступны через /conference.\n\n"
            "Запланируйте запись\nОткройте «Главное меню» → «Автозапись» и включите нужный календарь. "
            "Создайте в Nextcloud Calendar встречу с датой, временем и ссылкой Телемоста. "
            "Положите ссылку в описание, место или поле URL. Бот возьмёт название из события и подключится в указанное время.\n\n"
            "Откройте материалы\nВыберите встречу в «Моих материалах». В «Файлы и ссылки Nextcloud» можно открыть "
            "и скачать сохранённые файлы. Если доступная папка отдела найдена по названию, материалы попадут туда. "
            "Остальные встречи сохраняются во «Входящих».\n\n"
            "Создайте и отредактируйте суммаризацию\nКогда текст готов, нажмите «Создать суммаризацию». "
            "В OpenAI уйдёт проверенная расшифровка. В «Других действиях» можно исправить расшифровку до запуска "
            "или изменить готовую суммаризацию. "
            "Выберите фрагмент, скопируйте его, измените и отправьте в чат. Бот заменит только этот фрагмент в Nextcloud. "
            "Для отмены редактирования используйте /cancel.")


async def show_help_commands(query):
    sections = [rich_ui.heading("Команды бота")]
    for title, rows in HELP_COMMANDS.items():
        sections.extend((rich_ui.heading(title, 3),
                         rich_ui.table([(f"/{command}", meaning) for command, meaning in rows],
                                       ("Команда", "Что делает"))))
    keyboard = markup([[button("Назад к помощи", "m:help")]])
    await present(query, reference_text(), keyboard, html="".join(sections))

def help_keyboard() -> InlineKeyboardMarkup:
    return markup([[button('Как пользоваться', 'm:section:guide'), button('Команды', 'm:section:commands')],
                   [button(MAIN_MENU, 'm:section:more')]])


def help_text() -> str:
    return ('Прикрепите аудио или видео, чтобы получить текст. Для записи созвона пришлите ссылку на Телемост.\n\n'
            'Статус созвона — в «Активных записях», результат — в «Моих материалах».\n\n'
            'Для входа в Nextcloud используйте /login. '
            'Полный список команд также доступен слева от поля сообщения.')


def section(name):
    if name == 'guide':
        return guide_text(), markup([[button('Команды', 'm:section:commands')], [button('Назад к помощи', 'm:help')]])
    sections = {
        'more': ('Главное меню', [
            [(MATERIALS, 'm:history:0'), (RECORDINGS, 'm:active:0')],
            [('Автозапись', 'tm:schedule:show')],
            [('Комнаты Talk', 'cf:rooms:0'), ('Помощь', 'm:help')],
        ]),
    }
    text, rows = sections.get(name, sections['more'])
    if name != 'more':
        rows.append([('Назад', 'm:section:more')])
    return text, markup([[button(label, callback) for label, callback in row] for row in rows])


def reset_input(user_id):
    from calendar_read import clear_input as clear_calendar
    from material_checks import clear_input as clear_check
    from personal_tasks import clear_input as clear_task
    from review_ui import _deck_edit_requests
    from wiki_ui import clear_input as clear_wiki
    clear_calendar(user_id)
    clear_check(user_id)
    clear_task(user_id)
    clear_wiki(user_id)
    store.cancel_ready_actions(user_id)
    store.clear_edit_request(user_id)
    store.set_input_mode(user_id, None)
    _deck_edit_requests.pop(user_id, None)


async def begin_input(message, user_id, mode):
    store.set_input_mode(user_id, mode)
    await message.answer(INPUT_PROMPTS[mode], reply_markup=markup([[button('Отменить', 'm:cancel')]]))


def pages(text: str, limit: int = 2800) -> list[str]:
    """Lossless pagination, including a single line longer than Telegram's limit."""
    if not text:
        return ['Текст пока не готов.']
    result, remaining = [], text
    while len(remaining) > limit:
        cut = remaining.rfind('\n',0,limit)
        if cut <= 0:
            cut = limit
        else:
            cut += 1
        result.append(remaining[:cut])
        remaining = remaining[cut:]
    if remaining:
        result.append(remaining)
    return result


def source_label(item):
    name = item['source_name']
    from meeting_storage import department_storage

    folder = item.get('storage_folder')
    if department_storage(folder):
        label = folder.rsplit('/', 1)[-1]
        if match := re.fullmatch(r'(.+) — \d{2}:\d{2}(?: — \d+)?', label):
            return match[1]
        if match := re.fullmatch(r'(.+) — \d{2} ч \d{2} мин(?: МСК)?', label):
            return match[1]
        if match := re.fullmatch(r'\d{2}-\d{2} — (.+)', label):
            return match[1]
    return 'Голосовое сообщение' if re.fullmatch(r'voice-message\.[a-z0-9]+', name, re.I) else name


def recording_display(item):
    if item['kind'] == 'meeting' and item['source_name'].startswith('Телемост'):
        from telemost_jobs import meeting_display

        display = meeting_display(item['id'], item['user_id'])
        if display:
            return f'{display[0]}\nИсточник — {display[1]} · Телемост'
    return source_label(item)


def visible_document(text):
    from display_dates import transcript_dates

    text = re.sub(r'(?m)^- Модель: `GigaAM v3 E2E RNNT`, ONNX CPU `int8`\r?\n', '', text)
    return transcript_dates(re.sub(r'\n---\nМодель: `[^\n]+`\nТокены API: [^\n]*\n?\Z', '\n', text))


def material_text(item: dict) -> str:
    kind = 'Событие' if store.is_text_event(item) else ('Встреча' if item['kind'] == 'meeting' else 'Карточка')
    name = recording_display(item)
    text = f"{kind}: {name}\n{STATUS_LABELS.get(item['status'],'Сохранено')}"
    if item['kind'] == 'meeting':
        import bitrix_access
        from meeting_storage import bitrix_event_project, department_storage, project_details_for, recording_department
        folder = item.get('storage_folder')
        if bitrix_access.private_folder(folder):
            project = bitrix_access.meeting_project(folder)
            text += f'\nПроект: {project}' if project != "Входящие" else '\nПроект: не определён'
            text += '\nХранение: Nextcloud'
        elif department_storage(folder):
            department = recording_department(folder)
            hint = bitrix_event_project(item['id'])
            if department == 'Входящие' and hint is not None:
                details = project_details_for(item['id'])
                project = (details or {}).get("project_name") if details and details["board_id"] else ""
                if project or hint:
                    text += f'\nПроект: {project or hint}\nХранение: Входящие. Папка проекта недоступна или привязка не подтверждена.'
                else:
                    text += '\nХранение: Входящие. Проект по названию не определён.'
            else:
                text += f'\nПроект: {department}' if department != 'Входящие' else '\nХранение: Входящие'
    if name != item['source_name']:
        text += '\n' + moment(item['created_at'])
    if item.get('capture_partial'):
        text += '\nНеполная запись: сохранена доступная часть встречи. Расшифровка относится только к этой части.'
    if item.get('duration'):
        seconds = round(item['duration'])
        text += f'\nДлительность записи: {seconds // 60}:{seconds % 60:02d}.'
    if item.get('raw_text'):
        if item['kind'] in {'text_card', 'text_event'}:
            text += '\n\nЧерновик сохранён. Проверьте поля перед созданием в Nextcloud.'
        else:
            text += '\n\nОткройте текст или скачайте нужный файл.'
            if item['status'] in {'checking', 'transcribing'}:
                text += '\nПроверка ещё идёт. '
                from bitrix_schedule import owns_summary
                text += ('После проверки бот подготовит суммаризацию автоматически.'
                         if item['kind'] == 'meeting' and owns_summary(item) else
                         'После её завершения появится кнопка «Создать суммаризацию». '
                         'Протокол поможет выделить задачи; их создание вы подтвердите отдельно.'
                         if item['kind'] == 'meeting' else 'После проверки покажу черновик карточки.')
                text += '\nСохранение текстов в Nextcloud будет следующим шагом.'
            elif item['status'] == 'saving':
                text += '\nСохраняю тексты в Nextcloud. '
                from bitrix_schedule import owns_summary
                text += ('Затем бот подготовит суммаризацию автоматически.'
                         if item['kind'] == 'meeting' and owns_summary(item) else
                         'Кнопка «Создать суммаризацию» появится после завершения.'
                         if item['kind'] == 'meeting' else 'Затем покажу черновик карточки.')
            else:
                confirmed = sum(bool(item.get(field)) for field in ('recording_name','transcript_name','checked_name'))
                if item['cloud_saved']:
                    text += '\nЗапись и обе расшифровки сохранены в Nextcloud.'
                elif confirmed:
                    text += f'\nВ Nextcloud подтверждено сохранение {confirmed} из 3 файлов. Тексты можно скачать здесь.'
                else:
                    text += '\nКопия доступна здесь. Сохранение в Nextcloud не подтверждено.'
                if item['cloud_saved'] and not item.get('cloud_access'):
                    text += '\nДоступ в Nextcloud проверьте через «Файлы и ссылки Nextcloud».'
    if item['status'] in {'flagged','review'}:
        if str(item.get('failure_stage') or '').startswith('moderation_'):
            reason = {'moderation_timeout':'Сервис проверки не успел ответить.',
                      'moderation_format':'Модель вернула некорректный ответ.',
                      'moderation_output_limit':'Модели не хватило разрешённой длины ответа. Нужен повтор проверки.',
                      'moderation_context':'Фрагмент не помещается в контекст модели.',
                      'moderation_metadata':'Сервис не вернул корректные данные о полноте проверки.',
                      'moderation_completion':'Модель завершила проверку досрочно.',
                      'moderation_dns':'Не удалось определить сетевой адрес сервиса проверки.',
                      'moderation_policy':'Не удалось загрузить правила проверки.'}.get(item['failure_stage'],
                      'Сервис проверки не завершил обработку.')
            text += '\n\n'+reason+' Расшифровка сохранена. Протокол пока не создан; ручное подтверждение не требуется.'
        if not item.get('protocol_text'):
            text += ('\n\nНе удалось завершить локальную обработку текста. '
                     'Сохранённая расшифровка доступна ниже.')
        if item.get('failure_stage') == 'review_save':
            text += '\nСохранение новой версии не подтверждено; допуск к протоколу не выдан.'
        elif item.get('failure_stage') == 'review_restart':
            text += '\nПовторная проверка прервалась при перезапуске. Запустите её заново.'
    if item['status'] == 'failed':
        reasons = {'memory':'Обработка остановлена системой: недостаточно памяти на сервере. Запись сохранена; повторно загружать её не нужно.',
                   'worker_stopped':'Процесс распознавания был остановлен. Нехватка памяти не подтверждена. Запись сохранена.',
                   'diarization':'Не удалось завершить разделение голосов. Запись сохранена.',
                   'download':'Не удалось получить запись из Telegram.',
                   'identity':'Личный доступ к Nextcloud не подтверждён. Подключите аккаунт через /account.',
                   'size':'Полученный файл превышает настроенный предел размера.',
                   'duration':'Запись длиннее настроенного предела. Пришлите более короткую запись или разделите её.',
                   'space':'Не хватает временного места. Сообщите администратору и повторите после освобождения места.',
                   'conversion_timeout':'Преобразование записи заняло слишком много времени. Попробуйте другой формат или более короткую запись.',
                   'processing_timeout':'Распознавание не уложилось в отведённое время. Попробуйте более короткую запись.',
                   'no_speech':'В записи не найдена речь. Пришлите запись с разборчивым звуком.',
                   'invalid_media':'Формат записи не удалось прочитать. Пришлите исправленный файл.',
                   'transcription':'Не удалось распознать речь. Проверьте формат и попробуйте короткую запись.',
                   'diarization':'Не удалось разделить запись по говорящим. Оригинал доступен в материалах встречи.',
                   'checking':'Расшифровка сохранена, но проверку завершить не удалось.',
                   'card':'Не удалось подготовить карточку из этой записи. Попробуйте короткое поручение или текст.',
                   'restart':'Сервер перезапустился до завершения обработки.'}
        text += '\n\n' + reasons.get(item.get('failure_stage'),'Обработку завершить не удалось.')
        from media_jobs import can_retry
        text += ('\nНажмите «Продолжить обработку»; новая загрузка не нужна.'
                 if can_retry(item['id'],item['user_id']) else '\nОтправьте запись ещё раз.')
        if item['raw_text']:
            text += ' Уже готовая расшифровка доступна ниже.'
    if item['kind'] == 'voice_card' and item['status'] in {'passed','flagged','review'} and not item['draft_id']:
        text += '\n\nПоручение в записи не найдено. Пришлите голос заново или напишите текст.'
    if item['generation_state'] == 'generating':
        text += '\n\nГотовлю протокол.'
    elif item['generation_state'] == 'attention':
        reason = {'openai_region': PROTOCOL_REGION_UNAVAILABLE, 'openai_auth': PROTOCOL_KEY_UNAVAILABLE}
        text += '\n\n' + reason.get(item.get('failure_stage'),
                    'Получение протокола не подтверждено. Администратору нужно проверить результат; повторный запрос заблокирован.')
    elif item['generation_state'] == 'done':
        text += '\n\nПротокол готов к просмотру.'
    elif item['kind'] == 'meeting' and item['status'] == 'passed' and not os.getenv('OPENAI_API_KEY','').strip():
        text += '\n\nПротокол пока недоступен: администратору нужно настроить внешний генератор.'
    elif item['kind'] == 'meeting' and item['status'] == 'passed':
        from bitrix_schedule import owns_summary
        if len(item['checked_text']) > int(os.getenv('OPENAI_MAX_INPUT_CHARS','100000')):
            text += '\n\nТекст превышает лимит подготовки протокола. Отправьте встречу частями.'
        elif owns_summary(item):
            text += '\n\nБот создаст суммаризацию автоматически после сохранения материалов.'
        else:
            text += '\n\nСледующий шаг — «Создать суммаризацию».'
    if item.get('draft_id') and item['kind'] != 'meeting':
        text += f'\nПредложений к проверке: {item.get("pending_count", 0)}.'
    return text


def can_prepare_protocol(item) -> bool:
    return (item['kind'] == 'meeting' and item['status'] == 'passed'
            and not item['protocol_text']
            and (item['generation_state'] == 'ready' or store.can_retry_generation(item))
            and bool(os.getenv('OPENAI_API_KEY','').strip())
            and 0 < len(item['checked_text']) <= int(os.getenv('OPENAI_MAX_INPUT_CHARS','100000')))


def manual_protocol_available(item):
    from bitrix_schedule import owns_summary

    return can_prepare_protocol(item) and not owns_summary(item)


def result_text(item):
    from miniapp_tools import running_in_cabinet
    if item['kind'] != 'meeting' or item['status'] != 'passed' or not item['checked_text'] or running_in_cabinet.get():
        return material_text(item)
    title = "Суммаризация готова" if item.get("protocol_text") else "Расшифровка готова"
    text = f"{title}\n{recording_display(item)}\n{moment(item['created_at'])}"
    if item.get('capture_partial'):
        text += '\nНеполная запись. Текст относится к сохранённой части встречи.'
    if item.get('protocol_text'):
        text += '\nМатериалы сохранены в Nextcloud. Выгрузка в BookStack — кнопкой ниже.'
    return text


def material_buttons(item: dict, *, details=False) -> InlineKeyboardMarkup:
    from miniapp_tools import running_in_cabinet
    ident, rows = item['id'], []
    if item['status']=='failed':
        from media_jobs import can_retry
        if can_retry(ident,item['user_id']):
            rows.append([button('Продолжить обработку',f'm:retry:{ident}')])
    if item['raw_text']:
        rows.append([button('Исходный текст' if item['kind'] in {'text_card', 'text_event'} else 'Расшифровка',f'm:raw:{ident}')])
    if item['checked_text']:
        rows.append([button('Очищенный текст',f'm:view:{ident}:checked:0')])
    from material_checks import eligible, history as check_history
    if details and eligible(item):
        rows.append([button('Изменить расшифровку', f'm:edit-transcript:{ident}')])
    if check_history(ident, item['user_id']):
        rows.append([button('Версии проверки', f'v:history:{ident}:0')])
    if item['draft_id'] and item['kind'] != 'meeting':
        rows.append([button('Карточки и предложения', f'r:list:{item["draft_id"]}')])
    elif store.is_text_event(item) and item['raw_text']:
        rows.append([button('Открыть черновик события', f't:event:{ident}')])
    elif item['kind'] == 'text_card' and item['raw_text']:
        rows.append([button('Создать черновик', f't:card:{ident}')])
    if item['protocol_text']:
        rows.append([button('Протокол',f'm:view:{ident}:protocol:0')])
        if details:
            rows.append([button('Изменить суммаризацию', f'm:edit-summary:{ident}')])
            from publication_ui import buttons as publication_buttons
            rows.append(publication_buttons(item))
    if manual_protocol_available(item):
        rows.append([button('Создать суммаризацию', f'gpt2:{ident}:{store.generation_version(item)}')])
    if item['kind'] not in {'text_card', 'text_event'}:
        rows.append([button('Файлы и ссылки Nextcloud', f'm:sources:{ident}')])
    if details:
        from meeting_storage import can_choose_recording_project
        if can_choose_recording_project(item):
            rows.append([button('Выбрать проект', f'm:project:{ident}:0')])
    if item['kind'] == 'meeting' and not running_in_cabinet.get():
        if details:
            rows.append([button('К встрече', f'm:open:{ident}')])
            return markup(rows)
        shortcuts = {row[0].callback_data: row[0] for row in rows if row[0].callback_data}
        primary = next((shortcuts[key] for key in (f'm:retry:{ident}', f'v:clean:{ident}',
                                                  f'm:view:{ident}:checked:0', f'm:raw:{ident}')
                        if key in shortcuts), None)
        result = []
        if primary:
            if primary.callback_data.startswith('m:view:'):
                primary = button('Читать расшифровку', primary.callback_data)
            result.append([primary])
        actions = []
        if f'm:view:{ident}:protocol:0' in shortcuts:
            actions.append(button('Читать протокол', f'm:view:{ident}:protocol:0'))
        if f'gpt2:{ident}:{store.generation_version(item)}' in shortcuts:
            actions.append(shortcuts[f'gpt2:{ident}:{store.generation_version(item)}'])
        if actions:
            result.append(actions)
        if item.get('protocol_text'):
            from publication_ui import buttons as publication_buttons
            result.append(publication_buttons(item))
        result.append([button('Другие действия', f'm:details:{ident}'), button('К расшифровкам', 'm:transcripts:0')])
        return markup(result)
    rows.append([button(MATERIALS,'m:history:0'),button(HOME,'m:home')])
    return markup(rows)


async def present(query: CallbackQuery, text: str, keyboard, *, preserve_progress: bool = False, html=None) -> None:
    if not query.message:
        return
    if preserve_progress:
        if html:
            await rich_ui.send(query.message, text, keyboard, html=html)
        else:
            await query.message.answer(text, reply_markup=keyboard, parse_mode=None)
        return
    if html and await rich_ui.edit(query.message, keyboard, html):
        return
    try:
        await query.message.edit_text(text,reply_markup=keyboard,parse_mode=None)
    except TelegramBadRequest as exc:
        if 'message is not modified' not in str(exc):
            await query.message.answer(text,reply_markup=keyboard,parse_mode=None)


async def send_material(message: Message, material_id: str, user_id: int) -> None:
    item = store.get_material(material_id,user_id)
    if item:
        text = result_text(item)
        await rich_ui.send(message, text, material_buttons(item), html=rich_ui.detail(text))


async def history(message: Message, user_id: int, offset: int = 0, query=None, *, transcripts=False) -> None:
    page_size = 5
    total = store.material_count(user_id, meetings_only=True)
    total_pages = max(1, (total + page_size - 1) // page_size)
    offset = min(max(0, offset // page_size), total_pages - 1) * page_size
    entries = store.recent_materials(user_id,offset,page_size,meetings_only=True)
    rows = []
    summaries = []
    table_rows = []
    tz = ZoneInfo(os.getenv('MEETING_TIMEZONE','Europe/Moscow'))
    for number, item in enumerate(entries, start=offset+1):
        stamp = datetime.fromtimestamp(item['created_at'],tz).strftime('%d.%m.%Y %H:%M')
        state = 'Готово' if item['status'] == 'passed' else STATUS_LABELS.get(item['status'],'Сохранено')
        name = source_label(item)
        summaries.append(f"{number}. {name[:60]} · {stamp}\n{state}")
        table_rows.append((f'{number}. {name[:60]}', stamp, state))
        label = f"{number}. {name[:55]}"
        rows.append([button(label,f'm:open:{item["id"]}')])
    nav = []
    route = 'transcripts' if transcripts else 'history'
    if offset:
        nav.append(button('← Назад',f'm:{route}:{offset-page_size}'))
    if offset + page_size < total:
        nav.append(button('Далее →',f'm:{route}:{offset+page_size}'))
    if nav:
        rows.append(nav)
    if transcripts:
        rows.append([button('В главное меню','m:home')])
        text = ('Мои расшифровки\n\n' + '\n\n'.join(summaries) + '\n\nНажмите на нужную запись.'
                if entries else 'Расшифровок пока нет. Прикрепите аудио или видео, и здесь появится готовый текст.')
    else:
        rows.append([button(HOME,'m:home')])
        text = ('Мои материалы\n\n' + '\n\n'.join(summaries) + '\n\nВыберите результат:'
                if entries else 'Материалов пока нет. Отправьте запись встречи.')
    title = 'Мои расшифровки' if transcripts else 'Мои материалы'
    if entries:
        counter = f'Страница {offset // page_size + 1} из {total_pages} · Всего записей: {total}'
        text = title + '\n' + counter + '\n\n' + '\n\n'.join(summaries)
        html = rich_ui.heading(title) + rich_ui.paragraph(counter)
        html += rich_ui.table(table_rows, ('Материал', 'Дата · МСК' if tz.key == 'Europe/Moscow' else 'Дата', 'Статус'))
    else:
        html = rich_ui.heading(title) + rich_ui.paragraph(text)
    if query:
        await present(query, text, markup(rows), html=html)
    else:
        await rich_ui.send(message, text, markup(rows), html=html)


@router.message(Command('materials'))
async def materials_command(message: Message) -> None:
    if message.from_user and authorized(message.from_user.id):
        await history(message,message.from_user.id)


@router.message(Command('transcripts'))
async def transcripts_command(message: Message) -> None:
    if message.from_user and authorized(message.from_user.id):
        await history(message, message.from_user.id, transcripts=True)


async def send_original_recording(query, item: dict, user_id: int) -> None:
    import identity
    import media_jobs
    import nextcloud_objects as nc
    import miniapp_uploads
    from media_limits import safe_filename

    name = item['recording_name']
    telegram = None if name else media_jobs.telegram_original(item['id'],user_id)
    uploaded = None if name or telegram else miniapp_uploads.original(item['id'], user_id)
    if not name and not telegram and not uploaded:
        await query.message.answer('Оригинальная запись недоступна.')
        return
    try:
        with tempfile.TemporaryDirectory(prefix='material-download-') as temp:
            destination = Path(temp) / 'recording'
            if telegram:
                name = safe_filename(telegram['original_filename'])
                limit = int(os.getenv('MAX_MEDIA_BYTES',str(500*1024*1024)))
                expected = telegram['file_size']
                if expected and expected > limit:
                    raise ValueError('Telegram original exceeds the current limit')
                telegram_file = await query.bot.get_file(telegram['file_id'])
                api_size = telegram_file.file_size
                if not telegram_file.file_path or api_size and (api_size > limit or expected and api_size != expected):
                    raise ValueError('Telegram original metadata does not match')
                await query.bot.download_file(telegram_file.file_path,destination=destination,timeout=1800)
                actual = destination.stat().st_size
                expected = expected or api_size
                if not 0 < actual <= limit or expected and actual != expected:
                    raise ValueError('Telegram original download size does not match')
            elif uploaded:
                name = safe_filename(uploaded['original_filename'])
                await asyncio.to_thread(miniapp_uploads.copy, uploaded, destination)
            else:
                if item.get('storage_folder'):
                    import meeting_storage
                    meeting_storage.require_service_account()
                    with identity.service_scope():
                        await nc.download_recording(name,destination,folder=meeting_storage.artifact_folder(item['storage_folder'], name))
                else:
                    with identity.acting_as(user_id):
                        await nc.download_recording(name,destination)
            await query.bot(SendDocument(chat_id=user_id, document=FSInputFile(destination, filename=name),
                                         caption='Оригинальная запись'), request_timeout=1800)
    except Exception as exc:
        logging.warning('Material recording delivery unavailable (%s)', type(exc).__name__)
        await query.message.answer('Не удалось получить исходный файл из Telegram.' if telegram else
                                   'Не удалось подтвердить выдачу записи. Проверьте чат и привязку через /account.')


@router.callback_query(F.data.startswith('m:'))
async def navigation_callback(query: CallbackQuery) -> None:
    if not query.from_user or not authorized(query.from_user.id) or not query.message:
        await query.answer('Нет доступа.',show_alert=True)
        return
    parts, user_id = query.data.split(':'), query.from_user.id
    action = parts[1]
    if action in {'project', 'project-set'} and len(parts) == 4 and parts[3].isdigit():
        from meeting_storage import can_choose_recording_project, move_recording_to_project, recording_projects
        ident, value = parts[2], int(parts[3])
        item = store.get_material(ident, user_id)
        if query.message.chat.type != 'private' or query.message.chat.id != user_id or not item or not can_choose_recording_project(item):
            await query.answer('Выбор проекта недоступен.', show_alert=True)
            return
        await query.answer()
        try:
            if action == 'project-set':
                title = await move_recording_to_project(ident, user_id, value)
                await present(query, f'Файлы встречи перенесены в проект «{title}».',
                              markup([[button('К встрече', f'm:details:{ident}')]]))
                return
            projects = await recording_projects(item)
        except ValueError as exc:
            await query.message.answer(str(exc))
            return
        except Exception:
            await query.message.answer('Nextcloud не подтвердил действие. Проверьте папку встречи и попробуйте ещё раз.')
            return
        rows = [[button(row['title'], f'm:project-set:{ident}:{row["id"]}')]
                for row in projects[value:value + 10]]
        nav = []
        if value:
            nav.append(button('Назад', f'm:project:{ident}:{max(0, value - 10)}'))
        if value + 10 < len(projects):
            nav.append(button('Далее', f'm:project:{ident}:{value + 10}'))
        if nav:
            rows.append(nav)
        rows.append([button('К встрече', f'm:details:{ident}')])
        await present(query, ('В какую папку проекта перенести встречу?' if projects else
                              'Нет доступных проектов. Проверьте доступ к проекту в Nextcloud.'),
                      markup(rows))
        return
    if action in {'input', 'legacy', 'received', 'files', 'download'} or (action == 'section' and parts[2:] not in (
        ['guide'], ['commands'], ['more'],
    )):
        await query.answer('Действие недоступно в транскрибаторе.', show_alert=True)
        return
    raw_view = action == 'raw' or (action == 'view' and len(parts) == 5 and parts[3] == 'raw')
    if (action == 'download' or raw_view) and (query.message.chat.type != 'private' or query.message.chat.id != user_id):
        await query.answer('Исходники доступны в личном чате с ботом.' if raw_view
                           else 'Скачивание доступно в личном чате с ботом.', show_alert=True)
        return
    if action == 'section':
        await query.answer()
        if parts[2:] == ['commands']:
            await show_help_commands(query)
            return
        text, keyboard = section(parts[2] if len(parts) == 3 else 'more')
        await present(query, text, keyboard, html=rich_ui.screen(text))
        return
    if action == 'input' and len(parts) == 3 and parts[2] in {'card', 'event'}:
        await query.answer()
        reset_input(user_id)
        await begin_input(query.message, user_id, parts[2])
        return
    if action == 'zoom' and os.getenv('ZOOM_SPOOL'):
        from zoom_ui import entry
        await query.answer()
        await entry(query.message.model_copy(update={'from_user': query.from_user, 'text': '/zoom'}))
        return
    if action == 'active' and len(parts) == 3 and parts[2].isdigit():
        from telemost_ui import listing
        await query.answer()
        if os.getenv('TELEMOST_SPOOL'):
            await listing(query.message, user_id, int(parts[2]), compact=True, query=query)
        return
    if action == 'received':
        from telegram_receipts import attention,attention_message
        import json
        page = int(parts[3]) if len(parts)>3 and parts[3].isdigit() else 0
        selection = parts[2] if len(parts)>2 else 'list'
        rows = []
        if selection=='list':
            saved = attention(user_id,6,page)
            lines = ['Прерванные действия\n\nСообщения сохранены. Проверьте текущие материалы и предложения перед повторением действия. Выберите сообщение:']
            for row in saved[:5]:
                event = json.loads(row['payload_json'])
                label = event.get('message',{}).get('text') or 'Прерванное действие'
                rows.append([button(label[:45],f'm:received:{row["receipt_key"]}:0')])
            nav = []
            if page:nav.append(button('Назад',f'm:received:list:{max(0,page-5)}'))
            if len(saved)>5:nav.append(button('Далее',f'm:received:list:{page+5}'))
            if nav:rows.append(nav)
            text = '\n\n'.join(lines)
        else:
            row = attention_message(user_id,selection)
            if not row:
                await query.answer('Сообщение недоступно.',show_alert=True)
                return
            event = json.loads(row['payload_json'])
            original = event.get('message') or event.get('callback_query',{}).get('message',{})
            content = original.get('text') or original.get('caption') or 'Приём записи был прерван. Проверьте «Мои материалы».'
            chunks = pages(content)
            page = min(page,len(chunks)-1)
            text = 'Действие было прервано. Проверьте текущий результат перед повторением.\n\n'+chunks[page]
            nav = []
            if page:nav.append(button('Назад',f'm:received:{selection}:{page-1}'))
            if page+1<len(chunks):nav.append(button('Далее',f'm:received:{selection}:{page+1}'))
            if nav:rows.append(nav)
            rows.append([button('К прерванным действиям','m:received')])
        rows.extend([[button(MATERIALS,'m:history:0')],[button(HOME,'m:home')]])
        await query.answer()
        await present(query,text,markup(rows))
        return
    if action in {'help', 'diagnostics', 'cancel'}:
        await query.answer()
        if action == 'help':
            await present(query, 'Помощь\n\n' + help_text(), help_keyboard(),
                          html=rich_ui.heading('Помощь') + rich_ui.paragraph(help_text()))
        else:
            owner_message = query.message.model_copy(update={'from_user': query.from_user})
            await (diagnostics_handler if action == 'diagnostics' else cancel_handler)(owner_message)
        return
    if action == 'home':
        reset_input(user_id)
        await query.answer()
        await rich_ui.send(query.message, home_text(), menu_keyboard())
        return
    if action == 'repair':
        await query.answer()
        # Callback messages belong to the bot; use the authenticated callback owner.
        owner_message = query.message.model_copy(update={'from_user':query.from_user})
        await reprocess_handler(owner_message)
        return
    if action in {'history', 'transcripts'}:
        try:
            offset = max(0,int(parts[2]))
        except (ValueError,IndexError):
            await query.answer('Откройте список заново.')
            return
        await query.answer()
        await history(query.message,user_id,offset,query,transcripts=action == 'transcripts')
        return
    if action == 'legacy':
        # Callback message belongs to the bot; use the clicking user's owner ID.
        drafts = store.recent_drafts(user_id)
        rows = [[button(d['source_name'],f'r:list:{d["id"]}')] for d in drafts]
        rows.append([button(MATERIALS,'m:history:0')])
        await query.answer()
        await present(query,'Сохранённые предложения' if drafts else 'Предложений пока нет.',markup(rows))
        return
    if len(parts) < 3:
        await query.answer('Кнопка недоступна.')
        return
    item = store.get_material(parts[2],user_id)
    if not item or item['kind'] != 'meeting':
        await query.answer('Материал недоступен.',show_alert=True)
        return
    await query.answer()
    if action in {'wiki', 'bookstack'}:
        import publication_ui
        await publication_ui.handle(query, item, parts)
        return
    if action in {'edit-summary', 'summary-part', 'edit-transcript', 'transcript-part'}:
        import protocol_edit
        transcript = action in {'edit-transcript', 'transcript-part'}
        if (not protocol_edit.editable_text(item, transcript) or query.message.chat.type != 'private'
                or query.message.chat.id != user_id):
            await query.message.answer('Текст для правки доступен в личном чате, в «Других действиях» встречи.')
            return
        if action in {'summary-part', 'transcript-part'}:
            if len(parts) == 5 and parts[3].isdigit() and len(parts[3]) <= 6:
                await protocol_edit.choose(query, item, int(parts[3]), parts[4], transcript=transcript)
            return
        if not transcript:
            await protocol_edit.open_summary(query, item)
            return
        store.set_input_mode(user_id, None)
        page = int(parts[3]) if len(parts) == 4 and parts[3].isdigit() and len(parts[3]) <= 6 else 0
        name = 'расшифровки' if transcript else 'суммаризации'
        await present(query, f'Выберите фрагмент {name}, который хотите изменить.',
                      protocol_edit.picker(item, page, transcript=transcript))
    elif action == 'open':
        text = result_text(item)
        await present(query,text,material_buttons(item), html=rich_ui.detail(text),
                      preserve_progress=item['status'] in {'queued','transcribing','checking','saving'})
    elif action == 'details' and item['kind'] == 'meeting':
        text = material_text(item)
        await present(query, text, material_buttons(item, details=True), html=rich_ui.detail(text))
    elif action in {'raw', 'view'}:
        if action == 'view' and (len(parts) != 5 or parts[3] not in {'raw','checked','protocol'}):
            return
        variant, page_number = ('raw', '0') if action == 'raw' else (parts[3], parts[4])
        fields = {'raw':'raw_text','checked':'checked_text','protocol':'protocol_text'}
        content = visible_document(item[fields[variant]])
        if variant == 'protocol':
            from openai_pipeline import display_timecodes

            content = display_timecodes(content)
        if variant in {'raw','checked'} and '## Текст с таймкодами' in content:
            content = content.split('## Текст с таймкодами',1)[1].strip()
        chunks = pages(content)
        try:
            index = max(0,min(int(page_number),len(chunks)-1))
        except ValueError:
            return
        row = []
        if index:
            row.append(button('Назад',f'm:view:{item["id"]}:{variant}:{index-1}'))
        if index + 1 < len(chunks):
            row.append(button('Далее',f'm:view:{item["id"]}:{variant}:{index+1}'))
        rows = [row] if row else []
        rows.append([button('К итогам',f'm:open:{item["id"]}')])
        title = {'raw': 'Расшифровка', 'checked': 'Очищенный текст', 'protocol': 'Протокол встречи'}[variant]
        subtitle = f'{source_label(item)} · {moment(item["created_at"])}'
        page_label = f'Страница {index+1} из {len(chunks)}'
        if len(chunks) > 1:
            subtitle += f'\n{page_label}'
        await present(query, f'{title}\n{subtitle}\n\n{chunks[index]}', markup(rows),
                      html=rich_ui.reading(title, subtitle, chunks[index]),
                      preserve_progress=action == 'raw' and item['status'] in {'queued', 'transcribing', 'checking', 'saving'})
    elif action == 'files':
        from media_jobs import telegram_original
        from miniapp_uploads import original as miniapp_original
        rows = []
        local_original = item['recording_name'] or miniapp_original(item['id'],user_id)
        if local_original or telegram_original(item['id'],user_id):
            label = 'Оригинальная запись' if local_original else 'Оригинальная запись из Telegram'
            rows.append([button(label,f'm:download:{item["id"]}:recording')])
        for key, field, label in [('raw','raw_text','Исходная расшифровка'),
                                  ('checked','checked_text','Очищенный текст'),('protocol','protocol_text','Протокол')]:
            if item[field]:
                rows.append([button(label,f'm:download:{item["id"]}:{key}')])
        rows.append([button('К итогам',f'm:open:{item["id"]}')])
        await present(query,'Скачать файлы\n\nВыбранный файл будет отправлен в этот личный чат и сохранён в Telegram.',markup(rows),
                      preserve_progress=item['status'] in {'queued','transcribing','checking','saving'})
    elif action == 'sources':
        import nextcloud_objects as nc
        sources = await nc.material_sources(item)
        browser_links = nc.browser_file_links_enabled()
        heading = 'Файлы встречи в Nextcloud'
        rows = []
        for source in sources:
            if browser_links and source.get('url'):
                rows.append([InlineKeyboardButton(text=source['label'], url=source['url'])])
        note = ('Откройте нужный файл. Скачать его можно в Nextcloud.' if rows else
                'Ссылки появятся после сохранения файлов и проверки доступа.')
        rows.append([button('К итогам', f'm:open:{item["id"]}'), button(HOME, 'm:home')])
        await present(query, f'{heading}\n\n{note}', markup(rows),
                      html=rich_ui.heading(heading) + rich_ui.paragraph(note),
                      preserve_progress=item['status'] in {'queued', 'transcribing', 'checking', 'saving'})
    elif action == 'download':
        fields = {'raw':'raw_text','checked':'checked_text','protocol':'protocol_text'}
        if len(parts) != 4:
            return
        if parts[3] == 'recording':
            await send_original_recording(query,item,user_id)
            return
        if parts[3] not in fields or not item[fields[parts[3]]]:
            return
        stem = os.path.splitext(item['source_name'])[0]
        stem = ''.join(char if char.isalnum() or char in ' ._-' else '_' for char in stem).strip(' .')[:80] or 'Встреча'
        suffix = {'raw':'расшифровка','checked':'проверенный_текст','protocol':'протокол'}[parts[3]]
        document = BufferedInputFile(visible_document(item[fields[parts[3]]]).encode('utf-8'),filename=f'{stem}_{suffix}.md')
        await query.message.answer_document(document,caption='Материал сохранён; вернуться можно через «Мои материалы».')
    elif action in {'consent', 'protocol', 'protocol-status'}:
        if not manual_protocol_available(item):
            await present(query,material_text(item),material_buttons(item))
            return
        await present(query,material_text(item),material_buttons(item, details=True))
