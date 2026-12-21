"""Non-secret effective settings. Read on use; immutable defaults are fallback."""
import copy,json,os,sqlite3
from pathlib import Path

DEFAULT_PATHS={'recordings':'Транскрибатор_тест/Записи и встречи','templates':'Транскрибатор_настройки/Шаблоны суммаризации'}
def defaults():
    return {'paths':dict(DEFAULT_PATHS),'recording':{'wait_for_people_seconds':300,'leave_empty_seconds':60,'max_seconds':14400},'processing':{'max_seconds':int(os.getenv('MAX_MEDIA_DURATION_SECONDS','14400'))},'recording_roots':[DEFAULT_PATHS['recordings']]}

def read():
    result=defaults()
    path=Path(os.environ.get('WEB_STATE_PATH','/web-state'))/'commands.sqlite3'
    if not path.is_file():return result
    try:
        with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=2) as db:
            row=db.execute('SELECT value FROM site_settings WHERE id=1').fetchone()
        if row:result.update(json.loads(row[0]))
    except sqlite3.OperationalError as error:
        if 'no such table' not in str(error):raise
    return result

def path(kind):return read()['paths'][kind]
def recording_roots():return list(dict.fromkeys([path('recordings'),*read().get('recording_roots',[]),DEFAULT_PATHS['recordings']]))
def root_for_folder(folder):
    return next((r for r in sorted(recording_roots(),key=len,reverse=True) if str(folder).startswith(r+'/')),None)


# Separate defaults preserve the digest of pre-existing Nextcloud documents.
PREFERENCES = {
    'speakers': {'automatic': True, 'suggestions': True, 'tenths': True},
    'interface': {'page_size': 10, 'first_tab': 'auto'},
}

def preference(section, key):
    default = PREFERENCES[section][key]
    try:
        return read().get(section, {}).get(key, default)
    except (sqlite3.Error, OSError, ValueError, AttributeError):
        return default
