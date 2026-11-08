"""Phone-friendly navigation and durable material views."""
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.methods import SendDocument
from aiogram.types import (BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup)

import workflow_store as store

router = Router(name='materials')
CARD, MEETING, MATERIALS, HELP, HOME = 'Создать карточку', 'Обработать встречу', 'Мои материалы', 'Помощь', 'Меню'
EVENT = 'Создать событие'
PROTOCOL_REGION_UNAVAILABLE = ('OpenAI отклонил запрос из региона, где работает бот. Расшифровка сохранена. '
                               'Администратору нужно проверить условия доступа к генератору.')
PROTOCOL_KEY_UNAVAILABLE = ('OpenAI отклонил ключ API. Расшифровка сохранена. '
                            'Повторите подготовку протокола после замены ключа администратором.')
MENU_LABELS = {CARD, MEETING, MATERIALS, HELP, HOME, EVENT, 'Конференции', 'Мне выполнить', 'Мне проверить',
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
    return str(user_id) in {part.strip() for part in os.getenv('ALLOWED_TELEGRAM_USER_IDS','').split(',')}


def menu_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=CARD),KeyboardButton(text=MEETING)],
                                         [KeyboardButton(text=EVENT),KeyboardButton(text='Состояние проекта')],
                                         [KeyboardButton(text='Встречи сегодня'),KeyboardButton(text='Свободное время')],
                                         [KeyboardButton(text='Мне выполнить'),KeyboardButton(text='Мне проверить')],
                                         [KeyboardButton(text='Спросить Wiki'),KeyboardButton(text='История проектов')],
                                         [KeyboardButton(text='Отчёт проектного офиса'),KeyboardButton(text='Отчёт по сотруднику')],
                                         [KeyboardButton(text='Активные встречи'),KeyboardButton(text='Конференции')],
                                         [KeyboardButton(text=MATERIALS),KeyboardButton(text=HELP)]],
                               resize_keyboard=True,is_persistent=True,
                               input_field_placeholder='Выберите действие или отправьте текст')


def button(text: str, callback: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text[:60],callback_data=callback)


def markup(rows: list) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def home_text() -> str:
    return ('Что хотите сделать?\n\n'
            '«Создать карточку» — поручение текстом или голосом.\n'
            '«Обработать встречу» — запись созвона, расшифровка и протокол.\n'
            'Ссылку на Телемост можно просто прислать: запись начнётся автоматически. «Активные встречи» — управление записями.\n'
            '«Создать событие» — встреча в календаре по отдельному запросу.\n'
            '«Мне выполнить» и «Мне проверить» — личные задачи и контроль результата.\n'
            '«Встречи сегодня» и «Свободное время» — календари и подбор интервалов.\n'
            '«Спросить Wiki» — короткие ответы по доступным статьям со ссылками.\n'
            '«История проектов» — изменения карточек и Wiki с автором и временем из журнала.\n'
            '«Отчёт проектного офиса» и «Отчёт по сотруднику» — результаты периода и текущее состояние задач.\n'
            '«Состояние проекта» — статья Wiki и обзорная карточка с подтверждённым обновлением.\n'
            '«Мои материалы» — результаты, предложения и задачи Deck.\n'
            '«Помощь» — все действия, повторная обработка и диагностика.\n'
            'Перед работой подключите личный Nextcloud: /account.\n'
            'Создание объектов — после вашего подтверждения.')


def help_text() -> str:
    return ('Как пользоваться\n\n1. Выберите «Создать карточку» или «Обработать встречу».\n'
            '2. Отправьте текст, голос или аудио/видеофайл.\n'
            '3. Откройте результат, исправьте поля и подтвердите нужные действия.\n\n'
            'Пример карточки: Подготовить баннер; доска: Маркетинг; исполнитель: Анна; срок: 2026-10-15.\n\n'
            'Пример события: /event Обсуждение проекта; начало: завтра в 14:00; длительность: 45 минут. '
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
            'Во время проверки дождитесь сообщения о завершении. Затем нажмите «Подготовить протокол», '
            'проверьте предложения и подтвердите нужные по одному.\n\n'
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
            '/materials — материалы; /drafts — предложения; /reprocess — записи без расшифровки; '
            '/account — личный Nextcloud; /status — диагностика; /cancel — отмена ввода.\n'
            '«Меню» или /cancel отменяет текущий ввод. Сохранённые материалы остаются.')


