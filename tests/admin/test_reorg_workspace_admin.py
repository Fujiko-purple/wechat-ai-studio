"""W3 管理台最小工作区：计划预览/草稿/送审 API 与页面，真正审批仍走 /inbox。"""
from __future__ import annotations
import sys, unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2];sys.path.insert(0,str(ROOT/'src'));sys.path.insert(0,str(ROOT/'tests'))
from _scratch import scratch_dir
from fastapi.testclient import TestClient
from wxbot_studio.admin.app import create_app
from wxbot_studio.admin.security import CSRF_COOKIE,CSRF_HEADER,AdminSecurityPolicy
from wxbot_studio.core.config import Config
from wxbot_studio.storage import db,schema_world
TS='2026-12-20T00:00:00Z'; PORT=8889; BASE='http://127.0.0.1:'+str(PORT)
class ReorgAdmin(unittest.TestCase):
    def setUp(self):
        self.tmp=scratch_dir(prefix='w3-admin-'); self.path=self.tmp/'world.db'; c=db.connect(self.path); schema_world.init(c); g=schema_world.ensure_global_scope(c)
        c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','a',?)",(TS,)); a=c.execute('SELECT last_insert_rowid()').fetchone()[0]
        c.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)",(a,'a','wxid','号',TS,TS))
        c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','r@chatroom',?)",(TS,)); gr=c.execute('SELECT last_insert_rowid()').fetchone()[0]
        c.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)",(gr,'r@chatroom','群',TS,TS))
        c.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)",(a,gr,TS))
        ids=[]
        for name in ('主卡','副卡'):
            cur=c.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('entity',?,'active',1,?,?)",(gr,TS,TS)); oid=int(cur.lastrowid); c.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,'procedure','研发','摘要')",(oid,gr,name)); ids.append(oid)
        c.close(); self.acct=a; self.group=gr; self.ids=ids
        raw={'app':{'name':'test','environment':'test','timezone':'Asia/Shanghai'},'paths':{'world_db':str(self.path),'index_db':str(self.tmp/'index.db')},'admin':{'host':'127.0.0.1','port':PORT,'access_token':'','allowed_origins':[BASE]}}
        self.cfg=Config(raw=raw,sources=(),base_dir=self.tmp); self.app=create_app(self.cfg,policy=AdminSecurityPolicy.from_config(self.cfg)); self.client=TestClient(self.app,base_url=BASE)
        self.client.get('/reorganize'); self.csrf=self.client.cookies.get(CSRF_COOKIE)
    def tearDown(self): self.client.close()
    def post(self,path,body,accept=True):
        h={'Origin':BASE,CSRF_HEADER:self.csrf}
        if accept: h['Accept']='application/json'
        return self.client.post(path,json=body,headers=h)
    def api(self,a,**body): return self.post('/api/reorg/'+a,{'account':self.acct,'room':self.group,**body})
    def test_page_options_preview_save_submit_and_inbox_approve(self):
        page=self.client.get('/reorganize'); self.assertEqual(page.status_code,200); self.assertIn('reorg-plan',page.text); self.assertIn('reorg.js',page.text)
        r=self.api('options'); self.assertEqual(r.status_code,200,r.text); gs=r.json()['groups']; self.assertEqual((gs[0]['account'],gs[0]['room']),(self.acct,self.group))
        plan={'schema_version':1,'account_scope_id':self.acct,'group_scope_id':self.group,'title':'合并','rationale':'去重','operations':[{'op_id':'m1','type':'merge','retain':{'object_id':self.ids[0],'expected_version':1},'absorb':[{'object_id':self.ids[1],'expected_version':1}],'field_resolutions':[{'field':'canonical_name','strategy':'retain'},{'field':'summary','strategy':'retain'}]}]}
        r=self.api('preview',plan=plan); self.assertEqual(r.status_code,200,r.text); pv=r.json(); self.assertTrue(pv['ready'],pv['conflicts'])
        r=self.api('save',plan=plan); self.assertEqual(r.status_code,200,r.text); d=r.json(); did=d['draft_id']; self.assertEqual(d['revision'],1)
        r=self.api('list'); self.assertEqual(r.status_code,200,r.text); self.assertEqual([x['id'] for x in r.json()['items']],[did])
        r=self.api('submit_draft',draft_id=did,expected_revision=1); self.assertEqual(r.status_code,200,r.text); sub=r.json(); pid=sub['proposal_id']
        # Generic inbox lists and approves the reorg proposal via real human endpoint.
        page=self.client.get('/inbox/'+str(pid)); self.assertEqual(page.status_code,200); self.assertIn('应用知识重组',page.text); self.assertIn('批准应用重组',page.text)
        r=self.post('/inbox/'+str(pid)+'/approve',{'note':'同意重组'}); self.assertEqual(r.status_code,200,r.text); self.assertTrue(r.json()['ok'],r.text)
        # No direct apply API: invalid action 404.
        r=self.api('apply_now',changeset_id=did); self.assertEqual(r.status_code,404)
        r=self.api('list'); self.assertTrue(any(x['status']=='applied' and x['proposal_id']==pid for x in r.json()['items']))
if __name__=='__main__': unittest.main()
