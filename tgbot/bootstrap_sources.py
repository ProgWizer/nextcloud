"""Initial private source folders/policy. Keep the owner's existing policy unchanged."""
from __future__ import annotations
import base64
import json
import os
from pathlib import Path
import sys
from urllib.parse import quote
from urllib.request import Request,urlopen
from urllib.error import HTTPError
from configure_access import configure_read_shares,_request

def bootstrap_sources():
    base=os.environ['NEXTCLOUD_BASE_URL'].rstrip('/')
    user=os.environ['NEXTCLOUD_USER']
    password=os.environ['NEXTCLOUD_PASSWORD']
    owner=os.environ['NEXTCLOUD_OWNER_USER']
    if user==owner: raise RuntimeError('A separate non-administrator bot account is required')
    policy_folder=os.getenv('NEXTCLOUD_POLICY_FOLDER','Транскрибатор_настройки/Промпты').strip('/')
    policy_file=os.getenv('NEXTCLOUD_POLICY_FILE','Политика проверки.md')
    if not policy_folder or policy_file in {'','.','..'} or '/' in policy_file or '\\' in policy_file:
        raise RuntimeError('Invalid configured policy path')
    headers={'Authorization':'Basic '+base64.b64encode((user+':'+password).encode()).decode()}
    dav=base+'/remote.php/dav/files/'+quote(user,safe='')
    current=[]
    for part in policy_folder.split('/'):
        if part in {'','.','..'}: raise RuntimeError('Invalid policy folder segment')
        current.append(part)
        try:
            with urlopen(Request(dav+'/'+quote('/'.join(current),safe='/'),method='MKCOL',headers=headers),timeout=30): pass
        except HTTPError as error:
            if error.code!=405: raise RuntimeError('Policy folder creation failed') from error
    policy_url=dav+'/'+quote(policy_folder+'/'+policy_file,safe='/')
    created=False
    try:
        with urlopen(Request(policy_url,headers=headers),timeout=30) as response:
            policy=response.read(200001)
        if not policy.strip() or len(policy)>200000: raise RuntimeError('Existing policy is empty or too large')
    except HTTPError as error:
        if error.code!=404: raise RuntimeError('Cannot read configured policy') from error
        template=Path(__file__).with_name('moderation_policy.md').read_bytes()
        # Conditional creation never overwrites a policy another process just created.
        create_headers=dict(headers,**{'If-None-Match':'*','Content-Type':'text/markdown; charset=utf-8'})
        try:
            with urlopen(Request(policy_url,method='PUT',headers=create_headers,data=template),timeout=30): pass
            created=True
        except HTTPError as put_error:
            if put_error.code!=412: raise RuntimeError('Initial policy creation failed') from put_error
            # A concurrent writer won. Validate its policy before reporting readiness.
            with urlopen(Request(policy_url,headers=headers),timeout=30) as response:
                policy=response.read(200001)
            if not policy.strip() or len(policy)>200000:
                raise RuntimeError('Concurrent policy is empty or too large')
    configure_read_shares()
    api=base+'/ocs/v2.php/apps/files_sharing/api/v1/shares'
    query='?path='+quote('/'+policy_folder,safe='')+'&reshares=true&subfiles=false&format=json'
    shares=_request('GET',api+query,user,password)
    if not isinstance(shares,list): raise RuntimeError('Unexpected policy share list')
    matches=[s for s in shares if str(s.get('share_type',s.get('shareType',-1)))=='0'
        and s.get('share_with',s.get('shareWith'))==owner and s.get('path')=='/'+policy_folder]
    if not matches:
        _request('POST',api,user,password,form={'path':'/'+policy_folder,'shareType':0,'shareWith':owner,'permissions':3})
    elif not any(int(s.get('permissions',0))&3==3 for s in matches):
        raise RuntimeError('Existing owner policy share needs manual inspection; permissions were preserved')
    return {'policy_created':created,'existing_policy_preserved':not created,'source_access_configured':True}

if __name__=='__main__':
    try: print(json.dumps(bootstrap_sources()))
    except Exception as error:
        print('Source bootstrap failed: '+type(error).__name__,file=sys.stderr)
        sys.exit(1)
