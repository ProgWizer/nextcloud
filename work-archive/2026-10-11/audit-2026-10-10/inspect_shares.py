import subprocess
code='''import asyncio,json,os
import nextcloud_objects as nc
async def main():
 data=await nc._json('GET','/ocs/v2.php/apps/files_sharing/api/v1/shares?format=json')
 owner=os.getenv('NEXTCLOUD_OWNER_USER')
 print(json.dumps({'container_type':type(data).__name__,'entries':len(data) if isinstance(data,list) else list(data.keys())}))
 if isinstance(data,list):
  for s in data:
   print(json.dumps({'keys':list(s.keys()),'path':s.get('path'),'owner_match':s.get('shareWith')==owner,'shareType':s.get('shareType'),'permissions':s.get('permissions')},ensure_ascii=False))
asyncio.run(main())'''
subprocess.run(['docker','exec','nextcloud-tgbot','python','-c',code],check=True)
