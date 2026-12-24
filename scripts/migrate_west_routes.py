"""One-time, reversible migration of existing bound campus accounts. No uploads."""
import argparse
import json
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.hustrun import HustStore, HustError

KEY='west-hand-v1'

def migrate(store):
    if not store.maintenance():raise HustError('请先进入校园跑维护模式。')
    with store.db.transaction() as c:
        if c.execute("SELECT 1 FROM state WHERE namespace='hustrun_route_migration' AND key=?",(str(store.bot)+':'+KEY,)).fetchone():
            return {'already_applied':True}
        if c.execute("SELECT 1 FROM hust_jobs WHERE bot=? AND state='running'",(store.bot,)).fetchone():raise HustError('存在正在运行的任务，请先等待结束。')
        users=[dict(r) for r in c.execute('SELECT qq,revision,route FROM hust_users WHERE bot=? AND active=1 AND account IS NOT NULL',(store.bot,))]
        jobs=[]
        for u in users:
            for row in c.execute("SELECT id,payload FROM hust_jobs WHERE bot=? AND qq=? AND revision=? AND state='queued'",(store.bot,u['qq'],u['revision'])).fetchall():
                jobs.append(dict(row));payload=json.loads(row['payload']);payload['route']='hand'
                c.execute('UPDATE hust_jobs SET payload=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),row['id']))
            c.execute("UPDATE hust_users SET route='hand' WHERE bot=? AND qq=? AND revision=?",(store.bot,u['qq'],u['revision']))
            c.execute("DELETE FROM hust_caps WHERE bot=? AND qq=? AND kind IN ('confirm','web_confirm')",(store.bot,u['qq']))
        c.execute('INSERT INTO state VALUES(?,?,?)',('hustrun_route_migration',str(store.bot)+':'+KEY,json.dumps({'users':users,'jobs':jobs},ensure_ascii=False)))
        return {'users':len(users),'queued_jobs':len(jobs)}

def rollback(store):
    if not store.maintenance():raise HustError('请先进入校园跑维护模式。')
    with store.db.transaction() as c:
        if c.execute("SELECT 1 FROM hust_jobs WHERE bot=? AND state='running'",(store.bot,)).fetchone():raise HustError('存在正在运行的任务。')
        row=c.execute("SELECT value FROM state WHERE namespace='hustrun_route_migration' AND key=?",(str(store.bot)+':'+KEY,)).fetchone()
        if not row:return {'not_applied':True}
        data=json.loads(row['value'])
        for u in data['users']:
            c.execute("UPDATE hust_users SET route=? WHERE bot=? AND qq=? AND revision=? AND route='hand'",(u['route'],store.bot,u['qq'],u['revision']))
        for j in data['jobs']:
            c.execute("UPDATE hust_jobs SET payload=? WHERE id=? AND bot=? AND state='queued'",(j['payload'],j['id'],store.bot))
        c.execute("DELETE FROM state WHERE namespace='hustrun_route_migration' AND key=?",(str(store.bot)+':'+KEY,))
        return {'rolled_back':True}

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--rollback',action='store_true');args=p.parse_args()
    s=Settings();store=HustStore(s,Database(s.database_path))
    print(json.dumps((rollback if args.rollback else migrate)(store)))
