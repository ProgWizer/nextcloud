"""Conservative path checks for a future confirmed trash purge.
No network calls or deletions are performed by this module yet.
"""
import re
from pathlib import PurePosixPath

def dedicated_folder(folder,other_folders):
 if not isinstance(folder,str) or not folder or '\\' in folder or any(ord(c)<32 for c in folder):raise ValueError('Некорректный путь папки встречи.')
 parts=folder.split('/')
 if any(p in {'','.', '..'} for p in parts):raise ValueError('Некорректный путь папки встречи.')
 canonical=(len(parts)==5 and parts[0]=='Транскрибатор_тест' and parts[1] in {'Записи и встречи','Записи и расшифровки'} and bool(re.fullmatch(r'\d{2}-\d{2}-\d{4}',parts[3])))
 legacy=((len(parts)==4 and parts[:3]==['Встречи проектов','Входящие','Встречи']) or
         (len(parts)==5 and parts[:2]==['Встречи проектов','Проекты'] and parts[3]=='Встречи'))
 legacy=legacy and bool(re.fullmatch(r'\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2} — .+',parts[-1]))
 if not (canonical or legacy):
  raise ValueError('Не подтверждена отдельная папка встречи. Общие папки и настройки удалять нельзя.')
 for other in other_folders:
  if other and (other==folder or other.startswith(folder+'/') or folder.startswith(other.rstrip('/')+'/')):
   raise ValueError('Эта папка связана с другими встречами. Автоматическое удаление запрещено.')
 return str(PurePosixPath(folder))
