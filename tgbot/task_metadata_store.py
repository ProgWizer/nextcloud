"""Store Deck task metadata locally while leaving human-readable Markdown in Deck."""
import hashlib
import os

import task_schema as schema
import workflow_store as store


def initialize():
    with store._connect() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS deck_task_metadata (
            server TEXT NOT NULL, card_id INTEGER NOT NULL, description_hash TEXT NOT NULL,
            managed TEXT NOT NULL, PRIMARY KEY(server, card_id, description_hash)
        )''')


def _server():
    return (os.getenv('NEXTCLOUD_PUBLIC_URL') or os.getenv('NEXTCLOUD_BASE_URL') or '').rstrip('/')


def _hash(description):
    return hashlib.sha256(description.encode()).hexdigest()


def _table(managed):
    return managed[managed.index(' -->') + 4:-len(schema.END)]


def detach(description):
    prefix, suffix, meta = schema.parse(description)
    if meta is None:
        return description, None
    managed = description[description.index(schema.START):description.index(schema.END) + len(schema.END)]
    return prefix + _table(managed) + suffix, managed


def remember(card_id, plain, managed, *, expected=None):
    if managed is None:
        return
    key = (_server(), int(card_id), _hash(plain))
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT managed FROM deck_task_metadata WHERE server=? AND card_id=? AND description_hash=?', key).fetchone()
        if row and row['managed'] not in (managed, expected):
            raise schema.TaskFormatError('Поля карточки уже изменились. Откройте карточку заново.')
        db.execute('''INSERT INTO deck_task_metadata VALUES(?,?,?,?)
                      ON CONFLICT(server,card_id,description_hash) DO UPDATE SET managed=excluded.managed''', (*key, managed))


def hydrate(cards):
    """Restore metadata only for cards already read under current Deck permissions."""
    ids = {card['id'] for card in cards if type(card.get('id')) is int
           and 'meeting-bot:task' not in str(card.get('description') or '')}
    if not ids or not store.database_path().is_file():
        return cards
    versions = {}
    ids = list(ids)
    with store._connect() as db:
        for offset in range(0, len(ids), 200):
            batch = ids[offset:offset+200]
            rows = db.execute(f'''SELECT card_id,description_hash,managed FROM deck_task_metadata
                                  WHERE server=? AND card_id IN ({','.join('?' for _ in batch)})''', (_server(), *batch))
            for row in rows:
                versions.setdefault(row['card_id'], {})[row['description_hash']] = row['managed']
    return [_restore(card, versions.get(card.get('id'))) for card in cards]


def _restore(card, versions):
    description = str(card.get('description') or '')
    if not versions or 'meeting-bot:task' in description:
        return card
    exact = versions.get(_hash(description))
    candidates = {exact} if exact else {block for block in versions.values() if description.count(_table(block)) == 1}
    if len(candidates) == 1:
        managed = candidates.pop()
        if description.count(_table(managed)) == 1:
            return {**card, 'description': description.replace(_table(managed), managed, 1)}
    # An external edit inside the table must not silently discard managed roles.
    return {**card, 'description': description + '\n<!-- meeting-bot:task:unverified -->'}
