"""Readable Nextcloud routing settings; SQLite is a local cache and migration source."""
import hashlib,json,re
import identity,nextcloud_objects as nc,project_folders as folders

FILE='Транскрибатор_настройки/BookStack/Куда сохранять протоколы.md'
HEADER='# Куда сохранять протоколы'
FIELDS={'Название':'name','Включено':'enabled','Совпадение':'match_mode','Полка':'shelf_id','Книга':'book_id','Глава':'chapter_id','Размещение':'mode','Название страницы':'title_template','Название книги':'book_name','Название главы':'chapter_name'}
def escape(value):return str(value).replace('\\','\\\\').replace('\r','\\r').replace('\n','\\n')
def unescape(value):return re.sub(r'\\([\\nr])',lambda m:{'\\':'\\','n':'\n','r':'\r'}[m[1]],value)
def encode(data):
 lines=[HEADER,'','Настройки можно изменять на сайте или в этом файле. Сохранение не публикует протоколы.','Поля «Книга» и «Глава» содержат числовые идентификаторы BookStack; 0 у главы означает размещение без главы.','Для совпадения по словам укажите обязательные фразы отдельными строками с дефисом.','']
 for r in data['rules']:
  lines+=['## Настройка: '+r['id']]
  values={**r,'enabled':'да' if r['enabled'] else 'нет','match_mode':'полностью' if r.get('match_mode')=='exact' else 'содержит','mode':'полный протокол' if r['mode']=='full' else 'ссылка','shelf_id':r.get('shelf_id',0),'title_template':r.get('title_template','{date} — {team}'),'book_name':r.get('book_name',''),'chapter_name':r.get('chapter_name','')}
  for label,key in FIELDS.items():lines.append(label+': '+escape(values[key]))
  lines+=['Фразы:']+['- '+escape(p) for p in r['title_contains']]+['']
 return ('\n'.join(lines)+'\n').encode('utf-8')
def decode(raw):
 import bookstack_rules as rules
 if len(raw)>100000:raise ValueError('Файл назначений слишком большой.')
 text=raw.decode('utf-8-sig')
 if not text.startswith(HEADER+'\n') and text.rstrip()!=HEADER:raise ValueError('Проверьте заголовок файла «Куда сохранять протоколы.md».')
 rows=[];row=None;fields=set();phrases=False
 for number,line in enumerate(text.splitlines(),1):
  if line.startswith('## Настройка: '):
   if row is not None and fields!=set(FIELDS):raise ValueError('В настройке отсутствуют обязательные поля.')
   row={'id':line.partition(': ')[2].strip(),'title_contains':[]};rows.append(row);fields=set();phrases=False;continue
  if row is None or not line.strip():continue
  if line=='Фразы:':phrases=True;continue
  if phrases and line.startswith('- '):row['title_contains'].append(unescape(line[2:]));continue
  label,sep,value=line.partition(': ')
  if not sep and line.endswith(':'):label=line[:-1];value='';sep=':'
  if not sep or label not in FIELDS or label in fields:raise ValueError('Строка '+str(number)+': неизвестное или повторное поле назначения.')
  fields.add(label);key=FIELDS[label];value=unescape(value)
  if key in {'shelf_id','book_id','chapter_id'}:
   if not re.fullmatch('[0-9]+',value):raise ValueError('Укажите числовые идентификаторы книги и главы.')
   value=int(value)
  if key=='enabled':
   if value not in {'да','нет'}:raise ValueError('Включено: да или нет.')
   value=value=='да'
  if key=='match_mode':
   if value not in {'полностью','содержит'}:raise ValueError('Совпадение: полностью или содержит.')
   value='exact' if value=='полностью' else 'contains'
  if key=='mode':
   if value not in {'полный протокол','ссылка'}:raise ValueError('Размещение: полный протокол или ссылка.')
   value='full' if value=='полный протокол' else 'link'
  row[key]=value;phrases=False
 if row is not None and fields!=set(FIELDS):raise ValueError('В настройке отсутствуют обязательные поля.')
 return rules.parse(json.dumps({'version':1,'rules':rows},ensure_ascii=False))
def initialize():
 import bookstack_rules as rules,web_commands as commands
 rules.initialize()
 with commands.connect() as db:db.execute('CREATE TABLE IF NOT EXISTS book_routing_cloud(id INTEGER PRIMARY KEY CHECK(id=1),digest TEXT NOT NULL)')
def cache(data,raw):
 import bookstack_rules as rules,web_commands as commands
 initialize();digest=hashlib.sha256(raw).hexdigest()
 with commands.connect() as db:
  db.execute('BEGIN IMMEDIATE');old=db.execute('SELECT digest FROM book_routing_cloud WHERE id=1').fetchone()
  if not old or old[0]!=digest:
   rules.store_rows(db,data)
   db.execute('INSERT INTO book_routing_meta VALUES(1,1,?) ON CONFLICT(id) DO UPDATE SET revision=revision+1',(FILE,))
   db.execute('INSERT OR REPLACE INTO book_routing_cloud VALUES(1,?)',(digest,))
 return digest
async def read():
 import bookstack_rules as rules,web_commands as commands
 initialize()
 with identity.service_scope():status,raw,headers=await nc._request('GET',folders.path(FILE),expected=(200,404),extra_headers={'Accept-Encoding':'identity'},include_headers=True,response_limit=100000)
 if status==404:
  with commands.connect() as db:known=db.execute('SELECT 1 FROM book_routing_cloud WHERE id=1').fetchone()
  if known:raise ValueError('Файл «Куда сохранять протоколы.md» удалён. Восстановите его в Nextcloud; прежняя копия не перезаписывает настройки автоматически.')
  snapshot=await rules._database_read();payload=encode(snapshot['data']);decode(payload)
  with identity.service_scope():await nc._request('PUT',folders.path(FILE),data=payload,extra_headers={'If-None-Match':'*','Content-Type':'text/markdown; charset=utf-8'},expected=(201,204,412))
  with identity.service_scope():_,raw,headers=await nc._request('GET',folders.path(FILE),extra_headers={'Accept-Encoding':'identity'},include_headers=True,response_limit=100000)
 data=decode(raw);etag=next((v for k,v in headers.items() if k.lower()=='etag'),None)
 if not etag:raise ValueError('Nextcloud не подтвердил версию файла назначений.')
 digest=cache(data,raw)
 return {'data':data,'version':digest,'etag':etag,'storage':'nextcloud','file':FILE}
async def write(data,current):
 raw=encode(data);decode(raw)
 with identity.service_scope():status,_=await nc._request('PUT',folders.path(FILE),data=raw,extra_headers={'If-Match':current['etag'],'Content-Type':'text/markdown; charset=utf-8'},expected=(201,204,412))
 if status==412:raise ValueError('Настройки изменились в Nextcloud или другом окне. Откройте форму заново; ваши изменения не записаны.')
 return {'data':data,'version':cache(data,raw),'storage':'nextcloud','file':FILE}
