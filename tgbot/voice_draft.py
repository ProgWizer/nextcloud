"""Split clearly dictated actions and retain the exact source quote for each."""
import re

import card_draft as card
import event_draft as event
from spoken_time import CLOCK

LEADING = r'(?:(?i:также|еще|ещё|а\s+также)\s+)?'
NAME = r'[А-ЯЁ][а-яё]+(?:-[А-ЯЁа-яё]+)?'
ASSIGNED = re.compile(rf'^{LEADING}(?P<name>{NAME}(?:\s+{NAME}){{0,2}})\s+(?i:должен|должна)\s+(?P<action>.+)$')
RESPONSIBLE = re.compile(rf'^{LEADING}(?i:ответственность|ответственн(?:ый|ая))\s*[:—-]?\s+(?P<name>{NAME}(?:\s+{NAME}){{0,2}})\s+(?P<action>.+)$')
ACTION = re.compile(r'\b(?:сдать|сделать|подготовить|проверить|закрыть|запустить|согласовать|создать|обновить|отправить)\b', re.I)
REVIEWER = re.compile(rf'^(?:(?i:вот\s+и|и)\s+)?(?i:отдать|передать|отправить)\s+(?P<name>{NAME}(?:\s+{NAME}){{0,2}})\s+(?i:на\s+проверку)\b')
MEETING = re.compile(rf'^{LEADING}(?:на\s+(?P<date>{card.DATE_CORE})\s+)?'
                     r'(?:поставь(?:те)?|запланируй(?:те)?|назначь(?:те)?|организуй(?:те)?)\s+'
                     r'(?:встречу|созвон|звонок)\b', re.I)
DATE_AT = re.compile(rf'(?<!\w)(?:на|в)\s+({card.DATE})(?![\w:]|\.\d)', re.I)
DURATION = re.compile(r'\bна\s+(\d+\s*(?:минут(?:у|ы)?|час(?:а|ов)?)(?:\s+\d+\s*минут(?:у|ы)?)?)\b', re.I)
TRANSCRIPT_SEGMENT = re.compile(r'^- \*\*(\d{2,}:\d{2}:\d{2}(?:\.\d{3})?)[–-]\d{2,}:\d{2}:\d{2}(?:\.\d{3})?\*\* (.+)$', re.M)


def transcript_segments(text):
    return [(match[2], match[1]) for match in TRANSCRIPT_SEGMENT.finditer(text)]


def _sentences(segments):
    for text, timecode in segments:
        start = 0
        for boundary in card.SENTENCE.finditer(text):
            end = boundary.start() + (1 if boundary[0][0] in '.!?' else 0)
            if part := text[start:end].strip():
                yield part, timecode
            start = boundary.end()
        if part := text[start:].strip():
            yield part, timecode


def _meeting(text, timecode, cue, reference):
    tail = text[cue.end():].rstrip('.!?')
    date = DATE_AT.search(tail)
    start = date[1] if date else ''
    if cue['date']:
        clock = re.search(rf'\b(?:на|в)\s+({CLOCK})(?![\w:])', tail, re.I)
        start = cue['date'] + (' в ' + clock[1] if clock else '')
    try:
        start = card.spoken_date(start) if start else ''
    except ValueError:
        start = ''
    fields = ['Встреча']
    if start:
        fields.append('начало: ' + start)
    if duration := DURATION.search(tail):
        fields.append('длительность: ' + duration[1])
    result = event.draft_from_text('; '.join(fields), reference=reference)['calendar_events'][0]
    return {**result, 'details': text, 'evidence_quote': text, 'timecode': timecode}


def draft_from_voice(segments, *, reference):
    """Keep uncertain fragments with their context instead of inventing objects."""
    groups, events = [], []
    current = None
    for sentence, timecode in _sentences(segments):
        if sentence.casefold().strip(' .!?') in {'вот', 'все', 'всё', 'спасибо', 'ну вот'}:
            continue
        if meeting := MEETING.match(sentence):
            events.append(_meeting(sentence, timecode, meeting, reference))
            current = None
            continue
        person = ASSIGNED.match(sentence)
        if not person and (responsible := RESPONSIBLE.match(sentence)) and ACTION.search(responsible['action']):
            person = responsible
        if not current or person:
            current = {'sentences': [], 'quote': sentence, 'timecode': timecode,
                       'person': person['name'] if person else None,
                       'action': person['action'] if person else None, 'controllers': []}
            groups.append(current)
        current['sentences'].append(sentence)
        if reviewer := REVIEWER.match(sentence):
            name = reviewer['name']
            current['controllers'].append({'саше': 'Саша', 'диме': 'Дима'}.get(name.casefold(), name))
    if len(groups) + len(events) > 50:
        raise ValueError('В записи больше 50 отдельных предложений.')
    if len(groups) == 1 and not events and not groups[0]['person'] and not groups[0]['controllers']:
        text, timecode = segments[0]
        result = card.draft_from_text('\n'.join(part for part, _ in segments), reference=reference, timecode=timecode)
        result['tasks'][0]['evidence_quote'] = text
        return result
    tasks = []
    for group in groups:
        description = '\n'.join(group['sentences'])
        first = group['action'] or group['sentences'][0]
        first = re.sub(r'^актуальная задача на сегодня\s*[—–-]\s*это\s+', '', first, flags=re.I)
        extraction = '\n'.join([first, *group['sentences'][1:]])
        task = card.draft_from_text(extraction, reference=reference)['tasks'][0]
        task.update(description=description, evidence_quote=group['quote'], timecode=group['timecode'])
        if group['person'] and not task.get('assignee'):
            task['assignee'] = group['person']
        task['controller_names'] = list(dict.fromkeys(task['controller_names'] + group['controllers']))
        tasks.append(task)
    return {'tasks': tasks, 'calendar_events': events, 'wiki_draft': {}}
