"""A faithful editable card from an explicit message, without external inference."""
import re
import os

from nextcloud_objects import parse_human_datetime
from spoken_time import CLOCK, HOUR, normalize_clock

FIELD_REVISION = 5
FIELDS = {
    'доска': 'board', 'проект': 'board', 'колонка': 'stack', 'исполнитель': 'assignee',
    'исполнитель задачи': 'assignee', 'исполнительница': 'assignee', 'исполнительница задачи': 'assignee',
    'ответственный': 'responsible', 'ответственная': 'responsible', 'ответственность': 'responsible',
    'срок': 'due_date', 'срок выполнения': 'due_date', 'срок исполнения': 'due_date', 'дедлайн': 'due_date',
    'теги': 'tags', 'контролирующий': 'controllers',
    'контролирующая': 'controllers', 'контролирующие': 'controllers', 'ожидаемый результат': 'task_result',
}
LABEL = re.compile(r'(?:^|[;\n]|[.!?]\s+|,\s+|\b(?=(?:исполнитель(?:ница)?|ответственн(?:ый|ая|ость)|срок|дедлайн|доска|колонка)\b))\s*('
                   + '|'.join(sorted(FIELDS, key=len, reverse=True))
                   + r')\b(?:\s*[:—–-]\s*|[ \t]+(?!за\b|по\b))', re.I)
ORDINALS = ('первого второго третьего четвертого пятого шестого седьмого восьмого девятого десятого '
            'одиннадцатого двенадцатого тринадцатого четырнадцатого пятнадцатого шестнадцатого '
            'семнадцатого восемнадцатого девятнадцатого двадцатого').split()
MONTH = r'(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)'
DAY = r'(?:\d{1,2}|(?:(?:двадцать|тридцать) )?(?:' + '|'.join(ORDINALS) + r')|тридцатого)'
WEEKDAY = r'(?:понедельник[уа]?|вторник[уа]?|сред[уыае]|четверг[уа]?|пятниц[уыае]|суббот[уыае]|воскресень[еяю])'
DATE_CORE = (r'(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}(?:\.\d{2,4})?|'
             + DAY + r'\s+' + MONTH + r'(?:\s+\d{4}(?:\s+(?:года?|г\.?(?!\w)))?)?|сегодня|завтрашнего\s+дня|'
             + r'завтра|послезавтра|' + WEEKDAY + r')')
TASK_CLOCK = rf'(?:{CLOCK}|{HOUR})'
DATE_FIRST = rf'{DATE_CORE}(?:(?:[Tt]|\s+(?:(?:в|к)\s+)?){TASK_CLOCK})?'
DATE = rf'(?:{TASK_CLOCK}\s+{DATE_CORE}|{DATE_FIRST})'
TIME_ONLY = rf'{TASK_CLOCK}(?=\s*(?:$|[,;.!?](?!\d)|\n|(?:исполнитель|ответственный|доска|колонка)\b))'
DEADLINE = re.compile(rf'(?<!не )\b(?:до|к|не позднее)\s+({DATE}|{TIME_ONLY})(?![\w:]|\.\d)', re.I)
SENTENCE = re.compile(r'[;\n]|(?<!\bг)[.!?]\s+', re.I)
BOARD_LOCATION = re.compile(r'\bна\s+доске\s+(?:[«"]([^»"\n]+)[»"]|([^\n,;.!?]+?)'
                            r'(?=\s+(?:нужно|надо|создай(?:те)?|добавь(?:те)?|сделай(?:те)?|поставь(?:те)?)\b|[,;.!?\n]|$))', re.I)
BACKLOG_LOCATION = re.compile(r'\b(?:будет\s+лежать|должн(?:а|о)\s+(?:лежать|быть)|'
                              r'положи(?:ть|те)?|добав(?:ить|ь|ьте)|созда(?:ть|й|йте)|задач[ау])\b'
                              r'[^\n;.!?]{0,100}?\bв\s+(?:б[эе]клог(?:е)?|backlog)\b', re.I)


def spoken_date(value):
    value = re.sub(r'^(?:до|к|не позднее)\s+', '', value.casefold().replace('ё', 'е'))
    timed = re.fullmatch(rf'(?P<date>{DATE_CORE})(?:[t]|\s+(?:(?:в|к)\s+)?)(?P<clock>{TASK_CLOCK})', value)
    timed = timed or re.fullmatch(rf'(?P<clock>{TASK_CLOCK})\s+(?P<date>{DATE_CORE})', value)
    clock = normalize_clock(timed['clock']) if timed else None
    if timed:
        value = timed['date']
    value = re.sub(r'^завтрашнего\s+дня\b', 'завтра', value)
    ordinal = re.match(r'(' + DAY + r')(?=\s+' + MONTH + r'\b)', value)
    if ordinal and not ordinal[1].isdigit():
        parts = ordinal[1].split()
        tens = {'двадцать': 20, 'тридцать': 30}.get(parts[0], 0)
        day = 30 if parts[-1] == 'тридцатого' else tens + ORDINALS.index(parts[-1]) + 1
        value = str(day) + value[ordinal.end():]
    value = re.sub(r'(?<=\d{4})\s+(?:года?|г\.?)(?!\w)', '', value)
    for expression, canonical in ((r'понедельник[уа]?', 'понедельник'), (r'вторник[уа]?', 'вторник'),
                                  (r'сред[уыае]', 'среда'), (r'четверг[уа]?', 'четверг'),
                                  (r'пятниц[уыае]', 'пятница'), (r'суббот[уыае]', 'суббота'),
                                  (r'воскресень[еяю]', 'воскресенье')):
        value = re.sub(r'^' + expression + r'\b', canonical, value)
    return value + ' ' + clock if clock else value


