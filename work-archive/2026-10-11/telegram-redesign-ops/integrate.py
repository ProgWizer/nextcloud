from pathlib import Path
import re
import subprocess
import shutil

root = Path(r'C:\Users\ACER\Documents\ChatGPT\Транскрибатор\nextcloud-server-46\telegram-release')
ui_root = root.parent / 'bot-redesign'
pattern = re.compile(r'^<<<<<<< ours\n(.*?)^=======\n(.*?)^>>>>>>> theirs\n', re.M | re.S)

def read(name): return (root/name).read_text(encoding='utf-8')
def write(name, value): (root/name).write_text(value, encoding='utf-8')
def resolve(name, fn):
    index = 0
    def sub(m):
        nonlocal index
        value = fn(index, m[1], m[2]); index += 1
        return value
    value = pattern.sub(sub, read(name))
    assert '<<<<<<<' not in value, name
    write(name, value)

for name in ['AGENTS.md','README.md','tgbot/README.md','tgbot/openai_pipeline.py']:
    resolve(name, lambda i,a,b:a)
resolve('tgbot/Dockerfile',lambda i,a,b:b)
resolve('tgbot/compose.yml',lambda i,a,b: b if i == 0 else b + '      NEXTCLOUD_OWNER_USER: ${NEXTCLOUD_OWNER_USER:-admin}\n' + a[a.index('    healthcheck:'):])

def workflow(i,a,b):
    if i == 0:
        tables = a[:a.index('        """)')]
        migrations = a[a.index('        for table'):]
        return tables + b + migrations
    if i == 1:
        return a.replace('source_recording_name: str | None = None) -> str:\n', "source_recording_name: str | None = None, *, source_kind: str = 'meeting') -> str:\n")
    if i == 2:
        return '            "INSERT INTO drafts(id,user_id,source_name,source_recording_name,approved_text,created_at,source_kind) VALUES(?,?,?,?,?,?,?)",\n            (draft_id,user_id,source_name[:255],(source_recording_name or "")[:255],approved_text,now,source_kind),\n'
    if i in {3,4}:
        return a.replace('d.approved_text','d.approved_text, d.source_kind')
    if i == 5: return a+'\n\n'+b
    raise ValueError(i)
resolve('tgbot/workflow_store.py',workflow)
value = read('tgbot/workflow_store.py').replace("for name in ('value_json', 'confirmation_token'):", "for name in ('value_json', 'confirmation_token'):")
value = value.replace("        material_columns =", "        material_columns =",1)
value = value.replace("            connection.execute('ALTER TABLE materials ADD COLUMN failure_stage TEXT')", "            connection.execute('ALTER TABLE materials ADD COLUMN failure_stage TEXT')\n        for name in ('recording_name','transcript_name'):\n            if name not in material_columns:\n                connection.execute(f\"ALTER TABLE materials ADD COLUMN {name} TEXT NOT NULL DEFAULT ''\")")
value = value.replace("'protocol_text','failure_stage'}", "'protocol_text','failure_stage','recording_name','transcript_name'}")
write('tgbot/workflow_store.py',value)

def review(i,a,b):
    if i == 0: return b + '        "keywords": "Ключевые слова",\n'
    if i == 1: return a
    if i == 2:
        return b.replace("payload.get('board_title') or", "payload.get('board_name') or payload.get('board_title') or").replace("payload.get('stack_title') or", "payload.get('stack_name') or payload.get('stack_title') or").replace("payload.get('assignee_name') or", "payload.get('assignee_custom') or payload.get('assignee_name') or") + '            f"Ключевые слова: {\', \'.join(payload.get(\'keywords\') or []) or \'нет\'}",\n'
    if i == 3: return a+b
    if i == 4: return b
    if i == 5: return a+'        "tags": "Теги через запятую; \'-\' очищает список.",\n'
    if i == 6: return b
    if i == 7: return a
    if i == 8: return b
    if i == 9: return a + '            "board_title": selected_board["title"], "stack_title": None, "assignee_name": None,\n'
    if i == 10: return b
    if i == 11: return b.replace('"assignee_uid": uid,', '"assignee_uid": uid, "assignee_custom": None,')
    raise ValueError(i)
