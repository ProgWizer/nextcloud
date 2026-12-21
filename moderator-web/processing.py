"""Public processing progress derived only from persisted state."""
import math
import json
import time
import sqlite3
import web_commands as commands
STAGES={'queued':'Ожидает запуска','preparing':'Подготавливаем суммаризацию','generating':'Готовим протокол','saving':'Сохраняем новый протокол'}

def attach(items):
    try:
      with sqlite3.connect((commands.root()/'commands.sqlite3').resolve().as_uri()+'?mode=ro',uri=True,timeout=3) as db:
        db.row_factory=sqlite3.Row
        rows=db.execute("SELECT id,payload,state,result,created FROM commands WHERE action='regenerate' ORDER BY created DESC,rowid DESC").fetchall()
    except sqlite3.OperationalError:
        rows=[]
    latest={}
    for row in rows:
        try:
            value=json.loads(row['payload']);result=json.loads(row['result'] or '{}');ident=value.get('material_id')
            if ident not in latest:latest[ident]=(row,result)
        except (ValueError,TypeError):continue
    for item in items:
        row,result=latest.get(item['id'],(None,{}));pending=row is not None and row['state'] in {'queued','running'}
        if pending:
            p=result.get('progress',{});stage=p.get('stage','queued' if row['state']=='queued' else 'preparing')
            item['processing']={'active':True,'label':STAGES.get(stage,'Готовим протокол'),'started':p.get('started',row['created']),'stage_started':p.get('stage_started',row['created']),'error':'','retry':False}
        elif row is not None and row['state']=='error':
            item['processing']={'active':False,'label':'Не удалось переделать протокол','error':result.get('error','Откройте встречу и проверьте результат перед повтором.'),'retry':bool(item.get('has_protocol') and item.get('generation_state')=='done' and result.get('progress',{}).get('stage')!='saving'),'started':row['created']}
        elif item.get('state') in {'processing','recording','attention'}:
            item['processing']={'active':item['state']!='attention','label':item.get('stage') or item.get('state_label'),'error':item.get('error_detail',''),'retry':False}
        else:item['processing']=None
    for item in items:
        timing=item.get('timing') or {}
        progress=item.get('processing')
        if progress and progress.get('active') and timing.get('label'):
            progress['label']=timing['label']
            if timing.get('audio_total'):
                progress['timing_detail']='Распознано '+str(int(timing.get('audio_done',0)//60))+' из '+str(math.ceil(timing['audio_total']/60))+' мин записи.'
            if timing.get('asr_seconds') is not None and timing.get('audio_done',0)>=timing.get('audio_total',1):
                seconds=round(timing['asr_seconds'])
                progress['timing_detail']='Распознавание завершено за '+str(seconds//60)+' мин '+str(seconds%60)+' сек.'
            if timing.get('eta_high') is not None:
                progress['timing_detail']+=' На распознавание осталось примерно '+str(max(1,round(timing['eta_low']/60)))+'–'+str(max(1,math.ceil(timing['eta_high']/60)))+' мин.'
    return items
