import json,subprocess,os
def run(args):
 p=subprocess.run(args,capture_output=True,text=True,timeout=20)
 return {'code':p.returncode,'stdout':p.stdout.strip(),'stderr':p.stderr.strip()}
result={'utc':run(['date','-u','+%FT%TZ'])['stdout'],'cpu_count':os.cpu_count(),'load':os.getloadavg(),
'memory':run(['free','-m'])['stdout'],'disk':run(['df','-h','/root'])['stdout'],
'containers':run(['docker','ps','--format','{{.Names}} | {{.Status}}'])['stdout'],
'stats':run(['docker','stats','--no-stream','--format','{{.Name}} | {{.CPUPerc}} | {{.MemUsage}}'])['stdout'],
'bot_image_limits':run(['docker','inspect','--format','{{.Image}}|{{.HostConfig.NanoCpus}}|{{.HostConfig.Memory}}','nextcloud-tgbot'])['stdout'],
'bot_mounts':json.loads(run(['docker','inspect','--format','{{json .Mounts}}','nextcloud-tgbot'])['stdout'])}
info="""import json,sqlite3,os
d=sqlite3.connect('file:/state/reviews.sqlite3?mode=ro',uri=True)
rows=d.execute("SELECT id,duration,status,cloud_saved,length(raw_text),created_at FROM materials WHERE kind='meeting' ORDER BY created_at DESC LIMIT 3").fetchall()
print(json.dumps({'latest_materials':rows,'configuration':{k:os.getenv(k) for k in ['WHISPER_MODEL','WHISPER_CPU_THREADS','WHISPER_BATCH_SIZE','WHISPER_BEAM_SIZE']}},ensure_ascii=False))
"""
result['materials_and_settings']=run(['docker','exec','nextcloud-tgbot','python','-c',info])
print(json.dumps(result,ensure_ascii=False,indent=2))

