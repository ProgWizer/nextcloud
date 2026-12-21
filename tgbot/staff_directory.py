"""Internal staff and local Nextcloud share recipients. No email stored in snapshot."""
import os
import json
import re
import time
from collections import Counter


async def employees(w):
    departments = set()
    for start in range(0, 10000, 50):
        page = await w.bitrix('im.search.department.list', {'FIND':'','LIMIT':50,'OFFSET':start})
        if isinstance(page,dict):
            page = list(page.values())
        departments.update(str(d['id']) for d in page)
        if len(page)<50:
            break
    else:
        raise ValueError('Department pagination')
    staff = {}
    for start in range(0,len(departments),25):
        data = await w.bitrix('im.department.employees.get',
                              {'ID':sorted(departments)[start:start+25],'USER_DATA':'Y'})
        for rows in data.values():
            for u in rows:
                bid = str(u['id'])
                if (u.get('active') is True and not u.get('bot') and not u.get('extranet')
                        and re.fullmatch('[1-9][0-9]*',bid)):
                    staff[bid] = (u['name'][:160],mail(u.get('email')))
    if not staff:
        raise ValueError('Empty staff source')
    return staff


async def collect(w,staff=None):
    if staff is None:
        staff=await employees(w)
    cloud = {}
    for page in range(1,101):
        data = await w.nc._json('GET','/ocs/v2.php/apps/files_sharing/api/v1/sharees?format=json'
                               f'&itemType=folder&search=&perPage=100&page={page}&shareType=0')
        found = data['users'] + data.get('exact',{}).get('users',[])
        before = len(cloud)
        for x in found:
            v = x['value']
            uid = v['shareWith']
            if v.get('shareType')==0 and re.fullmatch(r'[\w.@+-]{1,128}',uid):
                cloud[uid] = (x['label'][:160],mail(x.get('shareWithDisplayNameUnique')))
        if not found or len(cloud)==before:
            break
    else:
        raise ValueError('Sharee pagination')
    if not staff or not cloud:
        raise ValueError('Empty staff source')
    return staff,cloud


def mail(value):
    return str(value or '').strip().casefold()


def resolve(staff,cloud,file,manual,profiles):
    sources = {}
    reserved = {v.casefold() for v in [*file.values(),*manual.values()] if v}
    counts = Counter(m for _,m in staff.values())
    nc_counts = Counter(m for _,m in cloud.values())
    by_mail = {m:uid for uid,(_,m) in cloud.items() if nc_counts[m]==1}
    for b,(_,m) in staff.items():
        if b in manual:
            uid,source = manual[b],'Вручную'
        elif b in file:
            uid,source = file[b],'Из файла'
        elif counts[m]==1 and re.fullmatch(r'[^@\s]+@'+re.escape(os.getenv('STAFF_MAIL_DOMAIN','example.invalid').lower()),m):
            uid,source = by_mail.get(m),'По почте'
            if uid and uid.casefold() in reserved:
                continue
        else:
            continue
        if not uid or uid not in cloud:
            continue
        if any((str(i)==b and n and n.casefold()!=uid.casefold()) or
               (n and n.casefold()==uid.casefold() and str(i)!=b) for i,n in profiles):
            continue
        sources[b]=(uid,source)
    unique=Counter(u.casefold() for u,_ in sources.values())
    return [dict(bid=b,name=staff[b][0],uid=u,source=s) for b,(u,s) in sources.items()
            if unique[u.casefold()]==1]


async def refresh(w,access,file,staff=None):
    staff,cloud=await collect(w,staff)
    with access.c.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS staff_links(bid TEXT PRIMARY KEY,uid TEXT UNIQUE COLLATE NOCASE)')
        db.execute('CREATE TABLE IF NOT EXISTS staff_snapshot(id INTEGER PRIMARY KEY,data TEXT)')
        manual=dict(db.execute('SELECT bid,uid FROM staff_links'))
        profiles=list(db.execute('SELECT bitrix_id,nextcloud_uid FROM web_users'))
        entries=resolve(staff,cloud,file,manual,profiles)
        snapshot=dict(people=[dict(bid=b,name=n) for b,(n,_) in staff.items()],
                      cloud=[dict(uid=u,name=n) for u,(n,_) in cloud.items()])
        db.execute('INSERT OR REPLACE INTO staff_snapshot VALUES(1,?)',(json.dumps(snapshot),))
        db.execute('INSERT OR REPLACE INTO web_directory VALUES(1,?,?)',(int(time.time()),json.dumps(entries)))
    access.reconcile_links([(e['bid'],e['uid'],access.verified_mail(staff[e['bid']][1])) for e in entries])
