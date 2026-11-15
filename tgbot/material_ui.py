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
import local_protocol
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
                 'review':'Нужна ручная проверка','failed':'Обработка прервана',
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
    rows = [[KeyboardButton(text=MAIN_MENU)],
            [KeyboardButton(text=MATERIALS), KeyboardButton(text=TASKS)]]
    return ReplyKeyboardMarkup(keyboard=rows,
                               resize_keyboard=True,is_persistent=True,
                               input_field_placeholder='Прикрепите запись или вставьте ссылку')


def button(text: str, callback: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text[:60],callback_data=callback)


def markup(rows: list) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def home_text() -> str:
    return ('Что хотите сделать?\n\n'
            'Чтобы получить расшифровку, прикрепите аудио или видео прямо здесь.\n'
            'Чтобы записать встречу, пришлите ссылку на Телемост.\n\n'
            'Готовые записи ищите в «Моих материалах».\n'
            'Для задач, календаря, Wiki и отчётов нажмите «Главное меню».')


def reference_text() -> str:
    return ('Как пользоваться\n\n'
            'Прикрепите аудио или видео, чтобы получить расшифровку. '
            'Для текстового поручения выберите «Создать задачу из текста» в меню команд слева. '
            'Голосом можно прислать и встречу, и поручение. Бот уточнит, что сделать.\n\n'
            'Пример поручения голосом: «Подготовить баннер до 15 ноября в 16:00. Ответственная Анна Иванова. '
            'Проект Маркетинг». Бот заполнит поля в черновике и покажет, что осталось уточнить.\n\n'
            'Пример события: /event Обсуждение проекта; начало: завтра в 14:00. '
            'Длительность по умолчанию — 60 минут. '
            'Проверьте дату и часовой пояс, выберите календарь и подтвердите создание. '
            'Недостающие поля заполняются в редакторе; запись встречи не нужна.\n\n'
            '«Встречи сегодня» показывает повестку. «Свободное время» ищет интервалы в выбранных календарях. '
            'Настройте рабочие часы, дни, часовой пояс, длительность и буфер. '
            'Если источник недоступен, свободное время не подтверждается. Приватные события показаны как «Занято».\n\n'
            '«Спросить Wiki» или /wiki — вопрос по доступным статьям. Можно выбрать раздел. '
            'Ответ содержит цитаты и кнопки источников. Если инструкция отсутствует, устарела или нуждается в уточнении, бот сообщит об этом.\n\n'
            'В карточке можно выбрать несколько контролирующих из участников доски и указать результат. '
            'При одинаковых именах сверяйте логины. Выбор ролей и создание карточки подтверждаются отдельно.\n\n'
            'В «Мне выполнить» заполните результат и передайте его на проверку. '
            'Достаточно принятия одним из выбранных контролирующих. Возврат требует причины. '
            'Без контролирующих исполнитель подтверждает завершение сам. '
            'Фильтры: проект, период и статус; внешние изменения видны при обновлении списка.\n\n'
            'Речь и проверка текста обрабатываются локально на компьютере с ботом. Внешняя обработка протокола требует отдельного согласия.\n'
            'Исходная расшифровка доступна по кнопке: её выдача в чат означает передачу Telegram.\n'
            'После проверки откройте «Другие действия» в карточке встречи для работы с протоколом. '
            'Каждое предложение можно проверить и подтвердить отдельно.\n\n'
            'Статья встречи содержит ссылки на опубликованные карточки. Если карточки созданы позже статьи, '
            'нажмите «Обновить связи в протоколе» и подтвердите предпросмотр. Ручные дополнения статьи сохраняются.\n\n'
            'Если найдены чувствительные фрагменты, откройте очищенный текст. '
            'Выберите «Проверить очищенный текст» или «Исправить текст» и подтвердите версию для проверки. '
            'Протокол станет доступен после успешной повторной проверки и сохранения. '
            'Предыдущие копии находятся в «Версиях проверки»; исходник сохраняется отдельно.\n\n'
            'Другие действия доступны кнопками ниже.\n'
            '/start — меню; /help — помощь; /task — поручение; /tasks — задачи Deck; '
            '/mytasks — мне выполнить; /control — мне проверить; '
            '/event — событие без записи; '
            '/agenda — повестка; /free 45 7 — интервалы для 45 минут на ближайшие 7 дней; '
            '/wiki — вопрос по Wiki; '
            '/history — история; /history 2026-10-01 2026-10-20 board=12 — период и доска; '
            '/report — отчёт офиса; /employee — отчёт сотрудника; /direction 12 Название — направление доски; '
            '/project — состояние проекта в Wiki и Deck; '
            '/conference — комнаты, запись и учёт участия Talk; '
            '/transcripts — расшифровки; /materials — материалы; /drafts — предложения; /reprocess — записи без расшифровки; '
            '/account — личный Nextcloud; /status — диагностика; /cancel — отмена ввода.\n'
            '«В главное меню» и /cancel отменяют текущий ввод.')


