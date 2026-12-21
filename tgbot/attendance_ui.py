"""Explicit personal Talk attendance observations, independently of recording."""
from datetime import datetime
import logging
import os
from zoneinfo import ZoneInfo

from aiogram import F,Router
from aiogram.types import InlineKeyboardButton

import conference_attendance as attendance
import conference_workflow as flow
import history_ui
import material_ui as ui
import nextcloud_objects as nc

router = Router(name='attendance')
STATES = {'active':'Учёт включён','stopped':'Учёт остановлен','ended':'Наблюдаемый звонок завершился'}


def navigation():
    return [[ui.button('Мой учёт участия','aw:list:0'),ui.button('Комнаты Talk','cf:rooms:0')],
            [ui.button(ui.HOME,'m:home')]]


def stamp(value):
    if not value:return 'ещё нет'
    return datetime.fromtimestamp(value,ZoneInfo(os.getenv('MEETING_TIMEZONE','Europe/Moscow'))).strftime('%d.%m.%Y %H:%M:%S %Z')


async def confirmation(message,value):
    starting = value['action']=='start'
    text = ('Включить учёт участия в этом звонке?' if starting else 'Остановить учёт участия?')
    text += '\nКомната: '+value['room']['title']+'\nПроект: '+value['board']['title']
    if starting:
        text += ('\nЗвонок начался: '+stamp(value['room']['call_start'])+
                 '\n\nБот будет примерно раз в 30 секунд читать состав этого звонка. '
                 'Сохраняются аккаунты подключённых участников и моменты наблюдений. '
                 'Звук не записывается. Новый звонок автоматически не отслеживается. '
                 'Время входа, выхода и длительность участия из наблюдений не вычисляются.')
    else:text += '\nСохранённые наблюдения останутся в ваших отчётах при наличии доступа к проекту и комнате.'
    await message.answer(text,parse_mode=None,reply_markup=ui.markup([
        [ui.button('Включить учёт' if starting else 'Остановить учёт',f'o:confirm:{value["token"]}')],
        [ui.button('Отменить',f'o:cancel:{value["token"]}')]]))


async def boards(message,user,token,page=0):
    await flow.account(user)
    saved = flow.read_view(user,token)
    if saved.get('kind')!='room':raise ValueError('Откройте комнату заново.')
    values = await nc.list_boards(include_readonly=True)
    page = min(max(0,page),max(0,(len(values)-1)//12))
    rows = [[ui.button(str(board.get('title') or board['id'])[:160],f'aw:project:{token}:{int(board["id"])}')]
            for board in values[page*12:(page+1)*12]]
    if page:rows.append([ui.button('← Назад',f'aw:boards:{token}:{page-1}')])
    if (page+1)*12<len(values):rows.append([ui.button('Дальше →',f'aw:boards:{token}:{page+1}')])
    await message.answer('С каким проектом связать участие в этом звонке?' if values else 'Доступных проектов нет.',
                         reply_markup=ui.markup(rows+navigation()),parse_mode=None)


async def status(message,user,ident):
    value = await attendance.checked_watch(user,ident)
    watch = value['watch']
    text = ('Учёт участия Talk\nКомната: '+value['room']['title']+'\nПроект: '+value['board']['title']+
            '\nНаблюдаемый звонок: '+stamp(watch['call_start'])+'\n'+STATES[watch['status']]+
            '\nПоследнее подтверждённое наблюдение: '+stamp(watch['last_success']))
    if watch['last_outcome'] not in {None,'ok'}:
        text += '\nВ последних наблюдениях есть пропуски или неполнота. Отсутствие данных не означает отсутствия человека.'
    rows = [[ui.button('Обновить статус',f'aw:status:{ident}')]]
    if watch['status']=='active':rows.append([ui.button('Остановить учёт',f'aw:stop:{ident}')])
    rows += [[InlineKeyboardButton(text='Открыть Talk',url=nc._public_url('/call/'+watch['room_token']))],*navigation()]
    text += '\n\nПодтверждённые наблюдения доступны в отчёте сотрудника. Периоды между опросами не подтверждены.'
    await message.answer(text,reply_markup=ui.markup(rows),parse_mode=None)


async def listing(message,user,page=0):
    await flow.account(user)
    values = attendance.watches()
    page = min(max(0,page),max(0,(len(values)-1)//12))
    rows,hidden = [],0
    for watch in values[page*12:(page+1)*12]:
        try:value = await attendance.checked_watch(user,watch['id'])
        except Exception:
            hidden += 1
            continue
        rows.append([ui.button((value['room']['title']+' · '+STATES[watch['status']])[:160],f'aw:status:{watch["id"]}')])
    if page:rows.append([ui.button('← Назад',f'aw:list:{page-1}')])
    if (page+1)*12<len(values):rows.append([ui.button('Дальше →',f'aw:list:{page+1}')])
    text = ('Мой учёт участия в Talk' if values else 'Учёт участия пока не включён. Выберите активный звонок в комнатах Talk.')
    if hidden:text += '\nЧасть источников недоступна; их сведения скрыты.'
    await message.answer(text,reply_markup=ui.markup(rows+navigation()),parse_mode=None)


@router.callback_query(F.data.startswith('aw:'))
async def callback(query):
    user = query.from_user.id
    if not history_ui.allowed(query.message,user):
        await query.answer('Нет доступа.',show_alert=True)
        return
    await query.answer()
    try:
        await flow.account(user)
        history_ui.prepare(user)
        parts = query.data.split(':')
        if parts[1]=='list':await listing(query.message,user,int(parts[2]))
        elif parts[1]=='boards':await boards(query.message,user,parts[2],int(parts[3]))
        elif parts[1]=='project':
            saved = flow.read_view(user,parts[2])
            if saved.get('kind')!='room':raise ValueError('Откройте комнату заново.')
            await confirmation(query.message,await attendance.stage_start(user,saved['room_token'],int(parts[3])))
        elif parts[1]=='status':await status(query.message,user,parts[2])
        elif parts[1]=='stop':await confirmation(query.message,await attendance.stage_stop(user,parts[2]))
        else:raise ValueError('Откройте учёт участия заново.')
    except ValueError as exc:
        await query.message.answer(str(exc),reply_markup=ui.markup(navigation()),parse_mode=None)
    except Exception as exc:
        logging.warning('Attendance source unavailable (%s)',type(exc).__name__)
        await query.message.answer('Не удалось подтвердить доступ к учёту участия.',reply_markup=ui.markup(navigation()))


async def confirm(query,claimed,token):
    try:
        value = await attendance.execute(query.from_user.id,claimed,token)
        await query.message.answer(STATES[value['status']],parse_mode=None,
            reply_markup=ui.markup([[ui.button('Статус учёта',f'aw:status:{value["watch_id"]}')],*navigation()]))
    except ValueError as exc:
        await query.message.answer(str(exc),reply_markup=ui.markup(navigation()),parse_mode=None)
    except Exception as exc:
        logging.warning('Attendance confirmation unavailable (%s)',type(exc).__name__)
        await query.message.answer('Не удалось подтвердить изменение учёта. Откройте его текущий статус.',
                                   reply_markup=ui.markup(navigation()))
