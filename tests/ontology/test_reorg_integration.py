"""W3 接入验证：world v9 正式迁移、通用 approval.approve/reject 对重组提案分发。"""
from __future__ import annotations
import sys, unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2];sys.path.insert(0,str(ROOT/'src'));sys.path.insert(0,str(ROOT/'tests'))
from _scratch import scratch_dir
from wxbot_studio.ontology import approval, proposals, repo, reorganization as rz
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.storage import db, schema_world
TS='2026-12-20T00:00:00Z'
class ReorgIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp=scratch_dir(prefix='w3-integration-'); self.conn=db.connect(self.tmp/'world.db'); res=schema_world.init(self.conn)
        self.assertEqual(res.version, 9); self.gid=schema_world.ensure_global_scope(self.conn)
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','a',?)",(TS,)); self.acct=self.conn.execute('SELECT last_insert_rowid()').fetchone()[0]
        self.conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)",(self.acct,'a','wxid_a','号',TS,TS))
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','r@chatroom',?)",(TS,)); self.group=self.conn.execute('SELECT last_insert_rowid()').fetchone()[0]
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)",(self.group,'r@chatroom','群',TS,TS))
        self.conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)",(self.acct,self.group,TS))
        self.scope=resolve_scope_set(self.gid,self.acct,self.group); self.allowed=[self.gid,self.acct,self.group]
    def tearDown(self): self.conn.close()
    def _entity(self,name,summary):
        cur=self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('entity',?,'active',1,?,?)",(self.group,TS,TS)); oid=int(cur.lastrowid)
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?, 'procedure','研发',?)",(oid,self.group,name,summary)); return oid
    def _plan(self,keep,abs):
        return {'schema_version':1,'account_scope_id':self.acct,'group_scope_id':self.group,'title':'通用审批接入验证','rationale':'合并重复交接记录','operations':[{'op_id':'m1','type':'merge','retain':{'object_id':keep,'expected_version':1},'absorb':[{'object_id':abs,'expected_version':1}],'field_resolutions':[{'field':'canonical_name','strategy':'retain'},{'field':'summary','strategy':'retain'}]}]}
    def test_generic_approval_applies_then_idempotent_and_reject_updates_changeset(self):
        keep=self._entity('研发交接记录','旧摘要'); absorb=self._entity('研发交接清单','新摘要')
        sub=rz.submit(self.conn,self.scope,self._plan(keep,absorb),actor_id='tester')
        self.assertTrue(sub['created']); pid=sub['proposal_id']; csid=sub['changeset_id']
        self.assertEqual(self.conn.execute('SELECT status FROM reorg_changesets WHERE id=?',(csid,)).fetchone()[0],'pending')
        res=approval.approve(self.conn,pid,allowed_scope_ids=self.allowed,actor_type='admin',actor_id='owner')
        self.assertEqual(res.outcome,'success',res); self.assertEqual(res.detail.get('changeset_id'),csid)
        self.assertEqual(repo.get_object(self.conn,keep)['version'],2); self.assertEqual(repo.get_object(self.conn,absorb,allow_archived=True)['status'],'archived')
        again=approval.approve(self.conn,pid,allowed_scope_ids=self.allowed,actor_type='admin',actor_id='owner')
        self.assertEqual(again.outcome,'success',again); self.assertTrue(again.detail.get('idempotent'))
        self.assertEqual(self.conn.execute('SELECT status FROM reorg_changesets WHERE id=?',(csid,)).fetchone()[0],'applied')
        # 拒绝关联状态
        k2=self._entity('待拒绝主卡','摘要甲'); a2=self._entity('待拒绝副卡','摘要乙')
        sub2=rz.submit(self.conn,self.scope,self._plan(k2,a2),actor_id='tester'); p2=sub2['proposal_id']; c2=sub2['changeset_id']
        rej=approval.reject(self.conn,p2,actor_type='admin',actor_id='owner',note='不合并')
        self.assertEqual(rej.outcome,'rejected'); self.assertEqual(self.conn.execute('SELECT status FROM reorg_changesets WHERE id=?',(c2,)).fetchone()[0],'rejected')
        self.assertEqual(repo.get_object(self.conn,k2)['version'],1); self.assertEqual(repo.get_object(self.conn,a2)['status'],'active')
if __name__=='__main__': unittest.main()
