import subprocess
code = r'''import asyncio, json, os
import nextcloud_objects as nc
async def main():
    owner=os.getenv('NEXTCLOUD_OWNER_USER','').strip()
    shares=await nc._json('GET','/ocs/v2.php/apps/files_sharing/api/v1/shares?format=json')
    summary=[]
    for key,default in [('NEXTCLOUD_RECORDINGS_FOLDER','Записи встреч'),('NEXTCLOUD_RAW_FOLDER','Транскрибация встреч'),('NEXTCLOUD_PROCESSED_FOLDER','Выгрузка встреч')]:
        folder=os.getenv(key,default).strip('/')
        matches=[s for s in shares if str(s.get('path','')).strip('/')==folder and s.get('shareWith')==owner and int(s.get('shareType',-1))==0]
        files=await nc._list_folder_files(folder)
        summary.append({'folder':folder,'file_count':len(files),'owner_share':bool(matches),'permissions':[s.get('permissions') for s in matches]})
    print(json.dumps({'owner_configured':bool(owner),'folders':summary},ensure_ascii=False))
asyncio.run(main())'''
subprocess.run(['docker','exec','nextcloud-tgbot','python','-c',code],check=True)
