"""Reproduce UX findings with synthetic data and mocked external boundaries.

Run from any directory with the isolated audit Python. No real bot token,
production database, Nextcloud writes, model inference or external API calls.
"""
import asyncio
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'gigaam-integration' / 'tgbot'
sys.path.insert(0, str(SOURCE))

import bot
import card_draft
import material_ui as ui
import nextcloud_objects as nc
import review_ui as review
import workflow_store as store
from moderation import ModerationResult

results = []


def check(ident, category, expected, actual, passed):
    results.append(dict(id=ident, category=category, expected=expected,
                        actual=actual, meets_expectation=bool(passed)))


def labels(item):
    return [button.text for row in ui.material_buttons(item).inline_keyboard for button in row]


def query(data):
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=101),
                           answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock(), edit_text=AsyncMock()))


def task(text):
    draft = store.save_draft(101, 'Поручение: ' + text[:60], text,
                             card_draft.draft_from_text(text), source_kind='text')
    return store.list_items(draft, 101)[0]


async def main():
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
        'REVIEW_DB_PATH': str(Path(directory) / 'audit.sqlite3'),
        'ALLOWED_TELEGRAM_USER_IDS': '101', 'NEXTCLOUD_PUBLIC_URL': 'http://nextcloud.example',
        'OPENAI_API_KEY': 'synthetic-only', 'MEETING_TIMEZONE': 'Europe/Moscow'
    }, clear=True):
        store.initialize()
        for ident, value, expectation, category in [
            ('date_iso', '2026-10-15', '2026-10-15', 'control'),
            ('date_iso_dot', '2026-10-15.', '2026-10-15', 'bug'),
            ('date_local', '15.10.2026', '2026-10-15', 'ux_gap'),
            ('date_russian', '15 октября 2026', '2026-10-15', 'ux_gap'),
            ('date_relative', 'завтра', 'recognized', 'ux_gap'),
            ('date_iso_time', '2026-10-15T18:00+03:00', 'recognized', 'ux_gap'),
        ]:
            parsed = card_draft.draft_from_text('Баннер; исполнитель: Анна; срок: ' + value)['tasks'][0]
            check(ident, category, expectation, parsed['due_date'],
                  bool(parsed['due_date']) if expectation == 'recognized' else parsed['due_date'] == expectation)

        helper_date = nc.normalise_due_date('15.10.2026')
        check('date_editor_supports_local', 'control', '2026-10-15T23:59:00+03:00', helper_date,
              helper_date == '2026-10-15T23:59:00+03:00')

        parsed = card_draft.draft_from_text('Баннер; исполнитель: Анна.')['tasks'][0]
        check('assignee_trailing_dot', 'bug', 'Анна', parsed['assignee'], parsed['assignee'] == 'Анна')
        parsed = card_draft.draft_from_text('Подготовить баннер. Исполнитель: Анна. Срок: 2026-10-15.')['tasks'][0]
        check('voice_style_fields', 'ux_gap', 'Recognize explicitly labelled assignee and deadline',
              dict(assignee=parsed['assignee'], due_date=parsed['due_date']),
              parsed['assignee'] == 'Анна' and parsed['due_date'] == '2026-10-15')
        parsed = card_draft.draft_from_text('Баннер; срок: 2026-10-15; срок: 2026-10-20')['tasks'][0]
        check('conflicting_deadlines', 'ux_gap', 'Ask which of two explicit dates is intended',
              dict(due_date=parsed['due_date'], clarification=parsed['clarification']),
              'дв' in parsed['clarification'].lower() or 'несколько' in parsed['clarification'].lower())

        bad = task('Маркетинг; исполнитель: Анна; срок: 2026-10-15.')
        store.change_payload(bad['id'], 101, {'board_id': 1, 'stack_id': 2, 'assignee_resolved': True,
                                            'assignee_uid': 'admin', 'assignee_name': 'admin'})
        bad = store.get_item(bad['id'], 101)
        with patch.object(nc, 'list_boards', new=AsyncMock(return_value=[{'id': 1, 'title': 'Эксперимент'}])), \
             patch.object(nc, 'list_stacks', new=AsyncMock(return_value=[{'id': 2, 'title': 'Новое'}])), \
             patch.object(nc, 'list_board_users', new=AsyncMock(return_value=[{'uid': 'admin', 'displayname': 'admin'}])):
            issue = await review._preflight(bad)
        check('invalid_explicit_deadline_can_publish', 'bug', 'Require resolving the explicitly supplied invalid date',
              issue, issue is not None)
        with patch.object(nc, '_json', new=AsyncMock(return_value={'id': 900})) as external:
            await nc.create_card(bad)
            posted_due = external.await_args_list[0].kwargs['json_data']['duedate']
        check('deadline_actually_omitted_from_deck_payload', 'bug', '2026-10-15T23:59:00+03:00',
              posted_due, posted_due == '2026-10-15T23:59:00+03:00')
        shown = review._item_text(bad)
        check('source_and_selected_assignee_conflict', 'ux_gap', 'Explain that source Anna was replaced by selected admin',
              shown, 'замен' in shown.lower() or 'отлич' in shown.lower())
        check('citation_checks_fields', 'ux_gap', 'Do not present citation validity as validation of all extracted fields',
              store.citation_valid(bad), not store.citation_valid(bad))

        user_item = task('Баннер; исполнитель: Анна')
        store.change_payload(user_item['id'], 101, {'board_id': 1, 'stack_id': 2})
        first_users = [{'uid': 'anna', 'displayname': 'Анна'}, {'uid': 'admin', 'displayname': 'admin'}]
        with patch.object(nc, 'list_board_users', new=AsyncMock(return_value=first_users)):
            pick = query(f'r:users:{user_item["id"]}')
            await review.users_callback(pick)
        first_button = pick.message.answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
        with patch.object(nc, 'list_board_users', new=AsyncMock(return_value=list(reversed(first_users)))):
            await review.user_callback(query(first_button.callback_data))
        assigned = store.get_item(user_item['id'], 101)['payload']['assignee_uid']
        check('reordered_users_wrong_assignment', 'bug', 'anna',
              dict(button=first_button.text, assigned=assigned), assigned == 'anna')

        calendars = [{'url_path': '/cal/a/', 'name': 'Календарь А'}, {'url_path': '/cal/b/', 'name': 'Календарь Б'}]
        event_draft = store.save_draft(101, 'test.md', '- **00:00:01** Встреча.', {
            'tasks': [], 'wiki_draft': {}, 'calendar_events': [{'title': 'Встреча', 'evidence_quote': 'Встреча.',
                                                             'timecode': '00:00:01'}]})
        event = store.list_items(event_draft, 101)[0]
        with patch.object(nc, 'list_calendars', new=AsyncMock(return_value=calendars)):
            pick = query(f'r:calendars:{event["id"]}')
            await review.calendars_callback(pick)
        first_button = pick.message.answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
        with patch.object(nc, 'list_calendars', new=AsyncMock(return_value=list(reversed(calendars)))):
            await review.calendar_callback(query(first_button.callback_data))
        selected = store.get_item(event['id'], 101)['payload']['calendar_url']
        check('reordered_calendars_wrong_destination', 'bug', '/cal/a/',
              dict(button=first_button.text, selected=selected), selected == '/cal/a/')

        store.change_payload(user_item['id'], 101, {'assignee_custom': 'Анна', 'assignee_resolved': True})
        with patch.object(nc, 'list_boards', new=AsyncMock(return_value=[{'id': 1, 'title': 'Маркетинг'}])), \
             patch.object(nc, 'list_stacks', new=AsyncMock(return_value=[{'id': 2, 'title': 'Новое'}])):
            await review.board_callback(query(f'r:board:{user_item["id"]}:1'))
        custom = store.get_item(user_item['id'], 101)['payload']['assignee_custom']
        check('same_board_discards_manual_assignee', 'bug', 'Анна', custom, custom == 'Анна')

        await review.date_callback(query(f'r:date:{bad["id"]}:2026-10-15'))
        after = store.get_item(bad['id'], 101)
        check('quick_date_leaves_stale_warning', 'bug', 'No reminder to clarify a date after it was saved',
              after['payload']['clarification'], 'Уточните дату' not in str(after['payload']['clarification']))
        store.change_payload(bad['id'], 101, {'board_id': 1, 'stack_id': 2})
        store.claim_publish(bad['id'], 101)
        store.complete_publish(bad['id'], 'http://nextcloud.example/card/900')
        done_text = review._item_text(store.get_item(bad['id'], 101))
        check('done_card_still_requests_clarification', 'bug', 'No obsolete field instructions on a created card',
              done_text, 'Уточните дату' not in done_text)

        material_id = store.create_material(101, 'synthetic-meeting.wav', 'meeting')
        store.update_material(material_id, 101, status='checking', raw_text='Синтетическая расшифровка', duration=145)
        material = store.get_material(material_id, 101)
        checking_text = ui.material_text(material)
        check('cloud_pending_shown_as_unconfirmed', 'bug', 'Saving has not started yet; no failure-like wording',
              checking_text, 'не подтверждено' not in checking_text)
        check('checking_explains_protocol_wait', 'ux_gap', 'Explicitly explain that protocol button appears after checking',
              checking_text, 'протокол' in checking_text.lower() and 'после' in checking_text.lower())
        check('checking_hides_protocol_action', 'control', 'No protocol generation while checking',
              labels(material), 'Подготовить протокол' not in labels(material))

        store.update_material(material_id, 101, status='passed', checked_text='Синтетическая проверенная копия', policy_hash='p1')
        material = store.get_material(material_id, 101)
        check('passed_offers_protocol', 'control', 'Protocol action after successful checking',
              labels(material), 'Подготовить протокол' in labels(material))
        check('passed_explains_next_step', 'ux_gap', 'Explain that task suggestions require preparing protocol',
              ui.material_text(material), 'протокол' in ui.material_text(material).lower())
        with patch.dict(os.environ, {'OPENAI_MAX_INPUT_CHARS': '5'}):
            check('overlimit_explains_missing_action', 'bug', 'Explain why protocol is unavailable for a long text',
                  dict(text=ui.material_text(material), buttons=labels(material)),
                  'слишком' in ui.material_text(material).lower() or 'лимит' in ui.material_text(material).lower())
        with patch.dict(os.environ, {'OPENAI_API_KEY': ''}):
            check('missing_generator_explained', 'control', 'Generator unavailability is explained',
                  ui.material_text(material), 'Протокол пока недоступен' in ui.material_text(material))
        store.update_material(material_id, 101, status='review')
        material = store.get_material(material_id, 101)
        check('review_blocks_generation', 'control', 'No protocol action in review status',
              labels(material), 'Подготовить протокол' not in labels(material))

        unsent_id = store.create_material(101, 'Поручение: Баннер', 'text_card')
        store.update_material(unsent_id, 101, status='draft', raw_text='Баннер')
        unmade = store.get_material(unsent_id, 101)
        check('history_can_resume_unconfirmed_text_card', 'bug', 'History offers Create draft for text with no draft_id',
              labels(unmade), any('черновик' in label.lower() or 'Создать' in label for label in labels(unmade)))

        navigation = query(f'm:files:{material_id}')
        store.update_material(material_id, 101, status='checking')
        await ui.navigation_callback(navigation)
        check('download_navigation_preserves_progress_message', 'bug', 'Download menu must not replace active progress',
              dict(edited=navigation.message.edit_text.await_count, sent=navigation.message.answer.await_count),
              navigation.message.edit_text.await_count == 0)

        # Final notification is an edit of the initial progress message, so the
        # isolated offline scenario can observe the actual transport behavior.
        original_tempdir = tempfile.TemporaryDirectory
        progress = SimpleNamespace(edit_text=AsyncMock())
        message = SimpleNamespace(from_user=SimpleNamespace(id=101), answer=AsyncMock(return_value=progress))
        telegram = SimpleNamespace(get_file=AsyncMock(return_value=SimpleNamespace(file_path='synthetic.wav')),
                                   download_file=AsyncMock())
        segment = SimpleNamespace(start=0.0, end=1.0, text='Синтетическая встреча.')
        bot.job_lock = asyncio.Lock()
        with patch.object(bot, 'is_allowed', return_value=True), \
             patch.object(bot, 'get_attachment', return_value=('synthetic', 'synthetic.wav', 10)), \
             patch.object(bot.tempfile, 'TemporaryDirectory', side_effect=lambda **kw: original_tempdir(prefix=kw['prefix'])), \
             patch.object(bot, 'get_model', new=AsyncMock(return_value=object())), \
             patch.object(bot, 'unload_model', new=AsyncMock()), \
             patch.object(bot, 'unload_moderator', new=AsyncMock()), \
             patch.object(bot, 'transcribe_file', return_value=([segment], SimpleNamespace(duration=30, language_probability=None))), \
             patch.object(bot, 'upload_to_nextcloud', new=AsyncMock()), \
             patch.object(bot, 'fetch_policy', new=AsyncMock(return_value='Синтетическая политика')), \
             patch.object(bot, 'moderate_transcript', new=AsyncMock(return_value=ModerationResult(status='passed', findings=(), policy_hash='p1'))):
            await bot.media_handler(message, telegram, selected_mode='meeting')
        check('completion_sends_visible_notification', 'ux_gap', 'Send a new completion message with the next action',
              dict(new_messages=message.answer.await_count, edits=progress.edit_text.await_count),
              message.answer.await_count > 1)

    source_hashes = {name: hashlib.sha256((SOURCE / name).read_bytes()).hexdigest()
                     for name in ['card_draft.py', 'intake.py', 'material_ui.py', 'review_ui.py', 'workflow_store.py']}
    report = dict(source=str(SOURCE), source_hashes=source_hashes,
                  total=len(results), meets_expectation=sum(row['meets_expectation'] for row in results),
                  findings=sum(not row['meets_expectation'] for row in results), results=results)
    (Path(__file__).parent / 'probe-results.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({key: report[key] for key in ['total', 'meets_expectation', 'findings']}))
    for row in results:
        print(('OK' if row['meets_expectation'] else 'FINDING') + ': ' + row['id'])


if __name__ == '__main__':
    asyncio.run(main())
