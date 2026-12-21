"""Independent, admin-authorized purge queue. Never claims the bot's normal commands."""
import asyncio
import fcntl
import json
import logging
from pathlib import Path
import time
import web_access as access
import web_commands as commands
import meeting_purge as purge
import nextcloud_objects as nc


def principal(command_id):
    user=access.worker_user(command_id)
    if not access.enabled() or not access.is_admin(user):
        raise ValueError('Окончательное удаление доступно только администратору.')
    return user


def claim():
    with commands.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute("SELECT * FROM commands WHERE state='purge_queued' AND action IN ('meeting_purge_preview','meeting_purge_confirm') ORDER BY created,rowid LIMIT 1").fetchone()
        if row:db.execute("UPDATE commands SET state='purge_running' WHERE id=?",(row['id'],))
        return dict(row) if row else None


async def run():
    commands.initialize();purge.initialize()
    lock=(commands.root()/'purge-worker.lock').open('w')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    with commands.connect() as db:
        db.execute("UPDATE commands SET state='purge_queued' WHERE state='purge_running' AND action IN ('meeting_purge_preview','meeting_purge_confirm')")
    async def heartbeat():
        while True:
            Path('/tmp/purge-worker.ready').touch()
            await asyncio.sleep(5)
    task=asyncio.create_task(heartbeat())
    try:
        while True:
            command=claim()
            if not command:
                await asyncio.sleep(.4);continue
            try:
                user=principal(command['id']);value=json.loads(command['payload'])
                async with asyncio.timeout(180):
                    if command['action']=='meeting_purge_preview':
                        result=await purge.preview(value['material_id'],user['id'])
                    else:
                        result=await purge.confirm(value['material_id'],user['id'],value['token'],value['confirmation'],command['id'])
                commands.finish(command['id'],'done',result)
            except Exception as error:
                logging.warning('Meeting purge action failed: %s',type(error).__name__)
                if isinstance(error,(ValueError,access.Denied)):message=str(error)
                elif isinstance(error,nc.NextcloudError) and error.status in {401,403}:
                    message='Nextcloud не разрешил удалить папку. Материалы на сайте сохранены. Проверьте права сервисного аккаунта.'
                else:
                    message='Не удалось подтвердить завершение удаления. Данные в корзине сохранены. Нажмите «Проверить и завершить», чтобы сверить результат с Nextcloud.'
                commands.finish(command['id'],'error',{'error':message})
    finally:
        task.cancel();lock.close()


if __name__=='__main__':
    asyncio.run(run())
