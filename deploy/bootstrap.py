"""Initialise only the new installation's named volumes."""
import os
from pathlib import Path
import workflow_store, identity, web_commands, access_groups, telemost_jobs
import automatic_summary, telegram_protocol_jobs, bitrix_schedule

def init():
    if os.getenv('WEB_AUTH_MODE')!='oidc':
        raise RuntimeError('OIDC is required')
    for directory in ['/state','/web-state','/identity-secrets','/telemost-spool','/voice','/voice/jobs','/voice/results']:
        path=Path(directory)
        path.mkdir(exist_ok=True,parents=True)
        if directory.startswith('/voice') or directory=='/telemost-spool':
            os.chown(path,1000,0 if directory.startswith('/voice') else 1000)
            path.chmod(0o2770)
    for role in ('core','automatic','telegram','summary'):
        Path('/service-status', role).mkdir(parents=True, exist_ok=True)
    workflow_store.initialize()
    identity.initialize_key()
    identity.verify_vault()
    web_commands.initialize()
    access_groups.initialize()
    telemost_jobs.initialize()
    telegram_protocol_jobs.initialize()
    automatic_summary.initialize()
    bitrix_schedule.initialize()
    with web_commands.connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS web_roster_start(id INTEGER PRIMARY KEY CHECK(id=1),started INTEGER NOT NULL)')
        db.execute("INSERT OR IGNORE INTO web_roster_start VALUES (1,unixepoch())")
    print('Database and queues ready')


def defaults():
    import app_settings, prompt_settings
    uid = os.environ["WEB_ADMIN_UID"]
    policy = f"""## Группа: Администраторы
Участники: nextcloud:{uid}
Разделы: *
Материалы: чтение
Итоги: редактирование
Wiki: доступ
Настройки: да
BookStack: да
"""
    access_groups.parse(policy)
    return {
        "Транскрибатор_настройки/Доступы/Доступы.md": policy,
        "Транскрибатор_настройки/Доступы/Аккаунты.md": f"- {bitrix_schedule.OWNER} → {uid}\n",
        "Транскрибатор_настройки/Промпты/Политика проверки.md":
            Path(__file__).with_name("moderation_policy.md").read_text(encoding="utf-8"),
        app_settings.DEFAULT_PATHS["templates"] + "/По умолчанию.md": prompt_settings.DEFAULT_SUMMARY,
    }


async def cloud():
    import app_settings, nextcloud_objects as nc
    files = defaults()
    root = app_settings.DEFAULT_PATHS["recordings"]
    folders = {root + "/Входящие", root + "/Проекты", "Транскрибация встреч",
               "Выгрузка встреч", "Записи встреч"}
    folders.update(name.rsplit("/", 1)[0] for name in files)
    with identity.service_scope():
        service = identity.credentials()
        if service.uid != "meeting_bot":
            raise RuntimeError("Expected meeting_bot")
        base = "/remote.php/dav/files/meeting_bot/"
        created = set()
        for folder in sorted(folders):
            parts = folder.split("/")
            for i in range(1, len(parts)+1):
                path = base + nc._safe_path(*parts[:i])
                if path not in created:
                    await nc._request("MKCOL", path, expected=(201, 405))
                    created.add(path)
        for name, body in files.items():
            await nc._request("PUT", base + nc._safe_path(name), data=body.encode(),
                              extra_headers={"If-None-Match": "*"}, expected=(201, 412))
        await access_groups.refresh()
        if os.environ["WEB_ADMIN_UID"] not in access_groups.settings_admins(service.base.rstrip("/")):
            raise RuntimeError("Check Nextcloud access policy and WEB_ADMIN_UID")
    print("Cloud settings ready")


if __name__ == "__main__":
    import asyncio, sys
    init()
    if "--cloud" in sys.argv:
        asyncio.run(cloud())
