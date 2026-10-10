"""A faithful editable card from an explicit message, without external inference."""
import re
from datetime import date


def draft_from_text(text: str, *, timecode: str = '') -> dict:
    value = text.strip()
    if not value or len(value) > 12_000:
        raise ValueError('Поручение должно содержать от 1 до 12 000 символов.')
    fields = {}
    # Named fields are optional. Unlabelled people, dates and boards stay unknown.
    for label, field in [('доска','board'),('исполнитель','assignee'),('срок','due_date'),('теги','tags')]:
        match = re.search(r'(?:^|[;\n])\s*' + label + r'\s*:\s*([^;\n]+)', value, re.I)
        if match:
            fields[field] = match.group(1).strip()
    due = fields.get('due_date')
    if due:
        try:
            fields['due_date'] = date.fromisoformat(due).isoformat()
        except ValueError:
            fields['due_date'] = None
    first_line = re.split(r'[;\n]', value, maxsplit=1)[0].strip()
    title = first_line[:240] or 'Новое поручение'
    task = {'title':title,'description':value,'board':fields.get('board'),
            'assignee':fields.get('assignee'),'due_date':fields.get('due_date'),
            'evidence_quote':first_line or value[:300], 'timecode':timecode,
            'clarification':'Проверьте текст и выберите доску и колонку.'}
    task['tags'] = list(dict.fromkeys(tag.strip().lstrip('#')[:40] for tag in fields.get('tags', '').split(',') if tag.strip().lstrip('#')))[:10]
    if due and not fields.get('due_date'):
        task['clarification'] += ' Уточните дату через кнопку «Срок».'
    return {'tasks':[task],'wiki_draft':{},'calendar_events':[]}
