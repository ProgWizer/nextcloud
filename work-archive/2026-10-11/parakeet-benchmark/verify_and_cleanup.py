"""Verify benchmark isolation and remove only the stopped test containers."""
import hashlib,json,os,subprocess
from pathlib import Path
ROOT=Path('/root/parakeet-benchmark-20261010')
def inspect(name):
    return json.loads(subprocess.check_output(['docker','inspect',name],text=True))[0]
config=json.loads((ROOT/'configuration.json').read_text())
checks={'containers':{}}
names=['parakeet-setup-20261010','parakeet-bench-parakeet-20261010','parakeet-bench-whisper-20261010']
for name in names:
    value=inspect(name)
    assert not value['State']['Running'] and value['State']['ExitCode']==0 and not value['State']['OOMKilled'],name
    checks['containers'][name]={'exit_code':value['State']['ExitCode'],'oom_killed':value['State']['OOMKilled'],
        'network_mode':value['HostConfig']['NetworkMode'],'cpu_limit':value['HostConfig']['NanoCpus']/1e9,
        'memory_limit_gib':value['HostConfig']['Memory']/1024**3}
    if 'bench-' in name:
        assert value['HostConfig']['NetworkMode']=='none'
        assert value['HostConfig']['NanoCpus']==1_000_000_000
bot=inspect('nextcloud-tgbot')
checks['bot']={'running':bot['State']['Running'],'health':bot['State'].get('Health',{}).get('Status'),
    'image_unchanged':bot['Image']==config['bot_image']}
assert checks['bot']['running'] and checks['bot']['health']=='healthy' and checks['bot']['image_unchanged']
source=json.loads((ROOT/'source.json').read_text())
checks['input_sha256_matches']=hashlib.file_digest((ROOT/'input.wav').open('rb'),'sha256').hexdigest()==source['audio_sha256']
assert checks['input_sha256_matches']
checks['private_directory_permissions']=oct((ROOT/'private').stat().st_mode&0o777)
assert (ROOT/'private').stat().st_mode&0o777==0o700
metadata={'checked':checks,'completed_test_containers_removed':[],'private_recording_and_transcripts_retained_on_server':True}
for name in names:
    subprocess.run(['docker','rm',name],check=True,capture_output=True)
    metadata['completed_test_containers_removed'].append(name)
(ROOT/'results/verification.json').write_text(json.dumps(metadata,indent=2))
print(json.dumps(metadata,indent=2))

