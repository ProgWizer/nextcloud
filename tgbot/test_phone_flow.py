"""Exercise real aiogram routing with a synthetic Telegram transport."""
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.types import CallbackQuery, Chat, Message, Update, User

import bot as app
import material_ui
import review_ui
import workflow_store as store
from identity_ui import IdentityMiddleware


class SyntheticSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls=[]

    async def close(self):
        pass

    async def make_request(self,bot,method,timeout=None):
        self.calls.append(method)
        if method.__api_method__=='answerCallbackQuery':
            return True
        return Message(message_id=len(self.calls)+100,date=datetime.now(timezone.utc),
                       chat=Chat(id=101,type='private'),from_user=User(id=999,is_bot=True,first_name='Бот'),
                       text=getattr(method,'text',None))

    async def stream_content(self,*args,**kwargs):
        yield b''


class PhoneFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_menu_card_edit_and_owner_protection_through_dispatcher(self):
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,{
                'REVIEW_DB_PATH':str(Path(directory)/'state.sqlite3'),'ALLOWED_TELEGRAM_USER_IDS':'101',
                'NEXTCLOUD_PUBLIC_URL':'http://nextcloud.example'},clear=True), \
                patch('identity.validate_current', new=AsyncMock()):
            store.initialize()
            session=SyntheticSession()
            client=Bot('999:synthetic-test-token',session=session)
            dispatcher=Dispatcher()
            dispatcher.update.outer_middleware(IdentityMiddleware())
            import personal_task_ui
            import report_ui
            import project_ui
            dispatcher.include_router(personal_task_ui.router)
            dispatcher.include_router(report_ui.router)
            dispatcher.include_router(project_ui.router)
            dispatcher.include_router(app.router)
            dispatcher.include_router(material_ui.router)
            dispatcher.include_router(review_ui.router)
            count=0
            async def send(text,user_id=101):
                nonlocal count
                count+=1
                message=Message(message_id=count,date=datetime.now(timezone.utc),chat=Chat(id=user_id,type='private'),
                                from_user=User(id=user_id,is_bot=False,first_name='Пользователь'),text=text)
                await dispatcher.feed_update(client,Update(update_id=count,message=message))
            async def click(data,user_id=101):
                nonlocal count
                count+=1
                message=Message(message_id=count,date=datetime.now(timezone.utc),chat=Chat(id=user_id,type='private'),
                                from_user=User(id=999,is_bot=True,first_name='Бот'),text='Черновик')
                query=CallbackQuery(id=str(count),from_user=User(id=user_id,is_bot=False,first_name='Пользователь'),
                                    chat_instance='synthetic',message=message,data=data)
                await dispatcher.feed_update(client,Update(update_id=count,callback_query=query))
            await send('/start')
            self.assertIn('Что хотите сделать?',session.calls[-1].text)
            self.assertEqual([button.text for row in session.calls[-1].reply_markup.keyboard for button in row],
                             ['Главное меню', 'Мои материалы', 'Задачи'])
            await send('Главное меню')
            self.assertIn('Главное меню', session.calls[-1].text)
            await send('Мои материалы')
            self.assertIn('материал', session.calls[-1].text.lower())
            await send('Задачи')
            self.assertEqual('Задачи', session.calls[-1].text)
            self.assertIn('Создать задачу', [b.text for row in session.calls[-1].reply_markup.inline_keyboard for b in row])
            await send('/transcripts')
            self.assertIn('Расшифровок пока нет', session.calls[-1].text)
            await send('/task')
            self.assertIn('Сначала я покажу черновик', session.calls[-1].text)
            await send('Подготовить баннер; срок: 2026-10-15')
            material=store.recent_materials(101)[0]
            item=store.list_items(material['draft_id'],101)[0]
            self.assertEqual(item['status'],'pending')
            await click(f'r:field:{item["id"]}:title')
            await send('Подготовить баннер для запуска')
            self.assertEqual(store.get_item(item['id'],101)['payload']['title'],'Подготовить баннер')
            request = store.get_edit_request(101)
            await click(f'r:save:{item["id"]}:{request["confirmation_token"]}')
            self.assertEqual(store.get_item(item['id'],101)['payload']['title'],'Подготовить баннер для запуска')
            await click(f'r:field:{item["id"]}:description')
            await send('Правка, которую решили отменить')
            await click(f'r:cancel:{item["id"]}')
            self.assertNotEqual(store.get_item(item['id'],101)['payload']['description'],'Правка, которую решили отменить')
            await send('Мои материалы')
            self.assertIn('Мои материалы',session.calls[-1].text)
            await click(f'm:open:{material["id"]}',user_id=202)
            self.assertEqual(session.calls[-1].text,'Нет доступа.')
            with patch('review_ui.nc.list_boards',new=AsyncMock(return_value=[{'id':1,'title':'Маркетинг'}])), \
                 patch('review_ui.nc.list_stacks',new=AsyncMock(return_value=[{'id':2,'title':'К выполнению'}])), \
                 patch('review_ui.nc.list_board_users',new=AsyncMock(return_value=[
                     {'uid':'reviewer-a','displayname':'Анна'}, {'uid':'reviewer-b','displayname':'Анна'}])), \
                 patch('review_ui.nc.create_card',new=AsyncMock(return_value='http://nextcloud.example/card/1')) as create:
                await click(f'r:board:{item["id"]}:1')
                await click(f'r:stack:{item["id"]}:2')
                await click(f'tc:draft:{item["id"]}', user_id=202)
                self.assertEqual(session.calls[-1].text, 'Нет доступа.')
                await click(f'tc:draft:{item["id"]}')
                first = session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data
                await click(first)
                await click(first)  # a repeated add is not a toggle back to off
                second = session.calls[-1].reply_markup.inline_keyboard[1][0].callback_data
                await click(second)
                save = session.calls[-1].reply_markup.inline_keyboard[-2][0].callback_data
                await click(save)
                await click(save)
                controllers = store.get_item(item['id'],101)['payload']['controllers']
                self.assertEqual({p['uid'] for p in controllers}, {'reviewer-a', 'reviewer-b'})
                await click(f'r:publish:{item["id"]}')
                await click(f'r:publish:{item["id"]}')
                create.assert_awaited_once()
            self.assertEqual(store.get_item(item['id'],101)['status'],'done')
            self.assertIn('Открыть результат',str(session.calls[-1].reply_markup))
            review_ui._deck_edit_requests[101] = {'field':'title','board_id':1,'stack_id':2,'card_id':3}
            with patch('review_ui.nc.get_card',new=AsyncMock(return_value={'id':3,'title':'Тест'})), \
                 patch('review_ui.nc.list_boards',new=AsyncMock(return_value=[{'id':1}])), \
                 patch('review_ui.nc.update_card',new=AsyncMock()) as update, \
                 patch('review_ui._show_deck_card',new=AsyncMock()):
                await send('Обновлённая существующая задача')
                update.assert_not_awaited()
                confirm = session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data
                await click(confirm)
                await click(confirm)
                update.assert_awaited_once()
                self.assertEqual(update.await_args.args[-1],{'title':'Обновлённая существующая задача'})
            with patch('review_ui.nc.get_card',new=AsyncMock(return_value={'id':3,'title':'Тест'})), \
                 patch('review_ui.nc.list_boards',new=AsyncMock(return_value=[{'id':1}])), \
                 patch('review_ui.nc.update_card',new=AsyncMock()) as update:
                await click('d:e:1:2:3:task_result')
                await send('План подготовлен, ссылка добавлена в описание')
                update.assert_not_awaited()
                confirm = session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data
                await click(confirm)
                update.assert_awaited_once()
                self.assertEqual(update.await_args.args[-1], {'task_result':'План подготовлен, ссылка добавлена в описание'})
            with patch('review_ui.nc.get_card',new=AsyncMock(return_value={'id':3,'title':'Тест','description':'Старое описание'})), \
                 patch('review_ui.nc.list_boards',new=AsyncMock(return_value=[{'id':1,'title':'Проект'}])), \
                 patch('review_ui.nc.list_stacks',new=AsyncMock(return_value=[{'id':2,'title':'В работе'}])), \
                 patch('review_ui.nc.list_board_users',new=AsyncMock(return_value=[
                     {'uid':'reviewer-a','displayname':'Анна'}, {'uid':'reviewer-b','displayname':'Пётр'}])), \
                 patch('review_ui.nc.update_card',new=AsyncMock()) as update:
                await click('tc:deck:1:2:3')
                await click(session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data)
                await click(session.calls[-1].reply_markup.inline_keyboard[1][0].callback_data)
                await click(session.calls[-1].reply_markup.inline_keyboard[-2][0].callback_data)
                confirm = session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data
                update.assert_not_awaited()
                await click(confirm)
                await click(confirm)
                update.assert_awaited_once()
                self.assertEqual(len(update.await_args.kwargs['task_metadata']['controllers']), 2)
            await send('/task Новое тестовое поручение')
            self.assertEqual(store.recent_materials(101)[0]['raw_text'],'Новое тестовое поручение')
            # The same dispatcher must route corrections to the owned meeting,
            # not to intake as a new task, and must never call GPT implicitly.
            import material_checks as checks
            from moderation import ModerationResult, render_processed_copy
            meeting = store.create_material(101, 'synthetic meeting', 'meeting')
            checked = render_processed_copy('Тестовая копия [СКРЫТО: Денежные суммы].',
                                             ModerationResult('review', (), 'old'), 'synthetic meeting')
            store.update_material(meeting, 101, status='review', raw_text='Synthetic original',
                                  checked_text=checked, policy_hash='old')
            await click(f'v:edit:{meeting}', user_id=202)
            self.assertEqual(session.calls[-1].text, 'Нет доступа.')
            await click(f'v:edit:{meeting}')
            await send('Полный исправленный текст встречи.')
            self.assertEqual(len(store.recent_materials(101)), 3)
            confirm = session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data
            with patch('bot.fetch_policy', new=AsyncMock(return_value='new')), \
                 patch('bot.moderate_transcript', new=AsyncMock(return_value=ModerationResult('passed', (), 'new', 1))), \
                 patch('bot.unload_moderator', new=AsyncMock()), \
                 patch('bot.upload_to_nextcloud', new=AsyncMock()) as upload, \
                 patch('bot.create_meeting_draft', new=AsyncMock()) as gpt:
                await click(confirm)
                await click(confirm)
                await app.resume_media_jobs(client)
                upload.assert_awaited_once()
                gpt.assert_not_awaited()
            revised = store.get_material(meeting, 101)
            self.assertEqual(revised['status'], 'passed')
            self.assertEqual(revised['raw_text'], 'Synthetic original')
            self.assertIn('Полный исправленный текст встречи.', revised['checked_text'])
            self.assertIsNone(checks.input_request(101))
            await client.session.close()


if __name__=='__main__':
    unittest.main()
