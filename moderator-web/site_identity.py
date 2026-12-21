"""Identity evidence for roster access. Suggestions are never authorization."""
import time
import web_access as access
import web_commands as commands


def merged(info, claims):
    """Call only after validation of issuer, signature, audience, nonce and subject."""
    if info.get('sub') != claims.get('sub') or not info.get('sub'):
        raise access.Denied('Аккаунты при входе не совпадают.')
    signed = access.verified_mail(claims.get('email'))
    current = access.verified_mail(info.get('email'))
    if ('email' in info and 'email' in claims and current != signed):
        return dict(info, email_verified=False)
    if 'email_verified' in claims and claims['email_verified'] is not True:
        return dict(info, email_verified=False)
    if 'email_verified' in info:
        return info
    if signed and claims.get('email_verified') is True and ('email' not in info or current == signed):
        return dict(info, email=claims['email'], email_verified=True)
    return info


def remember(db, key, info, claims, expiry):
    db.execute('CREATE TABLE IF NOT EXISTS site_mail_proof(session_key TEXT PRIMARY KEY, digest TEXT, until INTEGER)')
    db.execute('DELETE FROM site_mail_proof WHERE until<=? OR session_key NOT IN (SELECT token_hash FROM web_sessions)',
               (int(time.time()),))
    if claims.get('email_verified') is True and info.get('email_verified') is True:
        digest = access.verified_mail(claims.get('email'))
        if digest and digest == access.verified_mail(info.get('email')):
            db.execute('INSERT OR REPLACE INTO site_mail_proof VALUES(?,?,?)',
                       (key, digest, min(expiry, int(claims['exp']))))


def refreshed(user, info):
    with commands.connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='site_mail_proof'").fetchone():
            return info, None
        proof = db.execute('SELECT digest FROM site_mail_proof WHERE session_key=? AND until>?',
                           (user['token_hash'], int(time.time()))).fetchone()
        if not proof:
            return info, None
        if (info.get('sub') != user['subject'] or
                ('email_verified' in info and info['email_verified'] is not True) or
                ('email' in info and access.verified_mail(info['email']) != proof[0])):
            db.execute('DELETE FROM site_mail_proof WHERE session_key=?', (user['token_hash'],))
            return info, None
        if 'email' in info:
            return dict(info, email_verified=True), None
        return info, proof[0]


def directory_status(user):
    if user['disabled']:
        return 'Вход заблокирован'
    if not access.roles(user):
        return 'Нет роли на сайте'
    if access.is_admin(user):
        return 'Полный доступ по роли'
    bid = access.site_user(user).get('bitrix_id')
    if bid:
        return ('Привязка вручную' if user.get('bitrix_id') else 'Автоматическая привязка') + ' · Битрикс24 №' + bid
    with commands.connect() as db:
        if not db.execute('SELECT 1 FROM web_verified_mail WHERE user_id=?', (user['id'],)).fetchone():
            return 'Нет подтверждённой почты. Проверьте личный ID Битрикс24 и сохраните привязку.'
    return 'Нет однозначной связи с Битрикс24. Проверьте актуальность справочника и совпадение адресов.'


def warnings(mid, participants):
    if not participants:
        return []
    with commands.connect() as db:
        users = [dict(row) for row in db.execute('SELECT * FROM web_users')]
    by_id = {}
    for user in users:
        bid = access.site_user(user).get('bitrix_id')
        if bid:
            by_id.setdefault(bid, []).append(user)
    missing = []
    for person in participants:
        bid = str(person['id'])
        matches = by_id.get(bid, [])
        if any(access.can_view(user, mid) for user in matches):
            continue
        if not matches:
            reason = 'нет привязки к аккаунту сайта'
        elif all(user['disabled'] for user in matches):
            reason = 'вход заблокирован'
        elif not any(access.roles(user) for user in matches if not user['disabled']):
            reason = 'нет роли'
        else:
            reason = 'нет права просмотра'
        missing.append({'id': bid, 'name': person.get('name') or '№' + bid, 'reason': reason})
    return missing