def help_keyboard() -> InlineKeyboardMarkup:
    return markup([[button('Личный Nextcloud', 'a:status')],
                   [button('История проектов', 'h:list:0')],
                   [button('Отчёт офиса', 'rep:office:0'), button('Отчёт сотрудника', 'rep:people:0')],
                   [button('Состояние проекта', 'ps:boards:0')],
                   [button('Спросить Wiki', 'w:ask')],
                   [button('Встречи сегодня', 'cal:today'), button('Свободное время', 'cal:free')],
                   [button('Мне выполнить', 'p:role:do'), button('Мне проверить', 'p:role:check')],
                   [button('Задачи в Deck', 'd:back'), button('Карточки и предложения', 'm:legacy')],
                   [button('Записи без расшифровки', 'm:repair')],
                   [button('Диагностика', 'm:diagnostics'), button('Отменить ввод', 'm:cancel')],
                   [button(MATERIALS, 'm:history:0'), button(HOME, 'm:home')]])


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


def material_text(item: dict) -> str:
    kind = 'Событие' if store.is_text_event(item) else ('Встреча' if item['kind'] == 'meeting' else 'Карточка')
    text = f"{kind}: {item['source_name']}\n{STATUS_LABELS.get(item['status'],'Сохранено')}"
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
        text += '\n\nГотовлю протокол. Дождитесь сообщения о готовности.'
    elif item['generation_state'] == 'attention':
        reason = {'openai_region': PROTOCOL_REGION_UNAVAILABLE, 'openai_auth': PROTOCOL_KEY_UNAVAILABLE}
        text += '\n\n' + reason.get(item.get('failure_stage'),
                    'Получение протокола не подтверждено. Администратору нужно проверить результат; повторный запрос заблокирован.')
    elif item['generation_state'] == 'done':
        text += '\n\nПротокол и предложения готовы к просмотру.'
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


def material_buttons(item: dict) -> InlineKeyboardMarkup:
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
    elif (item['kind'] == 'meeting' and item['status'] == 'passed'
          and (item['generation_state'] == 'ready' or store.can_retry_generation(item))
          and os.getenv('OPENAI_API_KEY','').strip()
          and len(item['checked_text']) <= int(os.getenv('OPENAI_MAX_INPUT_CHARS','100000'))):
        label = 'Подготовить протокол заново' if store.can_retry_generation(item) else 'Подготовить протокол'
        rows.append([button(label,f'm:consent:{ident}')])
    if item['raw_text'] or item['recording_name']:
        rows.append([button('Скачать файлы',f'm:files:{ident}')])
    if item['kind'] not in {'text_card', 'text_event'}:
        rows.append([button('Файлы и ссылки Nextcloud', f'm:sources:{ident}')])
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
        await message.answer(material_text(item),reply_markup=material_buttons(item),parse_mode=None)


async def history(message: Message, user_id: int, offset: int = 0, query=None) -> None:
    entries = store.recent_materials(user_id,offset,9)
    rows = []
    summaries = []
    tz = ZoneInfo(os.getenv('MEETING_TIMEZONE','Europe/Moscow'))
    for number, item in enumerate(entries[:8], start=offset+1):
        stamp = datetime.fromtimestamp(item['created_at'],tz).strftime('%d.%m')
        state = STATUS_LABELS.get(item['status'],'Сохранено')
        summaries.append(f"{number}. {item['source_name'][:60]} · {stamp}\n{state}" +
                         (f" · К проверке: {item['pending_count']}" if item['draft_id'] else ''))
        rows.append([button(f"{number}. {item['source_name'][:45]}",f'm:open:{item["id"]}')])
    nav = []
    if offset:
        nav.append(button('Назад',f'm:history:{max(0,offset-8)}'))
    if len(entries) > 8:
        nav.append(button('Далее',f'm:history:{offset+8}'))
    if nav:
        rows.append(nav)
    # Preserve access to drafts created before the materials table migration.
    rows.append([button('Ранее сохранённые предложения','m:legacy'),button(HOME,'m:home')])
    rows.append([button('Задачи в Deck','d:back'),button('Записи без расшифровки','m:repair')])
    from telegram_receipts import attention
    if attention(user_id,1):
        rows.append([button('Прерванные действия','m:received')])
    text = 'Мои материалы\n\n' + '\n\n'.join(summaries) + '\n\nВыберите результат:' if entries else 'Материалов пока нет. Создайте карточку или отправьте запись встречи.'
    if query:
        await present(query,text,markup(rows))
    else:
        await message.answer(text,reply_markup=markup(rows),parse_mode=None)


