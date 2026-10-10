"""Prepare only the explicitly approved latest recording; never print meeting text."""
import json,os,subprocess
from pathlib import Path
ROOT=Path('/root/parakeet-benchmark-20261010')
ROOT.mkdir(mode=0o700,exist_ok=True)
os.chmod(ROOT,0o700)
for name in ['results','private','models','cache']:
    (ROOT/name).mkdir(mode=0o700,exist_ok=True)
image=subprocess.check_output(['docker','inspect','--format','{{.Image}}','nextcloud-tgbot'],text=True).strip()
info={'bot_image':image,'cpu_limit':1,'memory_limit_gib':4,'source_material_id':'IZEh5vJIyvvd'}
(ROOT/'configuration.json').write_text(json.dumps(info,indent=2))
code=r"""
import asyncio,json,sqlite3,subprocess,hashlib,os
from pathlib import Path
from bot import download_from_nextcloud_recording
temp=Path('/tmp/parakeet-benchmark-20261010')
temp.mkdir(mode=0o700,exist_ok=True)
db=sqlite3.connect('file:/state/reviews.sqlite3?mode=ro',uri=True)
db.row_factory=sqlite3.Row
item=db.execute("SELECT id,duration,recording_name,raw_text FROM materials WHERE id=?",('IZEh5vJIyvvd',)).fetchone()
assert item and item['recording_name'] and 493<item['duration']<495
asyncio.run(download_from_nextcloud_recording(item['recording_name'],temp/'source'))
p=subprocess.run(['ffmpeg','-v','error','-y','-threads','1','-i',str(temp/'source'),'-ac','1','-ar','16000','-c:a','pcm_s16le',str(temp/'input.wav')],capture_output=True)
assert p.returncode==0,'Audio conversion failed'
(temp/'original-whisper.md').write_text(item['raw_text'],encoding='utf-8')
print(json.dumps({'material_id':item['id'],'duration':item['duration'],'audio_sha256':hashlib.sha256((temp/'input.wav').read_bytes()).hexdigest()}))
db.close()
"""
p=subprocess.run(['docker','exec','nextcloud-tgbot','python','-c',code],capture_output=True,text=True,timeout=90)
if p.returncode:
    raise RuntimeError('Recording preparation failed: '+p.stderr[-1000:])
source_meta=json.loads(p.stdout)
for src,dst in [('input.wav','input.wav'),('original-whisper.md','private/original-whisper.md')]:
    with (ROOT/dst).open('wb') as output:
        subprocess.run(['docker','exec','nextcloud-tgbot','cat','/tmp/parakeet-benchmark-20261010/'+src],stdout=output,stderr=subprocess.PIPE,check=True)
    os.chmod(ROOT/dst,0o600)
source_meta['synthetic_only']=False
source_meta['owner_authorized_original_recording']=True
(ROOT/'source.json').write_text(json.dumps(source_meta,indent=2))
cleanup="from pathlib import Path; p=Path('/tmp/parakeet-benchmark-20261010'); [f.unlink() for f in [p/'source',p/'input.wav',p/'original-whisper.md'] if f.is_file()]; p.rmdir()"
subprocess.run(['docker','exec','nextcloud-tgbot','python','-c',cleanup],check=True,capture_output=True)
print(json.dumps({'prepared':True,**source_meta,'configuration':info},indent=2))

