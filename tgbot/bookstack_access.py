"""Explicit publication administrators, dynamically managed in Nextcloud."""
import os
import re
import logging
import identity
import bitrix_access
import bitrix_schedule

FOLDER='Транскрибатор_настройки/Доступы/Архив'
FILE='АдминБитрикса.md'
_menu_users=set()


def parse(text):
    result=set()
    for line in text.splitlines():
        if not re.match(r'^\s*[-*+]\s+',line):
            continue
        match=re.fullmatch(r'\s*[-*+]\s+(?:https://' + re.escape(os.getenv("BITRIX_HOST","example.bitrix24.ru")) + r'/company/personal/user/)?([1-9][0-9]{0,17})/?(?:\s+[—–-]\s+[^\n]+)?\s*',line)
        if not match:
            raise ValueError('Проверьте строки в файле «АдминБитрикса.md».')
        result.add(match[1])
    return result


async def admins():
    import access_groups
    policy = access_groups.current()
    if policy is not None:
        permitted = {uid for g in policy['groups'] if g['rights']['bookstack'] for uid in g['uids']}
        return {bid for bid,uid in policy['accounts'].items() if uid in permitted}
    text=await bitrix_access.read_admin_setting(FOLDER,FILE,limit=16000)
    if text is None:
        return set()
    return parse(text)


async def allowed(author, material_id=None):
    try:
        import access_groups
        policy = access_groups.current()
        if policy is not None:
            authorized = _group_allowed(policy, author=author, material_id=material_id)
        else:
            authorized=str(author) in await admins()
    except Exception as error:
        logging.warning('BookStack publication permissions unavailable (%s)',type(error).__name__)
        authorized=False
    if str(author)==str(bitrix_schedule.OWNER) and bitrix_schedule.enabled():
        user=int(bitrix_schedule._profile()['user'])
        if authorized:
            _menu_users.add(user)
        else:
            _menu_users.discard(user)
    return authorized


def _group_allowed(policy, *, author=None, material_id=None):
    import access_groups
    if author is not None:
        uid = access_groups.author_uid(author, policy)
    else:
        uid = identity.credentials().uid
    material = None
    if material_id is not None:
        import workflow_store as store
        with store._connect() as db:
            row = db.execute('SELECT * FROM materials WHERE id=?', (material_id,)).fetchone()
        if row is None:
            return False
        material = dict(row)
    return bool(uid and uid in access_groups.members('bookstack', material, policy=policy))


async def require_admin(author=None, *, material_id=None):
    import access_groups
    policy = access_groups.current()
    if policy is not None:
        if not _group_allowed(policy, author=author, material_id=material_id):
            raise ValueError('Выгрузка в BookStack не разрешена вашей группе для этого раздела. Настройка — «Доступы.md».')
        user = identity.actor_id()
        if user:
            _menu_users.add(user)
        return
    permitted=await admins()
    if author is not None:
        authorized=str(author) in permitted
    else:
        credential=identity.credentials()
        profile=bitrix_schedule._profile() if bitrix_schedule.enabled() else {}
        if (identity.actor_id()==int(profile.get('user') or 0)
                and credential.uid==profile.get('uid')):
            authorized=str(bitrix_schedule.OWNER) in permitted
        else:
            mapping=await bitrix_access.load_mapping()
            authorized=any(uid==credential.uid and bid in permitted for bid,uid in mapping.items())
        user=identity.actor_id()
        if authorized:
            _menu_users.add(user)
        else:
            _menu_users.discard(user)
    if not authorized:
        raise ValueError('Публиковать в BookStack могут только сотрудники из списка «АдминБитрикса» в настройках Nextcloud.')


def menu_allowed(user, material=None):
    import access_groups
    policy = access_groups.current()
    if policy is not None:
        binding = identity.binding(user) if user else None
        return bool(binding and binding['status']=='active'
                    and binding['uid'] in access_groups.members('bookstack',material,policy=policy))
    return user in _menu_users