@router.message(Command('materials'))
async def materials_command(message: Message) -> None:
    if message.from_user and authorized(message.from_user.id):
        await history(message,message.from_user.id)


async def send_original_recording(query, item: dict, user_id: int) -> None:
    import identity
    import media_jobs
    import nextcloud_objects as nc
    from media_limits import safe_filename

    name = item['recording_name']
    telegram = None if name else media_jobs.telegram_original(item['id'],user_id)
    if not name and not telegram:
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
    if action == 'download' and (query.message.chat.type != 'private' or query.message.chat.id != user_id):
        await query.answer('Скачивание доступно в личном чате с ботом.', show_alert=True)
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
        from material_checks import clear_input
        clear_input(user_id)
        store.cancel_ready_actions(user_id)
        store.set_input_mode(user_id,None)
        store.clear_edit_request(user_id)
        from review_ui import _deck_edit_requests
        _deck_edit_requests.pop(user_id,None)
        await query.answer()
        await query.message.answer(home_text(),reply_markup=menu_keyboard())
        return
    if action == 'repair':
        await query.answer()
        # Callback messages belong to the bot; use the authenticated callback owner.
        owner_message = query.message.model_copy(update={'from_user':query.from_user})
        await reprocess_handler(owner_message)
        return
    if action == 'history':
        try:
            offset = max(0,int(parts[2]))
        except (ValueError,IndexError):
            await query.answer('Откройте список заново.')
            return
        await query.answer()
        await history(query.message,user_id,offset,query)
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
        await present(query,material_text(item),material_buttons(item),
                      preserve_progress=item['status'] in {'queued','transcribing','checking','saving'})
    elif action == 'raw':
        await present(query,'Исходный текст\n\nПоказать исходник в этом чате? Текст будет передан и сохранён на стороне Telegram.',
                      markup([[button('Показать текст',f'm:view:{item["id"]}:raw:0')],[button('Назад',f'm:open:{item["id"]}')]]),
                      preserve_progress=item['status'] in {'queued', 'transcribing', 'checking', 'saving'})
    elif action == 'view':
        if len(parts) != 5 or parts[3] not in {'raw','checked','protocol'}:
            return
        fields = {'raw':'raw_text','checked':'checked_text','protocol':'protocol_text'}
        content = item[fields[parts[3]]]
        if parts[3] in {'raw','checked'} and '## Текст с таймкодами' in content:
            content = content.split('## Текст с таймкодами',1)[1].strip()
        chunks = pages(content)
        try:
            index = max(0,min(int(parts[4]),len(chunks)-1))
        except ValueError:
            return
        row = []
        if index:
            row.append(button('Назад',f'm:view:{item["id"]}:{parts[3]}:{index-1}'))
        if index + 1 < len(chunks):
            row.append(button('Далее',f'm:view:{item["id"]}:{parts[3]}:{index+1}'))
        rows = [row] if row else []
        rows.append([button('К итогам',f'm:open:{item["id"]}')])
        await present(query,f'{item["source_name"]}\nСтраница {index+1} из {len(chunks)}\n\n{chunks[index]}',markup(rows))
    elif action == 'files':
        from media_jobs import telegram_original
        rows = []
        if item['recording_name'] or telegram_original(item['id'],user_id):
            label = 'Оригинальная запись' if item['recording_name'] else 'Оригинальная запись из Telegram'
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
        if item['recording_name'] or item['raw_text'] or item['checked_text']:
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
        document = BufferedInputFile(item[fields[parts[3]]].encode('utf-8'),filename=f'{stem}_{suffix}.md')
        await query.message.answer_document(document,caption='Материал сохранён; вернуться можно через «Мои материалы».')
    elif action == 'consent':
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
