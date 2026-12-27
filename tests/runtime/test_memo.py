import unittest
from dataclasses import replace
from unittest.mock import patch

from runtime_fixture import Fixture,NOW
from wxbot_studio.core.config import deep_merge
from wxbot_studio.runtime import memo
from wxbot_studio.ontology import conversation_memo as store
from wxbot_studio.llm.types import CompletionResult,Usage,ProviderUnavailable
from wxbot_studio.storage import worklog
from wxbot_studio.admin.data_memo import dispatch


class MemoTests(unittest.TestCase):
    def setUp(self):
        self.f=Fixture(self)
        self.f.cfg=replace(self.f.cfg,raw=deep_merge(self.f.cfg.raw,{'context':{'recent_message_count':100}}))
        self.where=dict(account=self.f.target.account,room=self.f.target.room)

    def seed(self,count=115):
        f=self.f
        f.begin()
        for i in range(count):
            f.add('memo-'+str(i), '第'+str(i)+'条原话',when=NOW+i*1000)
        f.clock=NOW+count*1000
        f.poll()

    def prepare(self,**kw):
        f=self.f
        return memo.create_draft(f.cfg,f.world,**self.where,now=f.clock+1000,**kw)

    def apply(self,draft,text='小禾周六签到，改为下午三点。'):
        f=self.f
        return memo.apply_draft(f.cfg,f.world,**self.where,uid=draft['id'],text=text,now=f.clock+2000)

    def test_outside_window_keeps_order_and_does_not_advance_before_apply(self):
        self.seed()
        d=self.prepare(size=5)
        self.assertEqual(d['selected'],5)
        self.assertEqual([s['at'] for s in d['sources']], sorted(s['at'] for s in d['sources']))
        self.assertEqual(store.current(self.f.world,**self.where)[0]['count'],0)
        saved=self.apply(d)
        again=self.prepare(size=5)
        self.assertEqual(again['count'],10)
        self.assertGreater(again['sources'][0]['at'],saved['through'][0])
        latest=self.f.world.execute('SELECT min(ts_ms) FROM (SELECT ts_ms FROM messages WHERE group_scope_id=? ORDER BY ts_ms DESC,rowid DESC LIMIT 100)',(self.f.target.room,)).fetchone()[0]
        self.assertLess(d['through'][0],latest)

    def test_future_replay_and_overlapping_recent_window_reject_memo(self):
        self.seed()
        saved=self.apply(self.prepare())
        args=dict(world=self.f.world,**self.where)
        self.assertIsNone(store.read_for_turn(**args,before_ms=saved['updated_ms'],recent=[]))
        self.assertIsNone(store.read_for_turn(**args,before_ms=saved['updated_ms']+1000,recent=[{'ts_ms':saved['through'][0]}]))
        found=store.read_for_turn(**args,before_ms=saved['updated_ms']+1000,recent=[{'ts_ms':saved['through'][0]+1000}])
        self.assertEqual(found['text'],saved['text'])

    def test_source_change_or_late_insert_invalidates_current_and_draft(self):
        self.seed()
        d=self.prepare()
        self.f.world.execute('UPDATE messages SET content=? WHERE rowid=?',('后来更正',d['through'][1]))
        with self.assertRaises(worklog.Conflict):self.apply(d)
        d=self.prepare();self.apply(d)
        f=self.f
        f.add('late','更早补入',when=NOW)
        f.poll()
        with self.assertRaises(worklog.Conflict):self.prepare()
        self.assertTrue(memo.status(f.cfg,f.world,**self.where)['changed'])

    def test_concurrent_apply_and_cross_room_draft_are_rejected(self):
        self.seed();d=self.prepare();other=self.prepare();self.apply(d)
        self.assertEqual(self.apply(d)['revision'],1)
        with self.assertRaises(worklog.Conflict):self.apply(other)
        with self.assertRaises((ValueError,worklog.Conflict)):
            memo.read_draft(self.f.cfg,self.f.world,self.f.target.account,999,d['id'])

    def test_manual_edit_pause_restore_preserves_sources(self):
        self.seed();saved=self.apply(self.prepare())
        f=self.f
        changed=dispatch(f.cfg,'edit',dict(self.where,basis=store.basis(saved),text='人工更正',enabled=True,confirm=True))
        paused=dispatch(f.cfg,'edit',dict(self.where,basis=changed['basis'],text='人工更正',enabled=False,confirm=True))
        self.assertFalse(paused['value']['enabled'])
        restored=dispatch(f.cfg,'restore',dict(self.where,basis=paused['basis'],revision=1,confirm=True))
        self.assertEqual(restored['value']['text'],saved['text'])
        self.assertEqual(restored['value']['revision'],4)
        self.assertEqual(restored['value']['digest'],saved['digest'])

    def test_model_failure_preserves_old_memo_and_sources(self):
        self.seed();d=self.prepare()
        class Client:
            def complete(self,request):raise ProviderUnavailable('synthetic')
            def close(self):pass
        with self.assertRaises(Exception):
            memo.generate(self.f.cfg,self.f.world,**self.where,uid=d['id'],mode='local',client_factory=lambda _:Client())
        self.assertEqual(store.current(self.f.world,**self.where)[0]['revision'],0)
        self.assertEqual(memo.read_draft(self.f.cfg,self.f.world,**self.where,uid=d['id'])['status'],'failed')

    def test_generation_is_draft_only_with_usage_and_cas_guard(self):
        self.seed();d=self.prepare()
        calls=[]
        class Client:
            def complete(self,request):
                calls.append(request)
                return CompletionResult('小禾周六负责签到。',Usage(prompt_tokens=30,completion_tokens=10,total_tokens=40),request.spec)
            def close(self):pass
        result=memo.generate(self.f.cfg,self.f.world,**self.where,uid=d['id'],mode='local',client_factory=lambda _:Client())
        self.assertEqual(result['status'],'completed')
        self.assertEqual(result['usage']['total_tokens'],40)
        self.assertEqual(store.current(self.f.world,**self.where)[0]['revision'],0)
        self.assertEqual(calls[0].purpose,'memo')
        self.assertFalse(hasattr(calls[0],'tools'))
        self.assertNotIn('wxid_',str(calls[0].messages))
        self.apply(result)

    def test_message_count_below_window_and_manual_note_without_model(self):
        self.seed(8)
        d=self.prepare()
        self.assertEqual(d['selected'],0)
        saved=self.apply(d,'管理员记录的一条约定。')
        self.assertEqual(saved['count'],0)

    def test_settings_and_history_are_bounded_and_other_values_survive(self):
        self.seed();saved=self.apply(self.prepare())
        f=self.f
        memo.save_options(f.world,**self.where,trigger=50,batch=80)
        for n in range(23):
            saved=store.apply(f.world,**self.where,expected=store.basis(saved),draft=saved,text=str(n),now=f.clock+3000+n)
        status=memo.status(f.cfg,f.world,**self.where)
        self.assertEqual(len(saved['history']),20)
        self.assertEqual(status['options'],dict(trigger=50,batch=80))

    def test_rebuild_repairs_changed_source_without_advancing_automatically(self):
        self.seed();saved=self.apply(self.prepare())
        self.f.world.execute('UPDATE messages SET content=? WHERE rowid=?',('原话已更正',saved['through'][1]))
        draft=memo.create_draft(self.f.cfg,self.f.world,**self.where,rebuild=True,now=self.f.clock+1000)
        self.assertEqual(draft['previous'],'')
        self.assertEqual(store.current(self.f.world,**self.where)[0]['revision'],1)
        repaired=self.apply(draft,'核对更正后的备忘。')
        store.verify(self.f.world,self.f.target.room,repaired)

    def test_edit_during_generation_discards_the_late_model_result(self):
        self.seed();d=self.prepare();f=self.f
        class Client:
            def complete(inner,request):
                current,_=store.current(f.world,**self.where)
                store.apply(f.world,**self.where,expected=store.basis(current),draft=current,
                            text='刚刚手动修订',now=f.clock+1000)
                return CompletionResult('旧结果',Usage(total_tokens=8),request.spec)
            def close(inner):pass
        with self.assertRaises(worklog.Conflict):
            memo.generate(f.cfg,f.world,**self.where,uid=d['id'],mode='local',client_factory=lambda _:Client())
        self.assertEqual(store.current(f.world,**self.where)[0]['text'],'刚刚手动修订')

    def test_automatic_threshold_creates_one_draft_until_operator_applies(self):
        self.seed(140);f=self.f
        memo.save_options(f.world,**self.where,trigger=10,batch=12)
        memo.automatic(f.world,**self.where,enabled=True,mode='local')
        calls=[]
        class Client:
            def complete(inner,request):
                calls.append(request)
                return CompletionResult('自动备忘草稿',Usage(total_tokens=12),request.spec)
            def close(inner):pass
        factory=lambda _:Client()
        first=memo.tick(f.cfg,**self.where,now=f.clock+1000,client_factory=factory)
        self.assertEqual(first['status'],'completed')
        self.assertEqual(memo.tick(f.cfg,**self.where,now=f.clock+2000,client_factory=factory)['status'],'awaiting_review')
        self.assertEqual(len(calls),1)
        self.apply(dict(id=first['id']))
        self.assertEqual(memo.tick(f.cfg,**self.where,now=f.clock+3000,client_factory=factory)['status'],'completed')
        self.assertEqual(len(calls),2)
        memo.automatic(f.world,**self.where,enabled=False,mode='local')
        self.assertEqual(memo.tick(f.cfg,**self.where,client_factory=factory)['status'],'disabled')

    def test_automatic_failures_do_not_repeat_model_charges(self):
        self.seed();f=self.f
        memo.save_options(f.world,**self.where,trigger=1,batch=5)
        memo.automatic(f.world,**self.where,enabled=True,mode='local')
        calls=[]
        class Client:
            def complete(inner,request):calls.append(1);raise ProviderUnavailable('synthetic')
            def close(inner):pass
        factory=lambda _:Client()
        with self.assertRaises(Exception):memo.tick(f.cfg,**self.where,now=f.clock+1000,client_factory=factory)
        self.assertEqual(memo.tick(f.cfg,**self.where,now=f.clock+2000,client_factory=factory)['status'],'awaiting_review')
        self.assertEqual(len(calls),1)

    def test_applied_status_is_atomic_with_world_and_does_not_need_a_worklog_write(self):
        self.seed();d=self.prepare();f=self.f
        with patch.object(memo,'_save_draft',side_effect=OSError('auxiliary journal unavailable')) as auxiliary:
            saved=self.apply(d)
        auxiliary.assert_not_called()
        self.assertEqual(memo.read_draft(f.cfg,f.world,**self.where,uid=d['id'])['status'],'draft')
        shown=memo.status(f.cfg,f.world,**self.where)['drafts'][0]
        self.assertEqual((shown['status'],shown['applied_revision']),('applied',1))
        for n in range(23):
            saved=store.apply(f.world,**self.where,expected=store.basis(saved),draft=saved,
                              text='管理员后来编辑'+str(n),now=f.clock+3000+n)
        self.assertEqual(memo.status(f.cfg,f.world,**self.where)['drafts'][0]['status'],'applied')
        repeated=self.apply(d)
        self.assertEqual(repeated['revision'],24)
        self.assertEqual(repeated['text'],'管理员后来编辑22')
        with self.assertRaises(worklog.Conflict):self.apply(d,'改变旧草稿再应用')

    def test_legacy_draft_with_changed_basis_is_shown_for_recheck(self):
        self.seed();d=self.prepare();f=self.f
        value,_=store.current(f.world,**self.where)
        store.apply(f.world,**self.where,expected=store.basis(value),draft=d,
                    text='旧版本已核对内容',now=f.clock+2000)
        self.assertEqual(memo.status(f.cfg,f.world,**self.where)['drafts'][0]['status'],'outdated')


if __name__=='__main__':unittest.main()