def help_keyboard() -> InlineKeyboardMarkup:
    return markup([[button('Подробная инструкция', 'm:section:guide')],
                   [button('Подключения', 'm:section:connections'), button(MAIN_MENU, 'm:section:more')]])


def help_text() -> str:
    return ('Прикрепите аудио или видео, чтобы получить текст. Для записи созвона пришлите ссылку на Телемост.\n\n'
            'Статус созвона — в «Активных записях», результат — в «Моих материалах».\n\n'
            'Откройте нижнюю кнопку «Главное меню», чтобы выбрать задачи, календарь, Wiki или отчёты. '
            'Полный список команд также доступен слева от поля сообщения.')


def section(name):
    if name == 'guide':
        return reference_text(), markup([[button('Назад к помощи', 'm:help')]])
    sections = {
        'more': ('Главное меню\n\n'
                 'Задачи — создать поручение, открыть доски или проверить результат.\n'
                 'Календарь — запланировать встречу и найти свободное время.\n'
                 'Проекты и отчёты — состояние проекта, записи встреч, Wiki и отчёты.\n'
                 'Подключения — личный Nextcloud и источники записей.', [
            [(TASKS, 'm:section:tasks'), ('Календарь', 'm:section:calendar')],
            [('Проекты и отчёты', 'm:section:projects')],
            [('Подключения', 'm:section:connections'), ('Помощь', 'm:help')],
        ]),
        'tasks': ('Задачи', [
            [('Создать задачу', 'm:input:card')],
            [('Мне выполнить', 'p:role:do'), ('Мне проверить', 'p:role:check')],
            [('Доски задач', 'd:back'), ('Черновики', 'm:legacy')],
        ]),
        'calendar': ('Календарь', [
            [('Создать событие', 'm:input:event')],
            [('Повестка на сегодня', 'cal:today'), ('Найти свободное время', 'cal:free')],
        ]),
        'projects': ('Проекты и отчёты', [
            [('Состояние проекта', 'ps:boards:0'), ('Wiki', 'm:section:wiki')],
            [('Отчёты', 'm:section:reports'), ('Проверить материалы', 'pm:start:check')],
        ]),
        'wiki': ('Wiki', [
            [('Открыть Wiki', 'ps:wiki'), ('Задать вопрос', 'w:ask')],
        ]),
        'reports': ('Отчёты', [
            [('Проект и календарь', 'pm:start:agenda')],
            [('Отчёт офиса', 'rep:office:0'), ('По сотруднику', 'rep:people:0')],
            [('История проектов', 'h:list:0')],
        ]),
        'connections': ('Подключения', [
            [('Личный Nextcloud', 'a:account')],
            [('Комнаты Talk', 'cf:rooms:0'), (RECORDINGS, 'tm:list:0')],
            [('Записи без расшифровки', 'm:repair')],
        ]),
    }
    text, rows = sections.get(name, sections['more'])
    if name == 'connections' and os.getenv('ZOOM_SPOOL'):
        rows.append([('Записи Zoom', 'm:zoom')])
    if name != 'more':
        parent = 'projects' if name in {'wiki', 'reports'} else 'more'
        rows.append([('Назад', 'm:section:' + parent)])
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
    return 'Голосовое сообщение' if re.fullmatch(r'voice-message\.[a-z0-9]+', name, re.I) else name


