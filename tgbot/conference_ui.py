"""Personal Talk selection, project association and explicit recording controls."""
from datetime import datetime
import logging
import os
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton

import conference_import as imports
import conference_workflow as flow
import history_ui
import material_ui as ui
import nextcloud_objects as nc
import talk_api as talk
import talk_recording_files
import workflow_store as store

router = Router(name='conferences')
LABEL = 'Конференции'
PHASES = {'requesting_start':'Отправляю запрос запуска', 'starting':'Talk запускает запись',
          'recording':'Talk подтвердил активную запись', 'stopping':'Отправляю запрос остановки',
          'awaiting_file':'Запись больше не активна; файл ещё не получен',
          'failed':'Talk сообщил об ошибке записи', 'rejected':'Talk отклонил запуск записи',
          'attention':'Результат запроса не подтверждён; повтор не отправляется'}


def navigation():
    return [[ui.button('Комнаты Talk','cf:rooms:0'),ui.button('Мои записи Talk','cf:runs:0')],
            [ui.button('Учёт участия','aw:list:0')],
            [ui.button(ui.HOME,'m:home')]]


async def home(message, user):
    await flow.account(user)
    history_ui.prepare(user)
    await message.answer('Конференции Talk\n\nВыберите доступную комнату и проект. '
        'Запись запускается после предпросмотра и подтверждения; для неё нужен '
        'настроенный сервер записи и права модератора комнаты.',
        reply_markup=ui.markup(navigation()),parse_mode=None)


