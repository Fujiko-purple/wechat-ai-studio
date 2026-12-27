"""分类目录与视图跟随：SearchPlan 兼容、显式跟随不悄悄变成全库。"""
from __future__ import annotations
import json, sys, unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2];sys.path.insert(0,str(ROOT/'src'));sys.path.insert(0,str(ROOT/'tests'))
from _scratch import scratch_dir
from wxbot_studio.curator import view_store, views
from wxbot_studio.curator.manifest import Problem
from wxbot_studio.curator.workspace import Journal
from wxbot_studio.ontology import approval, classification_registry as registry
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.search.plan import parse_search_plan, plan_schema_for_prompt
from wxbot_studio.storage import db, schema_world
TS='2026-12-20T00:00:00Z'

class ClassificationViews(unittest.TestCase):
    def setUp(self):
        self.tmp=scratch_dir(prefix='w1-views-');self.conn=db.connect(self.tmp/'world.db');schema_world.init(self.conn);self.gid=schema_world.ensure_global_scope(self.conn)
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','a',?)",(TS,));self.acct=self.conn.execute('SELECT last_insert_rowid()').fetchone()[0]
        self.conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)",(self.acct,'a','wxid_a','号',TS,TS))
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','r@chatroom',?)",(TS,));self.group=self.conn.execute('SELECT last_insert_rowid()').fetchone()[0]
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)",(self.group,'r@chatroom','群',TS,TS))
        self.conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)",(self.acct,self.group,TS))
        for oid,name in ((1,'研发交接记录'),(2,'上线排班')):
            self.conn.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(?,'entity',?,'active',1,?,?)",(oid,self.group,TS,TS))
            self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,'procedure','研发',?)",(oid,self.group,name,'交接' if oid==1 else '值班'))
        self.scope=resolve_scope_set(self.gid,self.acct,self.group)
        self.log=Journal(self.tmp/'world.db')
        self.defn={'schema_version':1,'name':'发布交接','aliases':[],'definition':'发布前交接','include_when':'研发','exclude_when':'值班','positive_examples':['核对什么'],'negative_examples':['谁值班'],'retrieval_terms':['交接'],'match':{'kinds':['entity'],'domains':['研发'],'categories':[],'any':['交接'],'all':[],'none':['排班'],'include_refs':[],'exclude_ids':[]}}
    def tearDown(self): self.conn.close()
    def _publish(self):
        p=registry.publication_preview(self.conn,self.scope,account_scope_id=self.acct,group_scope_id=self.group,definition=self.defn,target_class_id=None,expected_head=0)
        s=registry.submit_publish(self.conn,self.scope,account_scope_id=self.acct,group_scope_id=self.group,definition=self.defn,target_class_id=None,expected_head=0,preview_token=p['preview_token'],actor_id='t',rationale='t',review={'confirmed':True,'positive_example':'核对什么','negative_example':'谁值班'})
        r=approval.approve(self.conn,s['proposal_id'],allowed_scope_ids=[self.gid,self.acct,self.group],actor_id='t');self.assertEqual(r.outcome,'success');return r.detail['class_id']
    def test_view_membership_source_follows_current_class_without_changing_old_view(self):
        cid=self._publish()
        old=views.normalize({'name':'旧浏览','match':{}})
        self.assertEqual(views.members(self.conn,self.scope,old),{1,2})
        self.assertNotIn('membership_source',old)
        follow=views.normalize({'name':'交接跟随','description':'跟随正式分类','match':{'any':['交接']},'membership_source':{'kind':'published_class','class_id':cid}})
        self.assertEqual(follow['membership_source'],{'kind':'published_class','class_id':cid})
        self.assertEqual(views.members(self.conn,self.scope,follow),{1})
        # 规则草稿保留为可切回；跟随读当前发布版本，不覆盖原 match。
        self.assertEqual(follow['match']['any'],['交接'])
        key=view_store.save(self.log,'b','',0,follow)['key']; got=view_store.read(self.log,'b',key); self.assertEqual(got['definition']['membership_source']['class_id'],cid)
        saved=views.preview(self.conn,self.scope,got['definition']); self.assertEqual(saved['total'],1); self.assertIn('跟随已发布分类 v1',saved['groups'][0]['rows'][0]['reason'])
        # 停用后显式报错（不是回退为全库/全部符合旧规则）。
        rp=registry.retire_preview(self.conn,self.scope,account_scope_id=self.acct,group_scope_id=self.group,class_id=cid,expected_head=1)
        sr=registry.submit_retire(self.conn,self.scope,account_scope_id=self.acct,group_scope_id=self.group,class_id=cid,expected_head=1,preview_token=rp['preview_token'],rationale='x')
        approval.approve(self.conn,sr['proposal_id'],allowed_scope_ids=[self.gid,self.acct,self.group],actor_id='t')
        with self.assertRaises(views.ViewError): views.members(self.conn,self.scope,follow)
        # 跟随时不接受额外钥匙/递归指针。
        with self.assertRaises(views.ViewError): views.normalize({'name':'x','match':{},'membership_source':{'kind':'published_class','class_id':cid,'definition':self.defn}})
        with self.assertRaises(Problem): view_store._definition({**follow,'extra':1})
    def test_plan_additions_are_backward_compatible_and_sanitized(self):
        old=parse_search_plan(json.dumps({'intent':'lookup','standalone_query':'查一下','needs':[{'key':'n1','subject':'甲','question':'是什么','sources':['entity']}],'need_web':False}))
        self.assertTrue(old.ok,old.error);self.assertEqual(old.plan.needs[0].class_refs,());self.assertEqual(old.plan.class_catalog_queries,())
        good={'intent':'lookup','standalone_query':'查交接','needs':[{'key':'n1','subject':'甲','question':'是什么','sources':['entity'],'class_refs':[{'class_id':2,'version':3}]}],'need_web':False,'class_catalog_queries':['回滚','发布']}
        p=parse_search_plan(json.dumps(good));self.assertTrue(p.ok,p.error);self.assertEqual(p.plan.needs[0].class_refs[0].class_id,2);self.assertEqual(p.plan.class_catalog_queries,('回滚','发布'))
        # 非法引用只丢辅助字段，不改普通需求；不合法 query 被丢弃并留修复。
        bad=json.loads(json.dumps(good));bad['needs'][0]['class_refs']=[{'class_id':'2','version':3},{'class_id':2,'version':0},{'class_id':2,'version':3}];bad['class_catalog_queries']=['a'*100,7,'回滚']
        r=parse_search_plan(json.dumps(bad));self.assertTrue(r.ok,r.error);self.assertEqual([(x.class_id,x.version) for x in r.plan.needs[0].class_refs],[(2,3)]);self.assertIn('dropped_invalid_class_ref',r.repairs);self.assertIn('dropped_invalid_class_catalog_query',r.repairs);self.assertEqual(r.plan.class_catalog_queries,('回滚',))
        without=json.loads(json.dumps(good)); without['needs'][0]['class_refs']=[]
        self.assertNotEqual(r.plan.needs[0].local_signature(),parse_search_plan(json.dumps(without)).plan.needs[0].local_signature())
        # 无类时提示 schema 不展示新字段；有目录时才展示。
        plain=plan_schema_for_prompt();with_cls=plan_schema_for_prompt(include_classification=True)
        self.assertNotIn('class_catalog_queries',plain['properties']);self.assertNotIn('ClassRef',plain.get('$defs',{}));self.assertIn('class_catalog_queries',with_cls['properties']);self.assertIn('class_refs',with_cls['$defs']['SearchNeed']['properties'])
if __name__=='__main__': unittest.main()