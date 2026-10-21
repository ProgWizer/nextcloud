"""A faithful editable card from an explicit message, without external inference."""
import re
import os

from nextcloud_objects import normalise_due_date


def draft_from_text(text: str, *, timecode: str = '') -> dict:
    value = text.strip()
    if not value or len(value) > 12_000:
        raise ValueError('Поручение должно содержать от 1 до 12 000 символов.')
    fields = {}
    # Only explicitly labelled fields are extracted, including spoken sentences.
    names = {'доска': 'board', 'исполнитель': 'assignee', 'срок': 'due_date', 'теги': 'tags',
             'контролирующий': 'controllers', 'контролирующие': 'controllers'}
    matches = list(re.finditer(r'(?:^|[;\n]|\.\s+|,\s+)\s*(доска|исполнитель|срок|теги|контролирующий|контролирующие)\s*:\s*', value, re.I))
    values = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(value)
        field = names[match.group(1).casefold()]
        content = re.split(r'[;\n]', value[match.end():end], maxsplit=1)[0].strip().rstrip(' .;!?').strip()
        values.setdefault(field, []).append(content)
        fields.setdefault(field, content)
    due = fields.get('due_date')
    due_error = None
    if 'due_date' in fields:
        try:
            if not all(values['due_date']):
                raise ValueError('empty date')
            normalized = {normalise_due_date(candidate, timezone_name=os.getenv('MEETING_TIMEZONE', 'Europe/Moscow'))
                          for candidate in values['due_date']}
            if len(normalized) != 1:
                raise ValueError('conflicting dates')
            normalized_due = normalized.pop()
            has_time = bool(re.search(r'(?:[Tt]|\s)\d{1,2}:\d{2}', due))
            fields['due_date'] = normalized_due if has_time else normalized_due[:10]
        except (ValueError, TypeError):
            fields['due_date'] = None
            due_error = ('Указаны разные сроки. Выберите нужную дату.' if len(set(values['due_date'])) > 1
                         else f'Срок «{due}» не распознан. Уточните дату: «Изменить поля карточки» → «Срок».')
    first_line = (value[:matches[0].start()].strip(' ;\n.,') if matches and matches[0].start() > 0
                  else re.split(r'[;\n]', value, maxsplit=1)[0].strip())
    title = first_line[:240] or 'Новое поручение'
    task = {'title':title,'description':value,'board':fields.get('board'),
            'assignee':fields.get('assignee'),'due_date':fields.get('due_date'),
            'evidence_quote':first_line or value[:300], 'timecode':timecode,
            'clarification':'Проверьте текст и выберите доску и колонку.',
            'draft_origin':'local','due_date_input':due,'due_date_error':due_error}
    task['tags'] = list(dict.fromkeys(tag.strip().lstrip('#')[:40] for tag in fields.get('tags', '').split(',') if tag.strip().lstrip('#')))[:10]
    task['controller_names'] = list(dict.fromkeys(name.strip() for group in values.get('controllers', [])
                                                  for name in group.split(',') if name.strip()))
    if due_error:
        task['clarification'] += ' ' + due_error
    return {'tasks':[task],'wiki_draft':{},'calendar_events':[]}
