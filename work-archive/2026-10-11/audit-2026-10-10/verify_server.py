"""Verify the installed code and private source access using only synthetic files."""
import hashlib
import base64
import json
import subprocess
from pathlib import Path

root=Path('/root/nextcloud')
ops=Path('/root/tgbot-logic-fixes-20261010')
state=json.loads((ops/'state.json').read_text())
assert state['state']=='deployed'
container=json.loads(subprocess.check_output(['docker','inspect','nextcloud-tgbot']))[0]
assert container['Image']==state['candidate_image']
assert container['State']['Health']['Status']=='healthy'
for name, record in state['manifest'].items():
    assert hashlib.sha256((root/name).read_bytes()).hexdigest()==record['after'],name
    data=subprocess.check_output(['docker','exec','nextcloud-tgbot','cat','/app/'+Path(name).name])
    assert hashlib.sha256(data).hexdigest()==record['after'],name
moderator=json.loads(subprocess.check_output(['docker','inspect','nextcloud-moderator']))[0]
assert moderator['Image']==state['moderator_image'] and moderator['State']['Health']['Status']=='healthy'

code=r'''import asyncio,hashlib,json,os,secrets,tempfile
from pathlib import Path
from urllib.parse import quote,urlparse
import bot
import nextcloud_objects as nc
async def main():
    records=[]
    try:
        with tempfile.TemporaryDirectory(prefix='ux-source-smoke-') as directory:
            marker='[ТЕСТ] ux-'+secrets.token_hex(8)
            for key,default,suffix in [('NEXTCLOUD_RECORDINGS_FOLDER','Записи встреч','.wav'),
                                       ('NEXTCLOUD_RAW_FOLDER','Транскрибация встреч','.md'),
                                       ('NEXTCLOUD_PROCESSED_FOLDER','Выгрузка встреч','.checked.md')]:
                folder=os.getenv(key,default)
                await nc.ensure_source_access(folder)
                path=Path(directory)/(marker+suffix)
                if suffix=='.wav':
                    import wave
                    with wave.open(str(path),'wb') as wav:
                        wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(16000);wav.writeframes(b'\x00\x00'*8000)
                else:
                    path.write_text('# [ТЕСТ]\n\n- **00:00–00:01** Подготовить тестовый баннер.\n')
                expected=hashlib.sha256(path.read_bytes()).hexdigest()
                await bot.upload_to_nextcloud(path,folder)
                dav='/remote.php/dav/files/'+quote(os.getenv('NEXTCLOUD_USER'),safe='')+'/'+nc._safe_path(folder,path.name)
                record={'path':dav,'name':path.name}
                records.append(record)
                link=await nc._file_browser_link(folder,path.name)
                assert link
                file_id=int(urlparse(link).path.rstrip('/').split('/')[-1])
                _,data=await nc._request('GET',dav)
                assert hashlib.sha256(data).hexdigest()==expected
                record.update(file_id=file_id,hash=expected,owner=os.getenv('NEXTCLOUD_OWNER_USER'))
        for record in records:
            print(json.dumps(record,ensure_ascii=False))
    finally:
        if len(records)!=3 or any('hash' not in record for record in records):
            for record in records:
                assert record['name'].startswith('[ТЕСТ] ux-') and '/' not in record['name']
                await nc._request('DELETE',record['path'],expected=(204,))
asyncio.run(main())'''
result=subprocess.run(['docker','exec','nextcloud-tgbot','python','-c',code],capture_output=True,text=True)
if result.returncode:
    print('SYNTHETIC_SOURCE_SMOKE_FAILED')
    # Only diagnostic stack traces: this script never reads user file bodies.
    print(result.stderr[-2500:])
    raise SystemExit(result.returncode)
records=[json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
assert len(records)==3
encoded=base64.b64encode(json.dumps(records).encode()).decode()
compose=['docker','compose','-f',str(root/'docker-compose.yml')]
container_id=subprocess.check_output(compose+['ps','-q','nextcloud']).decode().strip()
php="require_once '/var/www/html/lib/base.php'; $records=json_decode(base64_decode('"+encoded+"'),true); $root=\\OC::$server->get(\\OCP\\Files\\IRootFolder::class); foreach($records as $record){ $nodes=$root->getUserFolder($record['owner'])->getById($record['file_id']); if(count($nodes)!==1 || hash('sha256',$nodes[0]->getContent())!==$record['hash']){throw new \\RuntimeException('Synthetic owner access failed');}} echo 'OWNER_MOUNT_VERIFIED';"
try:
    output=subprocess.check_output(['docker','exec','-u','www-data',container_id,'php','-r',php],stderr=subprocess.STDOUT).decode()
    assert 'OWNER_MOUNT_VERIFIED' in output
finally:
    cleanup="import asyncio,json;import nextcloud_objects as nc\nrecords="+repr(records)+"\nasync def main():\n for record in records:\n  assert record['name'].startswith('[ТЕСТ] ux-') and '/' not in record['name']\n  await nc._request('DELETE',record['path'],expected=(204,))\nasyncio.run(main())"
    subprocess.run(['docker','exec','nextcloud-tgbot','python','-c',cleanup],check=True)
print(json.dumps({'deployed_source_hashes':True,'bot_healthy':True,'moderator_preserved':True,
                  'synthetic_source_roundtrip':len(records),'private_owner_shares_verified':True}))
logs=subprocess.check_output(['docker','logs','--since',state['started'],'nextcloud-tgbot'],stderr=subprocess.STDOUT).decode(errors='replace')
assert 'Start polling' in logs
assert 'TerminatedByOtherGetUpdates' not in logs and 'Conflict: terminated' not in logs
assert 'ERROR' not in logs
print('POLLING_VERIFIED')
status=subprocess.check_output(compose+['exec','-T','-u','www-data','nextcloud','php','occ','status','--output=json'])
nextcloud=json.loads(status)
assert nextcloud['installed'] and not nextcloud['maintenance'] and not nextcloud['needsDbUpgrade']
print('NEXTCLOUD_STATUS_VERIFIED')
(ops/'verification.json').write_text(json.dumps({'source_hashes':True,'health':True,'moderator':True,'source_roundtrip':True,'polling':True,'nextcloud':True}))