def page_range(values, page, size=12):
    page = min(max(0,page),max(0,(len(values)-1)//size))
    return page,values[page*size:(page+1)*size]


async def rooms(message, user, page=0):
    await flow.account(user)
    source = await talk.rooms()
    values = source['rooms']
    page,visible = page_range(values,page)
    rows = []
    for room in visible:
        view = flow.view(user,{'kind':'room','room_token':room['token']})
        rows.append([ui.button(room['title'][:160],f'cf:room:{view}')])
    if page:rows.append([ui.button('← Назад',f'cf:rooms:{page-1}')])
    if (page+1)*12<len(values):rows.append([ui.button('Дальше →',f'cf:rooms:{page+1}')])
    rows += navigation()
    text = 'Выберите комнату Talk.' if values else 'Доступных комнат Talk не найдено. Попросите организатора предоставить доступ.'
    if not source['capabilities'].recording:
        text += '\nЗапись на сервере не включена. Администратору нужно настроить Recording backend.'
    await message.answer(text,reply_markup=ui.markup(rows),parse_mode=None)


async def room(message, user, token):
    await flow.account(user)
    saved = flow.read_view(user,token)
    if saved.get('kind')!='room':raise ValueError('Откройте список комнат заново.')
    current = await talk.room_snapshot(saved['room_token'])
    value = current['room']
    text = value['title']+'\n'+('Звонок активен.' if value['has_call'] else 'Активного звонка нет.')
    rows = [[InlineKeyboardButton(text='Открыть Talk',url=nc._public_url('/call/'+value['token']))]]
    if value['has_call'] and value['call_start']>0:
        rows.append([ui.button('Включить учёт участия',f'aw:boards:{token}:0')])
    if not current['capabilities'].recording:
        text += '\nЗапись на сервере не настроена.'
    elif not value['moderator'] or value['read_only']:
        text += '\nДля управления записью нужны права владельца или модератора.'
    elif value['has_call'] and value['recording']==0:
        rows.append([ui.button('Выбрать проект и запись',f'cf:boards:{token}:0')])
    elif value['recording'] in talk.ACTIVE:
        text += '\nВ Talk уже есть активная или запускаемая запись.'
    elif value['recording']==5:
        text += '\nTalk сообщает об ошибке записи. Проверьте её в комнате.'
    rows += navigation()
    await message.answer(text,reply_markup=ui.markup(rows),parse_mode=None)


async def boards(message, user, token, page=0):
    await flow.account(user)
    saved = flow.read_view(user,token)
    if saved.get('kind')!='room':raise ValueError('Откройте комнату заново.')
    values = await nc.list_boards(include_readonly=True)
    page,visible = page_range(values,page)
    rows = [[ui.button(str(board.get('title') or board['id'])[:160],f'cf:project:{token}:{int(board["id"])}')]
            for board in visible]
    if page:rows.append([ui.button('← Назад',f'cf:boards:{token}:{page-1}')])
    if (page+1)*12<len(values):rows.append([ui.button('Дальше →',f'cf:boards:{token}:{page+1}')])
    rows += navigation()
    await message.answer('С каким проектом связать запись?' if values else 'Доступных проектных досок нет.',
                         reply_markup=ui.markup(rows),parse_mode=None)


async def project(message, user, token, board_id):
    await flow.account(user)
    saved = flow.read_view(user,token)
    if saved.get('kind')!='room':raise ValueError('Откройте комнату заново.')
    board = await flow.project(board_id)
    view = flow.view(user,{'kind':'start','room_token':saved['room_token'],'board_id':board_id})
    await message.answer('Проект: '+board['title']+'\nЧто записывать?',parse_mode=None,
        reply_markup=ui.markup([[ui.button('Звук',f'cf:preview:{view}:audio'),
                                ui.button('Видео и звук',f'cf:preview:{view}:video')],*navigation()]))


async def preview(message, user, token, mode):
    await flow.account(user)
    value = flow.read_view(user,token)
    if value.get('kind')!='start':raise ValueError('Выберите проект заново.')
    staged = await flow.stage_start(user,value['room_token'],value['board_id'],mode)
    await confirmation(message,staged)


async def confirmation(message, staged):
    action = 'Запустить' if staged['action']=='start' else 'Остановить'
    mode = 'звук' if staged['mode']=='audio' else 'видео и звук'
    text = (f'{action} запись Talk?\nКомната: {staged["room"]["title"]}\n'
            f'Проект: {staged["board"]["title"]}\nРежим: {mode}\n\n'
            'Создание протокола и публикация задач потребуют отдельных подтверждений.')
    await message.answer(text,parse_mode=None,reply_markup=ui.markup([
        [ui.button(action+' запись',f'o:confirm:{staged["token"]}')],
        [ui.button('Отменить',f'o:cancel:{staged["token"]}')]]))


async def status(message, user, ident):
    value = await flow.refresh(user,ident)
    saved,room,board = value['run'],value['room'],value['board']
    zone = ZoneInfo(os.getenv('MEETING_TIMEZONE','Europe/Moscow'))
    start = datetime.fromtimestamp(saved['call_start'],zone).strftime('%d.%m.%Y %H:%M %Z')
    material_id = imports.existing(user, ident)
    phase = 'Файл передан на обработку' if material_id else PHASES.get(saved['phase'], 'Требуется проверка состояния')
    text = f'Talk: {room["title"]}\nПроект: {board["title"]}\nЗвонок: {start}\n{phase}'
    rows = [[ui.button('Обновить статус',f'cf:status:{ident}')]]
    if saved['phase'] in {'starting','recording'}:
        rows.append([ui.button('Остановить запись',f'cf:stop:{ident}')])
    if material_id:
        rows.append([ui.button('Открыть материал', f'm:open:{material_id}')])
    elif saved['phase'] == 'awaiting_file':
        rows.append([ui.button('Найти файл записи', f'cf:files:{ident}:0')])
    if saved['phase']=='attention':
        text += '\nПроверьте результат в Talk. Обновление статуса выполняет только чтение; запрос записи не повторяется.'
    rows += [[InlineKeyboardButton(text='Открыть Talk',url=nc._public_url('/call/'+saved['room_token']))],*navigation()]
    await message.answer(text,reply_markup=ui.markup(rows),parse_mode=None)


async def recording_files(message, user, ident, page):
    state, choices = await imports.choices(user, ident)
    saved = state['run']
    page, visible = page_range(choices, page)
    zone = ZoneInfo(os.getenv('MEETING_TIMEZONE','Europe/Moscow'))
    rows = []
    for item in visible:
        when = datetime.fromtimestamp(item['published_at'], zone).strftime('%d.%m %H:%M')
        rows.append([ui.button(f'{when} · {item["name"][:80]}', f'cf:file:{ident}:{item["notice_id"]}')])
    if page:
        rows.append([ui.button('← Назад', f'cf:files:{ident}:{page-1}')])
    if (page+1)*12 < len(choices):
        rows.append([ui.button('Дальше →', f'cf:files:{ident}:{page+1}')])
    text = ('Выберите файл именно этого звонка. Время рядом с именем показывает появление файла в Nextcloud.'
            if visible else 'Уведомлений о готовой записи пока нет. Проверьте завершение загрузки в Talk.')
    rows.append([ui.button('Статус записи', f'cf:status:{saved["id"]}')])
    await message.answer(text, reply_markup=ui.markup(rows), parse_mode=None)


async def preview_import(message, user, ident, notice_id):
    token, value = await imports.stage(user, ident, notice_id)
    zone = ZoneInfo(os.getenv('MEETING_TIMEZONE','Europe/Moscow'))
    start = datetime.fromtimestamp(value['call_start'], zone).strftime('%d.%m.%Y %H:%M')
    file = value['file']
    text = (f'Файл: {file["name"]} ({file["size"] / 1024**2:.1f} МиБ)\n'
            f'Комната: {value["room_title"]}\nЗвонок: {start}\nПроект: {value["board"]["title"]}\n\n'
            'Подтвердите, что это запись выбранного звонка. Бот скачает файл и поставит его в очередь транскрибации.')
    await message.answer(text, parse_mode=None, reply_markup=ui.markup([
        [ui.button('Подтвердить импорт', f'o:confirm:{token}'),ui.button('Отмена', f'o:cancel:{token}')],
        [ui.button('Статус записи', f'cf:status:{ident}')]]))


async def runs(message, user, page=0):
    await flow.account(user)
    values = flow.own_sessions(user)
    page,visible = page_range(values,page)
    rows,hidden = [],0
    for saved in visible:
        try:
            value = await flow.refresh(user,saved['id'])
        except Exception:
            hidden += 1
            continue
        title = value['room']['title']+' · '+PHASES.get(value['run']['phase'],'проверить')
        rows.append([ui.button(title[:160],f'cf:status:{saved["id"]}')])
    if page:rows.append([ui.button('← Назад',f'cf:runs:{page-1}')])
    if (page+1)*12<len(values):rows.append([ui.button('Дальше →',f'cf:runs:{page+1}')])
    rows += navigation()
    text = 'Мои записи Talk' if values else 'Записей Talk, начатых этим аккаунтом через бот, пока нет.'
    if hidden:text += f'\nНе удалось подтвердить доступ к записям на этой странице: {hidden}. Их данные не показаны.'
    await message.answer(text,reply_markup=ui.markup(rows),parse_mode=None)


@router.message(Command('conference'))
@router.message(F.text == LABEL)
async def entry_message(message):
    user = message.from_user.id if message.from_user else None
    if not history_ui.allowed(message,user):return
    try:
        await home(message,user)
    except ValueError as exc:
        await message.answer(str(exc))
    except Exception as exc:
        logging.warning('Conference access not confirmed (%s)',type(exc).__name__)
        await message.answer('Не удалось проверить личный доступ к конференциям.')


@router.callback_query(F.data.startswith('cf:'))
async def callback(query):
    user = query.from_user.id
    if not history_ui.allowed(query.message,user):
        await query.answer('Нет доступа.',show_alert=True)
        return
    await query.answer()
    parts = query.data.split(':')
    try:
        await flow.account(user)
        history_ui.prepare(user)
        if parts[1]=='rooms':await rooms(query.message,user,int(parts[2]))
        elif parts[1]=='room':await room(query.message,user,parts[2])
        elif parts[1]=='boards':await boards(query.message,user,parts[2],int(parts[3]))
        elif parts[1]=='project':await project(query.message,user,parts[2],int(parts[3]))
        elif parts[1]=='preview':await preview(query.message,user,parts[2],parts[3])
        elif parts[1]=='status':await status(query.message,user,parts[2])
        elif parts[1]=='runs':await runs(query.message,user,int(parts[2]))
        elif parts[1]=='stop':await confirmation(query.message,await flow.stage_stop(user,parts[2]))
        elif parts[1]=='files':await recording_files(query.message,user,parts[2],int(parts[3]))
        elif parts[1]=='file':await preview_import(query.message,user,parts[2],talk_recording_files.positive_id(parts[3]))
        else:raise ValueError('Откройте конференции заново.')
    except ValueError as exc:
        await query.message.answer(str(exc),reply_markup=ui.markup(navigation()),parse_mode=None)
    except Exception as exc:
        logging.warning('Conference source unavailable (%s)',type(exc).__name__)
        await query.message.answer('Не удалось проверить Talk, проект или личные права. '
                                   'Действие не выполнялось; откройте статус записи.',reply_markup=ui.markup(navigation()))


async def confirm(query, claimed, token):
    try:
        result = await flow.execute(query.from_user.id,claimed,token)
        await query.message.answer(PHASES[result['phase']],parse_mode=None,
            reply_markup=ui.markup([[ui.button('Статус записи',f'cf:status:{result["run_id"]}')],*navigation()]))
    except ValueError as exc:
        await query.message.answer(str(exc),reply_markup=ui.markup(navigation()),parse_mode=None)
    except Exception as exc:
        logging.warning('Conference result needs review (%s)',type(exc).__name__)
        await query.message.answer('Результат управления записью требует проверки. Повтор не отправляется.',
                                   reply_markup=ui.markup(navigation()))


async def confirm_import(query, claimed, token):
    from miniapp_tools import running_in_cabinet
    user = query.from_user.id
    try:
        if not history_ui.allowed(query.message, user):
            raise ValueError('Импорт доступен только в личном чате владельца.')
        job = await imports.enqueue(user, query.message.chat.id, claimed, token, cabinet=running_in_cabinet.get())
    except ValueError as exc:
        store.finish_object_action(token, 'cancelled')
        await query.message.answer(str(exc), parse_mode=None, reply_markup=ui.markup(navigation()))
        return
    except Exception as exc:
        store.finish_object_action(token, 'cancelled')
        logging.warning('Talk recording could not be queued (%s)', type(exc).__name__)
        await query.message.answer('Не удалось подтвердить запись и поставить её в очередь.',
                                   reply_markup=ui.markup(navigation()))
        return
    await query.message.answer('Запись поставлена в очередь транскрибации. Результат появится в «Моих материалах».',
        reply_markup=ui.markup([[ui.button('Открыть материал', f'm:open:{job["material_id"]}')], *navigation()]))