def draft_from_text(text: str, *, timecode: str = '', reference=None) -> dict:
    value = text.strip()
    if not value or len(value) > 12_000:
        raise ValueError('Поручение должно содержать от 1 до 12 000 символов.')
    fields = {}
    matches = list(LABEL.finditer(value))
    values = {}
    explicit_dates = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(value)
        field = FIELDS[match[1].casefold()]
        content = SENTENCE.split(value[match.end():end], maxsplit=1)[0].strip(' .;!?«»"')
        if field == 'due_date':
            explicit_dates.append((match.end(), end))
        if field in {'assignee', 'responsible'}:
            content = re.sub(r'^(?:(?:этой|данной)\s+задачи\s*[:—–-]?\s*|(?:будет|будут|назначен|назначена)\s+)+',
                             '', content, flags=re.I)
        if field in {'assignee', 'responsible', 'board', 'stack'}:
            content = DEADLINE.split(content, maxsplit=1)[0].strip(' ,')
        values.setdefault(field, []).append(content)
        fields.setdefault(field, content)
    deadlines = [match for match in DEADLINE.finditer(value)
                 if not any(start <= match.start() < end for start, end in explicit_dates)]
    if deadlines:
        values.setdefault('due_date', []).extend(match[1] for match in deadlines)
    due = next(iter(values.get('due_date', [])), None)
    due_error = None
    if due is not None:
        try:
            if not all(values['due_date']):
                raise ValueError('empty date')
            normalized = set()
            for candidate in values['due_date']:
                date = spoken_date(candidate)
                if re.fullmatch(TASK_CLOCK, date):
                    date = 'сегодня ' + normalize_clock(date)
                parsed = parse_human_datetime(date, timezone_name=os.getenv('MEETING_TIMEZONE', 'Europe/Moscow'),
                                             date_only_end=True, now=reference)
                normalized.add(parsed.isoformat(timespec='seconds') if ':' in date else parsed.date().isoformat())
            if len(normalized) != 1:
                raise ValueError('conflicting dates')
            fields['due_date'] = normalized.pop()
        except (ValueError, TypeError):
            fields['due_date'] = None
            due_error = ('Указаны разные сроки. Выберите нужную дату.' if len(set(values['due_date'])) > 1
                         else f'Срок «{due}» не распознан. Уточните дату: «Изменить поля карточки» → «Срок».')
    first_line = (value[:matches[0].start()].strip(' ;\n.,') if matches and matches[0].start() > 0
                  else re.split(r'[;\n]', value, maxsplit=1)[0].strip())
    action = DEADLINE.split(first_line, maxsplit=1)[0].strip(' ,.!?')
    title = (action if not matches or matches[0].start() > 0 else '')[:240] or 'Новое поручение'
    description = '' if value.rstrip(' .!?') == title else value
    if 'assignee' not in values and 'responsible' in values:
        values['assignee'] = values['responsible']
        fields['assignee'] = fields['responsible']
    if 'board' not in values:
        boards = {next(part for part in match.groups() if part).strip() for match in BOARD_LOCATION.finditer(value)}
        if len(boards) == 1:
            fields['board'] = boards.pop()
    if 'stack' not in values and BACKLOG_LOCATION.search(value):
        fields['stack'] = 'Бэклог'
    for field in ('assignee', 'board', 'stack'):
        if len({entry.casefold() for entry in values.get(field, [])}) > 1:
            fields.pop(field, None)
    task = {'title':title,'description':description,'board':fields.get('board'),'stack':fields.get('stack'),
            'assignee':fields.get('assignee'),'due_date':fields.get('due_date'),'task_result':fields.get('task_result'),
            'evidence_quote':first_line or value[:300], 'timecode':timecode,
            'clarification':'Проверьте текст и выберите доску и колонку.',
            'draft_origin':'local','due_date_input':due,'due_date_error':due_error,'card_field_revision':FIELD_REVISION}
    task['tags'] = list(dict.fromkeys(tag.strip().lstrip('#')[:40] for tag in fields.get('tags', '').split(',') if tag.strip().lstrip('#')))[:10]
    task['controller_names'] = list(dict.fromkeys(name.strip() for group in values.get('controllers', [])
                                                  for name in group.split(',') if name.strip()))
    if due_error:
        task['clarification'] += ' ' + due_error
    return {'tasks':[task],'wiki_draft':{},'calendar_events':[]}
