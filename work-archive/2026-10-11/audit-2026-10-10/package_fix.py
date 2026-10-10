import hashlib
import json
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'gigaam-integration'
NAMES = ['tgbot/card_draft.py', 'tgbot/intake.py', 'tgbot/material_ui.py', 'tgbot/review_ui.py',
         'tgbot/workflow_store.py', 'tgbot/nextcloud_objects.py', 'tgbot/test_logic_ux.py',
         'tgbot/object_actions.py', 'tgbot/test_navigation_actions.py',
         'tgbot/test_phone_flow.py', 'tgbot/test_media_pipeline.py', 'tgbot/test_workflow.py']
BASELINE = json.loads((SOURCE / 'source-manifest.json').read_text(encoding='utf-8'))
previous = Path(__file__).parent / 'deployed-state.json'
if previous.exists():
    deployed = json.loads(previous.read_text(encoding='utf-8'))
    assert deployed['state'] == 'deployed'
    BASELINE.update({name: record['after'] for name, record in deployed['manifest'].items()})
NOTE = '''\n\n## Исправления логики и удобства — 2026-10-10\n\nЯвно названные сроки используют общий русский разбор дат; точка в конце не теряет дату. Пустой, невозможный или противоречивый срок требует исправления либо явного выбора «Без срока». Поля после точки и запятой распознаются, имена без метки не угадываются. Подсказки пересчитываются по текущим полям и не остаются после создания.\n\nВыбор конкретного исполнителя и календаря хранится в SQLite через владельческий одноразовый object_choices, срок жизни один час. Старые кнопки с номером позиции требуют открыть список заново. Повторный выбор той же доски сохраняет исполнителя и колонку. Отличие выбранного аккаунта от имени в тексте показывается явно.\n\nПроверка объясняет ожидание протокола; статус saving блокирует внешний этап до завершения сохранения. Длительность записи подписана отдельно, о завершении приходит новое сообщение. Просмотр и скачивание сохраняют экран прогресса. Имена скачиваемых файлов читаемые. История позволяет продолжить текст без черновика.\n\nWiki имеет кнопку «Изменить заголовок или текст», полный просмотр статьи по страницам и «Создать раздел Wiki». Создание раздела: название → предпросмотр → отдельное одноразовое подтверждение; публикация статьи остаётся отдельным действием. Используются Collectives OCS API и Circles API для доступа настроенного NEXTCLOUD_OWNER_USER. При неподтверждённом доступе сообщать пользователю; неопределённый результат автоматически не повторять. Новых переменных и секретов не требуется.\n\nСинтетические регрессии: tgbot/test_logic_ux.py вместе с python -m unittest discover -p 'test_*.py' -v. Обновлять только bot stack, сохранять volumes, модели и текущую конфигурацию модератора. Подробности запуска и обслуживания остаются в tgbot/README.md.\n'''

NOTE += '''\n## Полный проход Telegram интерфейса — 2026-10-10\n\nПо дополнительным скриншотам владелец разрешил удаление объектов; это заменяет прежнее ограничение /tasks без удаления. object_actions.py добавляет предпросмотр правки Deck и подтверждённое удаление карточок, собственных статей и событий. object_actions в SQLite хранит владельца, конкретный объект, версию, одноразовый токен на 10 минут и результат. Неопределённые операции не повторяются, перезапуск переводит их в attention. Исходники и история не удаляются. Корневые Wiki и страницы с дочерними страницами не удалять через бот.\n\nВсе дополнительные команды доступны кнопками помощи. Списки назначения листаются по 25 объектов; пустая доска позволяет создать колонку. Создание доски и колонки тоже требует предпросмотра и подтверждения. Новая доска приватно предоставляется NEXTCLOUD_OWNER_USER для редактирования без управления/расшаривания.\n\nЭкран «Файлы и ссылки Nextcloud» показывает фактические папки и состояние каждого источника. Проверка ссылок включает приватный доступ NEXTCLOUD_OWNER_USER. ensure_source_access предоставляет только этому настроенному владельцу чтение настроенных исходных папок, без публичной ссылки. cloud_saved и cloud_access различают сохранение и доступ, checked_name сохраняет точное имя проверенной копии. Не переносить пользовательские файлы.\n\nПри выкладке проверить частные shares трёх исходных папок и исправить отсутствующие доступы владельца; существующие shares не изменять. Затем проверить синтетические источники, реальную версию кода, polling, Nextcloud status и сохранность модератора. Новых переменных окружения нет. Дополнительные регрессии находятся в test_navigation_actions.py; весь набор запускать в образе сервера. ТЗ и пользовательская инструкция остаются локально, не публиковать отчёты на GitHub.\n'''
FEEDBACK_MARKER = '## Уточнения интерфейса по приёмке — 2026-10-11'
FEEDBACK_NOTE = '\n\n' + FEEDBACK_MARKER + '''

На экране карточки нет отдельных кнопок срока и создания колонки. Срок со всеми быстрыми вариантами находится в редакторе; создание колонки — в выборе доски и колонки. Таймкод исключён из редактируемых полей задач и событий; старые кнопки, ввод и сохранение этого поля блокируются. Привязка основания к исходной записи сохраняется.

Срок с временем показывается по Москве без числового смещения; ISO хранится с часовым поясом для правильной записи в Nextcloud. Явный исполнитель сопоставляется с участниками выбранной доски по логину, затем по уникальному имени. Нулевое или неоднозначное совпадение требует выбора; ручной выбор и правки во время запроса не перезаписываются. Перед публикацией членство аккаунта проверяется повторно. Регрессии находятся в test_logic_ux.py. Новых переменных и изменений моделей нет.
'''
NOTE += FEEDBACK_NOTE
manifest = {name: {'before': BASELINE.get(name), 'after': hashlib.sha256((SOURCE / name).read_bytes()).hexdigest()}
            for name in NAMES}
for name in ['AGENTS.md', 'README.md', 'tgbot/AGENTS.md', 'tgbot/README.md']:
    path = SOURCE / name
    content = path.read_text(encoding='utf-8')
    if '## Исправления логики и удобства — 2026-10-10' not in content:
        path.write_text(content + NOTE, encoding='utf-8')
    elif '## Полный проход Telegram интерфейса — 2026-10-10' not in content:
        path.write_text(content + '\n\n## Полный проход Telegram интерфейса — 2026-10-10' + NOTE.split('## Полный проход Telegram интерфейса — 2026-10-10',1)[1], encoding='utf-8')
    if FEEDBACK_MARKER not in path.read_text(encoding='utf-8'):
        path.write_text(path.read_text(encoding='utf-8') + FEEDBACK_NOTE, encoding='utf-8')

destination = Path(__file__).parent / 'logic-fix.zip'
with zipfile.ZipFile(destination, 'w', zipfile.ZIP_DEFLATED) as archive:
    for name in NAMES:
        archive.write(SOURCE / name, name)
    archive.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))
    archive.writestr('note.txt', NOTE)
print(json.dumps({'files': len(NAMES), 'bytes': destination.stat().st_size}))
