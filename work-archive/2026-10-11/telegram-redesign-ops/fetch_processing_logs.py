"""Read-only server log export. Credentials stay inside the existing SSH worker."""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "server-logs"
OUT.mkdir(exist_ok=True)
REMOTE = r'''
import datetime,json,subprocess,re,shlex
def run(args):
    p=subprocess.run(args,capture_output=True,text=True,timeout=45)
    return p.returncode,p.stdout,p.stderr
def clean(text):
    text=re.sub(r'bot[0-9]+:[A-Za-z0-9_-]+','bot[REDACTED]',text)
    text=re.sub(r'\b[0-9]{6,}:[A-Za-z0-9_-]{20,}','[TOKEN REDACTED]',text)
    text=re.sub(r'\bsk-[A-Za-z0-9_-]+','[KEY REDACTED]',text)
    text=re.sub(r'(?i)(Bearer\s+)\S+',r'\1[REDACTED]',text)
    text=re.sub(r'(?i)((?:password|api_key|token|authorization)\s*[=:]\s*)[^\s,;]+',r'\1[REDACTED]',text)
    text=re.sub(r'https?://[^/\s:@]+:[^/\s@]+@','https://[REDACTED]@',text)
    text=re.sub(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}','[EMAIL REDACTED]',text)
    return text
result={'checked_at_utc':datetime.datetime.now(datetime.timezone.utc).isoformat()}
code,out,err=run(['docker','inspect','--format','{{json .State}}','nextcloud-tgbot'])
state=json.loads(out) if code==0 else {}
result['bot_state']={'status':state.get('Status'),'started_at':state.get('StartedAt'),'health':state.get('Health',{}).get('Status')}
for name in ['nextcloud-tgbot','nextcloud-moderator']:
    since='48h' if name=='nextcloud-tgbot' else state.get('StartedAt','2h')
    code,out,err=run(['docker','logs','--timestamps','--since',since,'--tail','10000',name])
    lines=sorted((out+err).splitlines())
    if name=='nextcloud-moderator':
        selected=[x for x in lines if not ('/api/tags' in x or '/api/ps' in x or '/api/version' in x or '| HEAD ' in x)]
    else:
        selected=lines
    result[name]={'exit_code':code,'total_lines':len(lines),'lines':[clean(x) for x in selected[-1500:]]}
dbcode="""import json,os,sqlite3
from pathlib import Path
path=Path(os.getenv('REVIEW_DB_PATH','/state/reviews.sqlite3'))
db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
db.row_factory=sqlite3.Row
materials=[dict(x) for x in db.execute('SELECT id,kind,status,duration,failure_stage,cloud_saved,generation_state,created_at,updated_at FROM materials ORDER BY created_at DESC LIMIT 10')]
metrics=[dict(x) for x in db.execute('SELECT audio_seconds,wall_seconds,created_at FROM processing_metrics ORDER BY created_at DESC LIMIT 10')]
print(json.dumps({'materials':materials,'metrics':metrics,'moderator_model':os.getenv('OLLAMA_MODEL'),'moderator_url':os.getenv('OLLAMA_BASE_URL')},ensure_ascii=False))
db.close()
"""
code,out,err=run(['docker','exec','nextcloud-tgbot','python','-c',dbcode])
if code==0: result['processing_state']=json.loads(clean(out))
else: result['processing_state_error']=clean(err)
code,out,err=run(['docker','ps','--format','{{.Names}} | {{.Status}}'])
result['containers']=out.splitlines() if code==0 else [clean(err)]
print(json.dumps(result,ensure_ascii=False))
'''
command = "python3 -c '" + REMOTE.replace("'", "'\\''") + "'"
requests = json.dumps({"op": "run", "command": command, "timeout": 100}) + "\n" + json.dumps({"op": "close"}) + "\n"
proc = subprocess.run([sys.executable, "-u", str(ROOT / "telegram-redesign-ops" / "worker.py")],
                      input=requests,capture_output=True,text=True,encoding="utf-8",timeout=120)
data = None
for line in proc.stdout.splitlines():
    if line.startswith('{"checked_at_utc"'):
        data = json.loads(line)
        break
if data is None:
    print(proc.stdout)
    print(proc.stderr)
    raise SystemExit("Log fetch failed")
(OUT / "server-logs-2026-10-10.json").write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding="utf-8")
parts = [
    "Выгрузка логов сервера 13.140.94.101",
    "Снято (UTC): " + data["checked_at_utc"],
    "Временные метки исходных журналов указаны в UTC. Москва = UTC+3.",
    "Токены и адреса электронной почты маскируются.",
]
for name in ["nextcloud-tgbot", "nextcloud-moderator"]:
    block=data[name]
    parts += ["", name, "Получено строк: " + str(block["total_lines"])]
    if name=="nextcloud-moderator":
        parts += ["Период: после запуска текущего бота. Регулярные запросы проверки здоровья исключены."]
    parts += block["lines"] or ["Нет событий за выбранный период."]
parts += ["", "Состояние материалов (без текстов и имён файлов):", json.dumps(data.get("processing_state"),ensure_ascii=False,indent=2)]
(OUT / "server-logs-2026-10-10.txt").write_text("\n".join(parts)+"\n",encoding="utf-8")
summary={k:v for k,v in data.items() if k not in ["nextcloud-tgbot","nextcloud-moderator"]}
summary["bot_logs"]=data["nextcloud-tgbot"]
summary["moderator_logs"]={"total_lines":data["nextcloud-moderator"]["total_lines"],"selected_count":len(data["nextcloud-moderator"]["lines"]),"latest":data["nextcloud-moderator"]["lines"][-20:]}
summary["artifact"]=str(OUT / "server-logs-2026-10-10.txt")
print(json.dumps(summary,ensure_ascii=False,indent=2))