resolve('tgbot/review_ui.py',review)
value = read('tgbot/review_ui.py')
value = value.replace('    if not store.commit_edit(query.from_user.id, parts[2], parts[3]):', '    request = store.get_edit_request(query.from_user.id)\n    if not store.commit_edit(query.from_user.id, parts[2], parts[3]):')
value = value.replace("    await query.answer('Изменение сохранено.')", "    if request and request['field'] == 'due_date':\n        item = store.get_item(parts[2],query.from_user.id)\n        store.change_payload(parts[2],query.from_user.id,{'clarification':_updated_clarification(item['payload'],'due_date')})\n    await query.answer('Изменение сохранено.')")
write('tgbot/review_ui.py',value)

resolve('tgbot/nextcloud_objects.py',lambda i,a,b: a.replace('        f"Основание:', '        \'Теги: \' + \', \'.join(payload[\'tags\']) if payload.get(\'tags\') else \'\',\n        f"Основание:').replace('f"Основание: «{payload.get(\'evidence_quote\', \'\')}» ({payload.get(\'timecode\', \'\')})",', 'f"Основание: «{payload.get(\'evidence_quote\', \'\')}»" + (f" ({payload[\'timecode\']})" if payload.get(\'timecode\') else \'\'),'))
value = read('tgbot/nextcloud_objects.py').replace('if source_name.startswith("Текстовая задача ")', 'if item.get("source_kind") == "text" or source_name.startswith("Текстовая задача ")')
value = value.replace('    links: list[str] = []\n    source_recording_name', '    links: list[str] = []\n    if item.get("source_kind") == "text":\n        return links\n    source_recording_name')
write('tgbot/nextcloud_objects.py',value)

server = subprocess.check_output(['git','show',':2:tgbot/bot.py'],cwd=root).decode('utf-8')
new = (ui_root/'tgbot/bot.py').read_text(encoding='utf-8')
# Keep deployed transport helpers, replace the obsolete intake handlers.
helpers = server[server.index('def safe_filename'):server.index('@router.message(CommandStart())')]
new = new[:new.index('def write_transcript')] + helpers + new[new.index('register(router'):]
new = new.replace('import logging\n','import logging\nimport mimetypes\nimport secrets\nimport re\n')
new = new.replace('from aiogram import Bot, Dispatcher, Router','from aiogram import Bot, Dispatcher, Router, F\nfrom aiogram.filters import Command')
new = new.replace('from aiogram.types import BotCommand, Message','from aiogram.types import BotCommand, Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup')
new = new.replace('from moderation import fetch_policy,', 'import nextcloud_objects as nc\nfrom moderation import mask_obvious_secrets, fetch_policy,')
reprocess = server[server.index('@router.message(Command("reprocess"))'):server.index('async def main()')]
reprocess = reprocess[:reprocess.index('    shown_filename = display_filename(remote_name)',reprocess.index('async def reprocess_callback'))] + '''    await media_handler(query.message,bot,owner_id=query.from_user.id,
        attachment_override=('nextcloud',safe_filename(remote_name),None),selected_mode='meeting',
        source_recording_name=remote_name)


'''
new = new.replace('register(router, sys.modules[__name__])','reprocess_choices: dict[int, dict[str,str]] = {}\n\n'+reprocess+'register(router, sys.modules[__name__])')
new = new.replace('BotCommand(command="drafts",', 'BotCommand(command="task", description="Создать черновик из текста"),\n                BotCommand(command="tasks", description="Просмотр и правка задач Deck"),\n                BotCommand(command="reprocess", description="Записи Nextcloud без расшифровки"),\n                BotCommand(command="drafts",')
write('tgbot/bot.py',new)

moderation = (ui_root/'tgbot/moderation.py').read_text(encoding='utf-8')
unload = moderation[moderation.index('async def unload_moderator'):moderation.index('def mask_transcript')]
write('tgbot/moderation.py',read('tgbot/moderation.py')+'\n\n'+unload)
for name in ['transcription.py','test_transcription.py','compose.fast.yml']:
    shutil.copyfile(ui_root/'tgbot'/name,root/'tgbot'/name)
value = read('tgbot/test_materials.py').replace("INSERT INTO drafts VALUES(?,?,?,?,?)", "INSERT INTO drafts(id,user_id,source_name,approved_text,created_at) VALUES(?,?,?,?,?)")
write('tgbot/test_materials.py',value)
print('Resolved deployed source + Telegram UI integration')