def visible_document(text):
    text = re.sub(r'(?m)^- Модель: `GigaAM v3 E2E RNNT`, ONNX CPU `int8`\r?\n', '', text)
    return re.sub(r'\n---\nМодель: `[^\n]+`\nТокены API: [^\n]*\n?\Z', '\n', text)


def material_text(item: dict) -> str:
    kind = 'Событие' if store.is_text_event(item) else ('Встреча' if item['kind'] == 'meeting' else 'Карточка')
    name = source_label(item)
    text = f"{kind}: {name}\n{STATUS_LABELS.get(item['status'],'Сохранено')}"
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
                text += ('После её завершения появится кнопка «Подготовить протокол». '
                         'Протокол поможет выделить задачи; их создание вы подтвердите отдельно.'
                         if item['kind'] == 'meeting' else 'После проверки покажу черновик карточки.')
                text += '\nСохранение текстов в Nextcloud будет следующим шагом.'
            elif item['status'] == 'saving':
                text += '\nСохраняю тексты в Nextcloud. '
                text += ('Кнопка «Подготовить протокол» появится после завершения.'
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
        text += ('\n\nВнешняя обработка заблокирована. Откройте очищенную копию: '
                 'её можно исправить или отправить на повторную локальную проверку.')
        if item.get('failure_stage') == 'review_save':
            text += '\nСохранение новой версии не подтверждено; допуск к протоколу не выдан.'
        elif item.get('failure_stage') == 'review_restart':
            text += '\nПовторная проверка прервалась при перезапуске. Запустите её заново.'
    if item['status'] == 'failed':
        reasons = {'download':'Не удалось получить запись из Telegram.',
                   'identity':'Личный доступ к Nextcloud не подтверждён. Подключите аккаунт через /account.',
                   'size':'Полученный файл превышает настроенный предел размера.',
                   'duration':'Запись длиннее настроенного предела. Пришлите более короткую запись или разделите её.',
                   'space':'Не хватает временного места. Сообщите администратору и повторите после освобождения места.',
                   'conversion_timeout':'Преобразование записи заняло слишком много времени. Попробуйте другой формат или более короткую запись.',
                   'processing_timeout':'Распознавание не уложилось в отведённое время. Попробуйте более короткую запись.',
                   'no_speech':'В записи не найдена речь. Пришлите запись с разборчивым звуком.',
                   'invalid_media':'Формат записи не удалось прочитать. Пришлите исправленный файл.',
                   'transcription':'Не удалось распознать речь. Проверьте формат и попробуйте короткую запись.',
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
        text += ('\n\nГотовлю протокол. Проверьте готовность через «Другие действия».' if cabinet_paused()
                 else '\n\nГотовлю протокол. Дождитесь сообщения о готовности.')
    elif item['kind'] == 'meeting' and item['status'] == 'passed' and cabinet_paused() and not item['protocol_text']:
        state = local_protocol.state(item)
        if state in {'available', 'failed'}:
            text += '\n\nПротокол можно подготовить в «Других действиях».'
        elif state == 'too-long':
            text += '\n\nДля протокола нужна расшифровка до 100 000 символов.'
    elif item['kind'] == 'meeting' and item['status'] == 'passed' and cabinet_url() and not item['protocol_text']:
        text += '\n\nЛокальный протокол можно подготовить в кабинете.'
    elif item['generation_state'] == 'attention':
        reason = {'openai_region': PROTOCOL_REGION_UNAVAILABLE, 'openai_auth': PROTOCOL_KEY_UNAVAILABLE}
        text += '\n\n' + reason.get(item.get('failure_stage'),
                    'Получение протокола не подтверждено. Администратору нужно проверить результат; повторный запрос заблокирован.')
    elif item['generation_state'] == 'done':
        text += ('\n\nПротокол и предложения готовы к просмотру.' if item['draft_id']
                 else '\n\nПротокол готов к просмотру.')
    elif item['kind'] == 'meeting' and item['status'] == 'passed' and not os.getenv('OPENAI_API_KEY','').strip():
        text += '\n\nПротокол пока недоступен: администратору нужно настроить внешний генератор.'
    elif item['kind'] == 'meeting' and item['status'] == 'passed':
        if len(item['checked_text']) > int(os.getenv('OPENAI_MAX_INPUT_CHARS','100000')):
            text += '\n\nТекст превышает лимит подготовки протокола. Отправьте встречу частями.'
        else:
            text += '\n\nСледующий шаг: «Подготовить протокол». Затем проверьте предложенные задачи и подтвердите нужные.'
    if item.get('draft_id'):
        text += f'\nПредложений к проверке: {item.get("pending_count", 0)}.'
    return text


def can_prepare_protocol(item) -> bool:
    return (item['kind'] == 'meeting' and item['status'] == 'passed'
            and (item['generation_state'] == 'ready' or store.can_retry_generation(item))
            and bool(os.getenv('OPENAI_API_KEY','').strip())
            and 0 < len(item['checked_text']) <= int(os.getenv('OPENAI_MAX_INPUT_CHARS','100000')))


def result_text(item):
    from miniapp_tools import running_in_cabinet
    if item['kind'] != 'meeting' or item['status'] != 'passed' or not item['checked_text'] or running_in_cabinet.get():
        return material_text(item)
    text = f"Расшифровка готова\n{source_label(item)}\n{moment(item['created_at'])}"
    if item.get('capture_partial'):
        text += '\nНеполная запись. Текст относится к сохранённой части встречи.'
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
    if eligible(item):
        rows.append([button('Проверить очищенный текст', f'v:clean:{ident}')])
        rows.append([button('Исправить текст', f'v:edit:{ident}')])
    if check_history(ident, item['user_id']):
        rows.append([button('Версии проверки', f'v:history:{ident}:0')])
    if item['draft_id']:
        rows.append([button('Карточки и предложения',f'r:list:{item["draft_id"]}')])
    elif store.is_text_event(item) and item['raw_text']:
        rows.append([button('Открыть черновик события', f't:event:{ident}')])
    elif item['kind'] == 'text_card' and item['raw_text']:
        rows.append([button('Создать черновик', f't:card:{ident}')])
    if item['protocol_text']:
        rows.append([button('Протокол',f'm:view:{ident}:protocol:0')])
    elif item['kind'] == 'meeting' and cabinet_paused():
        state = local_protocol.state(item)
        if state in {'available', 'failed'}:
            label = 'Повторить подготовку протокола' if state == 'failed' else 'Подготовить протокол'
            rows.append([button(label, f'm:protocol:{ident}')])
        elif state in {'queued', 'running'}:
            rows.append([button('Проверить готовность протокола', f'm:protocol-status:{ident}')])
    elif item['kind'] == 'meeting' and item['status'] == 'passed' and cabinet_url():
        rows.extend(cabinet_keyboard(ident).inline_keyboard)
    elif can_prepare_protocol(item):
        label = 'Подготовить протокол заново' if store.can_retry_generation(item) else 'Подготовить протокол'
        rows.append([button(label,f'm:consent:{ident}')])
    if item['raw_text'] or item['recording_name']:
        rows.append([button('Скачать файлы',f'm:files:{ident}')])
    if item['kind'] not in {'text_card', 'text_event'}:
        rows.append([button('Файлы и ссылки Nextcloud', f'm:sources:{ident}')])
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
        if f'm:files:{ident}' in shortcuts:
            actions.append(shortcuts[f'm:files:{ident}'])
        if f'm:view:{ident}:protocol:0' in shortcuts:
            actions.append(button('Читать протокол', f'm:view:{ident}:protocol:0'))
        if actions:
            result.append(actions)
        result.append([button('Другие действия', f'm:details:{ident}'), button('К расшифровкам', 'm:transcripts:0')])
        return markup(result)
    rows.append([button(MATERIALS,'m:history:0'),button(HOME,'m:home')])
    return markup(rows)


async def present(query: CallbackQuery, text: str, keyboard, *, preserve_progress: bool = False) -> None:
    if not query.message:
        return
    if preserve_progress:
        await query.message.answer(text, reply_markup=keyboard, parse_mode=None)
        return
    try:
        await query.message.edit_text(text,reply_markup=keyboard,parse_mode=None)
    except TelegramBadRequest as exc:
        if 'message is not modified' not in str(exc):
            await query.message.answer(text,reply_markup=keyboard,parse_mode=None)


async def send_material(message: Message, material_id: str, user_id: int) -> None:
    item = store.get_material(material_id,user_id)
    if item:
        await message.answer(result_text(item),reply_markup=material_buttons(item),parse_mode=None)


async def show_local_protocol(query, item, *, enqueue=False):
    ident = item['id']
    current = local_protocol.enqueue(item['user_id'], ident) if enqueue else local_protocol.state(item)
    if item['status'] == 'passed' and item['protocol_text']:
        current = 'done'
    labels = {
        'queued': 'Протокол в очереди. К этой встрече можно вернуться позже.',
        'running': 'Готовлю протокол на сервере.',
        'done': 'Протокол готов.',
        'busy': 'Другой ваш протокол уже готовится. Попробуйте позже.',
        'failed': 'Подготовить протокол не удалось. Попробуйте ещё раз.',
        'too-long': 'Для протокола нужна расшифровка до 100 000 символов.',
        'available': 'Протокол ещё не запущен.',
    }
    rows = []
    if current in {'queued', 'running'}:
        rows.append([button('Проверить готовность', f'm:protocol-status:{ident}')])
    elif current in {'available', 'failed'}:
        rows.append([button('Подготовить протокол', f'm:protocol:{ident}')])
    elif current == 'done':
        rows.append([button('Читать протокол', f'm:view:{ident}:protocol:0')])
    rows.append([button('К встрече', f'm:open:{ident}')])
    await present(query, labels.get(current, 'Протокол для этой встречи пока недоступен.'), markup(rows))


async def history(message: Message, user_id: int, offset: int = 0, query=None, *, transcripts=False) -> None:
    entries = store.recent_materials(user_id,offset,9,meetings_only=transcripts)
    rows = []
    summaries = []
    tz = ZoneInfo(os.getenv('MEETING_TIMEZONE','Europe/Moscow'))
    for number, item in enumerate(entries[:8], start=offset+1):
        stamp = datetime.fromtimestamp(item['created_at'],tz).strftime('%d.%m.%Y %H:%M')
        state = 'Готово' if item['status'] == 'passed' else STATUS_LABELS.get(item['status'],'Сохранено')
        name = source_label(item)
        summaries.append(f"{number}. {name[:60]} · {stamp}\n{state}" +
                         (f" · К проверке: {item['pending_count']}" if item['draft_id'] else ''))
        label = f"{number}. {stamp} · {name[:28]}"
        rows.append([button(label,f'm:open:{item["id"]}')])
    nav = []
    route = 'transcripts' if transcripts else 'history'
    if offset:
        nav.append(button('Назад',f'm:{route}:{max(0,offset-8)}'))
    if len(entries) > 8:
        nav.append(button('Старые записи' if transcripts else 'Далее',f'm:{route}:{offset+8}'))
    if nav:
        rows.append(nav)
    if transcripts:
        rows.append([button('В главное меню','m:home')])
        text = ('Мои расшифровки\n\n' + '\n\n'.join(summaries) + '\n\nНажмите на нужную запись.'
                if entries else 'Расшифровок пока нет. Прикрепите аудио или видео, и здесь появится готовый текст.')
    else:
        # Preserve access to drafts created before the materials table migration.
        rows.append([button('Ранее сохранённые предложения','m:legacy'),button(HOME,'m:home')])
        rows.append([button('Задачи в Deck','d:back'),button('Записи без расшифровки','m:repair')])
        from telegram_receipts import attention
        if attention(user_id,1):
            rows.append([button('Прерванные действия','m:received')])
        text = ('Мои материалы\n\n' + '\n\n'.join(summaries) + '\n\nВыберите результат:'
                if entries else 'Материалов пока нет. Создайте карточку или отправьте запись встречи.')
    if query:
        await present(query,text,markup(rows))
    else:
        await message.answer(text,reply_markup=markup(rows),parse_mode=None)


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
                        await nc.download_recording(name,destination,folder=item['storage_folder'])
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
    raw_view = action == 'raw' or (action == 'view' and len(parts) == 5 and parts[3] == 'raw')
    if (action == 'download' or raw_view) and (query.message.chat.type != 'private' or query.message.chat.id != user_id):
        await query.answer('Исходники доступны в личном чате с ботом.' if raw_view
                           else 'Скачивание доступно в личном чате с ботом.', show_alert=True)
        return
    if action == 'section':
        await query.answer()
        await present(query, *section(parts[2] if len(parts) == 3 else 'more'))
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
            await present(query, help_text(), help_keyboard())
        else:
            owner_message = query.message.model_copy(update={'from_user': query.from_user})
            await (diagnostics_handler if action == 'diagnostics' else cancel_handler)(owner_message)
        return
    if action == 'home':
        reset_input(user_id)
        await query.answer()
        await query.message.answer(home_text(),reply_markup=menu_keyboard())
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
    if not item:
        await query.answer('Материал недоступен.',show_alert=True)
        return
    await query.answer()
    if action == 'open':
        await present(query,result_text(item),material_buttons(item),
                      preserve_progress=item['status'] in {'queued','transcribing','checking','saving'})
    elif action == 'details' and item['kind'] == 'meeting':
        await present(query, material_text(item), material_buttons(item, details=True))
    elif action in {'protocol', 'protocol-status'} and item['kind'] == 'meeting' and cabinet_paused():
        await show_local_protocol(query, item, enqueue=action == 'protocol')
    elif action in {'raw', 'view'}:
        if action == 'view' and (len(parts) != 5 or parts[3] not in {'raw','checked','protocol'}):
            return
        variant, page_number = ('raw', '0') if action == 'raw' else (parts[3], parts[4])
        fields = {'raw':'raw_text','checked':'checked_text','protocol':'protocol_text'}
        content = visible_document(item[fields[variant]])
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
        await present(query,f'{source_label(item)} · {moment(item["created_at"])}\nСтраница {index+1} из {len(chunks)}\n\n{chunks[index]}',markup(rows),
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
        lines = ['Файлы встречи в Nextcloud',
                 'Для открытия войдите в Nextcloud под своей учётной записью.' if browser_links else
                 'Браузерный адрес Nextcloud сейчас недоступен. Файлы можно скачать в личном чате.']
        rows = []
        for source in sources:
            lines.append(f"\n{source['label']}\nПапка: {source['folder']}\n{source['message']}")
            if browser_links and source.get('url'):
                rows.append([InlineKeyboardButton(text=source['label'], url=source['url'])])
        if item['recording_name'] or item['raw_text'] or item['checked_text'] or item['protocol_text']:
            rows.append([button('Скачать файлы в Telegram', f'm:files:{item["id"]}')])
        rows.append([button('К итогам', f'm:open:{item["id"]}'), button(HOME, 'm:home')])
        await present(query, '\n'.join(lines), markup(rows),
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
    elif action == 'consent':
        if item['kind'] == 'meeting' and cabinet_paused():
            await show_local_protocol(query, item)
            return
        if item['kind'] == 'meeting' and cabinet_url():
            await present(query, 'Подготовьте протокол локально в кабинете.', cabinet_keyboard(item['id']))
            return
        if item['status'] != 'passed' or (item['generation_state'] != 'ready' and not store.can_retry_generation(item)):
            await present(query,material_text(item),material_buttons(item))
            return
        await present(query,'Подготовить протокол?\n\nПроверенная копия будет отправлена во внешний сервис OpenAI. '
                      'Исходная запись не отправляется. Локальная проверка может пропустить чувствительные данные. '
                      'Отключение хранения ответа не исключает журналы безопасности сервиса.\n\n'
                      'Объекты Nextcloud будут создаваться только после отдельного подтверждения.',
                      markup([[button('Посмотреть копию',f'm:view:{item["id"]}:checked:0')],
                              [button('Согласен, подготовить',f'gpt:{item["id"]}:{store.generation_version(item)}')],
                              [button('Назад',f'm:open:{item["id"]}')]]))
