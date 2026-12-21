import asyncio,sqlite3,json
from unittest.mock import patch,AsyncMock
from contextlib import nullcontext
import web_workflow as w,telemost_jobs as jobs
db=sqlite3.connect(':memory:')
db.row_factory=sqlite3.Row
db.execute('CREATE TABLE telemost_jobs(material_id TEXT,state TEXT)')
db.execute("INSERT INTO telemost_jobs VALUES ('sample','submitted')")
with (patch.object(w,'operator',return_value=123),
      patch.object(w,'author',return_value='103'),
      patch.object(w.identity,'acting_as',return_value=nullcontext()),
      patch.object(w.identity,'validate_current',new_callable=AsyncMock),
      patch.object(w,'material',return_value={'id':'sample','user_id':123}),
      patch.object(w.store,'_connect',return_value=db),
      patch.object(jobs,'request_stop') as stop,
      patch.object(jobs,'auto_start',new_callable=AsyncMock,return_value=({'material_id':'sample'},False)) as start):
    for action,payload in [('url',{'url':'https://telemost.yandex.ru/j/12345678901234'}),('stop',{'material_id':'sample'})]:
        asyncio.run(w._execute(dict(action=action,payload=json.dumps(payload),id='test')))
    start.assert_awaited_once()
    stop.assert_called_once()
    jobs._save_agenda('sample','agenda')
    assert db.execute('select text from meeting_agendas').fetchone()[0]=='agenda'
print('PASS start stop agenda')
