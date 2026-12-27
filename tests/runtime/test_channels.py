"""Independent input and durable non-sending recovery using only disposable databases."""

from contextlib import closing
from dataclasses import replace
import json
import unittest

from runtime_fixture import Fixture
from wxbot_studio.access import channel_feed
from wxbot_studio.access.tail import Discontinuity, Mark
from wxbot_studio.core.config import deep_merge
from wxbot_studio.runtime import channels, inbox
from wxbot_studio.storage import db, schema_index, worklog, snapshot
from wxbot_studio.search.indexer import set_index_meta


class IndependentChannels(unittest.TestCase):
    def setUp(self):
        self.f=Fixture(self)
        f=self.f
        self.cfg=replace(f.cfg,raw=deep_merge(f.cfg.raw,{"paths":{"index_db":str(f.path.with_name('index.db'))}}))
        with closing(db.connect(self.cfg.path("paths.index_db"))) as index:
            schema_index.init(index)
            set_index_meta(index,vectors_enabled=False)
        self.where=dict(account=f.target.account,room=f.target.room)
        self.control=channels.Controller(self.cfg,None)
        self.addCleanup(self.control.close)

    def start(self,mode="receive",fault="normal",limit=4):
        return channels.configure(self.cfg,**self.where,revision=channels.status(self.cfg,**self.where)["revision"],
            mode=mode,minutes=15,limit=limit,fault=fault,now=self.f.clock)

    def item(self,key="event-1",text="@示例助手 今天是谁签到？",**extra):
        return dict(id=key,sender="wxid_alice",name="小禾",timestamp_ms=self.f.clock,content=text,own=False,**extra)

    def push(self,*items):
        return channels.ingest(self.cfg,**self.where,items=list(items or (self.item(),)))

    def tick(self):
        return self.control.tick(call=self.f.fake,now=self.f.clock)

    def test_receive_needs_no_v3_and_never_calls_model(self):
        self.start()
        self.push(self.item("one","前一句"),self.item("two","@示例助手 后一句"))
        self.tick()
        status=channels.status(self.cfg,**self.where)
        self.assertEqual(status["source"],dict(ready=True,total=2,read=2))
        self.assertEqual(self.f.fake.requests,[])
        self.assertEqual(self.f.rows("runtime_turns"),[])
        rows=self.f.world.execute("SELECT content FROM messages WHERE source_local_id IN ('one','two') ORDER BY rowid").fetchall()
        self.assertEqual([r[0] for r in rows],["前一句","@示例助手 后一句"])
        self.assertEqual(self.push(self.item("one","前一句"))["duplicate"],1)

    def test_rehearsal_runs_normal_planner_reply_and_persists_payload(self):
        self.start("rehearse",limit=2)
        self.push()
        self.tick()
        status=channels.status(self.cfg,**self.where)
        self.assertEqual(status["mode"],"stopped")
        self.assertEqual(status["calls"],2)
        self.assertEqual(status["counts"]["simulated"],1)
        self.assertTrue(status["turns"][0]["reply"])
        self.assertEqual([r["status"] for r in self.f.rows("runtime_receipts")],["simulated"])
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM simulated_peer_receipts").fetchone()[0],1)

    def test_lost_ack_is_recovered_without_a_second_model_or_delivery(self):
        self.start("rehearse",fault="ack_lost")
        self.push()
        self.tick()
        state=channels.status(self.cfg,**self.where)
        row=state["turns"][0]
        self.assertEqual(row["status"],"held")
        recovered=channels.recover(self.cfg,**self.where,turn_id=row["id"],expected_update=row["updated_ms"])
        self.assertEqual(recovered["turns"][0]["status"],"simulated")
        self.assertEqual(len(self.f.fake.requests),2)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM simulated_peer_receipts").fetchone()[0],1)
        with self.assertRaises(inbox.Stale):
            channels.recover(self.cfg,**self.where,turn_id=row["id"],expected_update=row["updated_ms"])

    def test_unknown_receipt_is_not_guessed_and_must_be_abandoned(self):
        self.start("rehearse",fault="timeout")
        self.push()
        self.tick()
        row=channels.status(self.cfg,**self.where)["turns"][0]
        after=channels.recover(self.cfg,**self.where,turn_id=row["id"],expected_update=row["updated_ms"])
        self.assertEqual(after["turns"][0]["status"],"held")
        latest=after["turns"][0]
        closed=channels.recover(self.cfg,**self.where,turn_id=latest["id"],expected_update=latest["updated_ms"],abandon=True)
        self.assertEqual(closed["turns"][0]["status"],"skipped")
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM simulated_peer_receipts").fetchone()[0],0)

    def test_changed_identity_batch_rolls_back_and_source_rewrite_is_rejected(self):
        self.start()
        self.push()
        with self.assertRaises(Discontinuity):
            self.push(self.item("new"),self.item(text="内容变化"))
        self.assertEqual(channels.status(self.cfg,**self.where)["source"]["total"],1)
        path=channel_feed.location(self.cfg)
        source=channel_feed.LocalFeed(path,self.f.target.room,self.f.target.group_key,self.f.target.owner_key)
        head=source.head()
        with closing(db.connect(path)) as conn:
            conn.execute("UPDATE events SET payload='{}' WHERE seq=?",(head.seq,))
        with self.assertRaises(Discontinuity):
            source.page(head,Mark())

    def test_identity_permissions_direction_and_stop_are_enforced(self):
        self.start()
        with self.assertRaises(ValueError):
            self.push(dict(self.item(),own=True))
        with self.assertRaises(inbox.Stale):
            channels.ingest(self.cfg,self.where["account"],999,[self.item()])
        self.start("stopped")
        with self.assertRaises(inbox.Stale):
            self.push()

    def test_restart_does_not_resume_model_calls_but_cursor_is_preserved(self):
        self.start("rehearse")
        self.tick()
        other=channels.Controller(self.cfg,None)
        self.addCleanup(other.close)
        other.tick(call=self.f.fake,now=self.f.clock+300001)
        status=channels.status(self.cfg,**self.where)
        self.assertEqual(status["mode"],"stopped")
        self.assertEqual(status["state"],"interrupted")
        self.assertEqual(self.f.fake.requests,[])

    def test_restart_before_first_tick_does_not_start_an_unclaimed_rehearsal(self):
        self.start('rehearse')
        self.push()
        other=channels.Controller(self.cfg,None)
        self.addCleanup(other.close)
        other.tick(call=self.f.fake,now=self.f.clock)
        state=channels.status(self.cfg,**self.where)
        self.assertEqual(state['state'],'interrupted')
        self.assertEqual(state['source']['read'],0)
        self.assertEqual(self.f.fake.requests,[])
        self.start('rehearse')
        other.tick(call=self.f.fake,now=self.f.clock)
        self.assertEqual(channels.status(self.cfg,**self.where)['counts']['simulated'],1)

    def test_stop_or_revoke_before_model_reservation_prevents_a_new_request(self):
        from contextlib import contextmanager
        from types import SimpleNamespace
        from unittest.mock import patch
        atomic=inbox.atomic
        for change in ('stop','revoke'):
            with self.subTest(change=change):
                self.start('rehearse')
                self.tick()
                armed=False
                @contextmanager
                def race(world):
                    nonlocal armed
                    if armed:
                        armed=False
                        if change=='stop':
                            self.start('stopped')
                        else:
                            self.f.world.execute('UPDATE accounts SET enabled=0 WHERE scope_id=?',(self.where['account'],))
                    with atomic(world):
                        yield
                def request(target,deps,**kw):
                    nonlocal armed
                    armed=True
                    return deps.call(SimpleNamespace(purpose='router',spec=None))
                with self.f.open() as world:
                    current=dict(world.execute('SELECT * FROM channel_sessions WHERE group_scope_id=?',(self.where['room'],)).fetchone())
                    with patch.object(inbox,'atomic',race),patch.object(channels.worker,'run_next',request):
                        with self.assertRaises(inbox.Stale):
                            self.control._answer(world,None,self.f.target,current,lambda:self.f.clock,self.f.fake)
                self.f.world.execute('UPDATE accounts SET enabled=1 WHERE scope_id=?',(self.where['account'],))
                self.assertEqual(channels.status(self.cfg,**self.where)['calls'],0)
                self.assertEqual(self.f.fake.requests,[])

    def test_backup_captures_independent_input(self):
        self.start()
        self.push()
        result=snapshot.create(self.f.path.parent)
        checked=snapshot.verify(result["backup"])
        self.assertIn("incoming.db",checked["rows"])
        self.assertEqual(checked["rows"]["incoming.db"]["events"],1)

    def test_partial_delivery_continues_only_unattempted_parts_after_receipt_review(self):
        self.cfg=replace(self.cfg,raw=deep_merge(self.cfg.raw,{"reply":{"max_chars":12,"max_segments":6}}))
        self.control.cfg=self.cfg
        self.f.fake.reply_text="第一段已经准备好。第二段也已经准备好。第三段用于核对不会重发。"
        self.start("rehearse",fault="ack_lost")
        self.push()
        self.tick()
        before=channels.status(self.cfg,**self.where)["turns"][0]
        with self.assertRaises(inbox.Stale):
            channels.recover(self.cfg,**self.where,turn_id=before["id"],expected_update=before["updated_ms"],resume=True,now=self.f.clock)
        proof=channels.recover(self.cfg,**self.where,turn_id=before["id"],expected_update=before["updated_ms"],now=self.f.clock)["turns"][0]
        self.assertEqual(proof["status"],"held")
        first=self.f.rows("runtime_receipts")[0]["delivery_key"]
        complete=channels.recover(self.cfg,**self.where,turn_id=proof["id"],expected_update=proof["updated_ms"],resume=True,now=self.f.clock)["turns"][0]
        self.assertEqual(complete["status"],"simulated")
        receipts=self.f.rows("runtime_receipts")
        self.assertGreater(len(receipts),1)
        self.assertEqual(receipts[0]["delivery_key"],first)
        self.assertEqual(len(self.f.fake.requests),2)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM simulated_peer_receipts").fetchone()[0],len(receipts))

    def test_manual_stop_keeps_call_count_and_rebind_retains_checked_cursor(self):
        self.start("rehearse")
        self.push()
        self.tick()
        stopped=self.start("stopped")
        self.assertEqual(stopped["calls"],2)
        self.f.world.execute("UPDATE accounts SET display_name='新称呼' WHERE scope_id=?",(self.where["account"],))
        changed=channels.status(self.cfg,**self.where)
        self.assertEqual(changed["state"],"binding_changed")
        rebound=channels.rebind(self.cfg,**self.where,revision=changed["revision"],now=self.f.clock)
        self.assertEqual(rebound["source"]["read"],1)
        self.assertEqual(rebound["calls"],2)
        self.assertEqual(rebound["state"],"stopped")
        self.start()
        self.push(self.item("after-rebind","新事件继续接收"))
        self.tick()
        self.assertEqual(channels.status(self.cfg,**self.where)["source"]["read"],2)

    def test_custom_feed_path_cannot_silently_escape_the_backup_bundle(self):
        wrong=replace(self.cfg,raw=deep_merge(self.cfg.raw,{"paths":{"incoming_db":str(self.f.path.with_name('external.db'))}}))
        with self.assertRaises(ValueError):
            channel_feed.location(wrong)

    def test_changed_group_binding_stops_only_that_group_without_starving_others(self):
        world=self.f.world
        now="2026-12-20T00:00:00Z"
        other=world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','other-room',?)",(now,)).lastrowid
        world.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,'另一个群',1,?,?)",(other,'other-room',now,now))
        world.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)",(self.where['account'],other,now))
        self.start()
        channels.configure(self.cfg,self.where['account'],other,0,mode='receive',now=self.f.clock)
        self.tick()
        self.push(self.item('old-room'))
        channels.ingest(self.cfg,self.where['account'],other,[self.item('other-room','仍可接收')])
        world.execute("UPDATE account_groups SET version=version+1 WHERE group_scope_id=?",(self.where['room'],))
        self.assertEqual(self.tick(),1)
        stale=world.execute("SELECT mode FROM channel_sessions WHERE group_scope_id=?",(self.where['room'],)).fetchone()[0]
        self.assertEqual(stale,'stopped')
        self.assertEqual(channels.status(self.cfg,**self.where)['source']['read'],0)
        self.assertEqual(channels.status(self.cfg,self.where['account'],other)['source']['read'],1)

    def test_old_generation_cannot_stop_a_newly_started_session(self):
        self.start('rehearse')
        self.push()
        def change_session(request):
            self.start('stopped')
            self.start('receive')
            return self.f.fake(request)
        self.control.tick(call=change_session,now=self.f.clock)
        self.assertEqual(channels.status(self.cfg,**self.where)['mode'],'receive')
        self.assertEqual(self.f.rows('runtime_receipts'),[])
        self.push(self.item('after-restart','继续归档'))
        self.tick()
        self.assertEqual(channels.status(self.cfg,**self.where)['source']['read'],2)

    def test_mode_change_during_source_read_cannot_enqueue_a_stale_reply(self):
        from unittest.mock import patch
        page=channel_feed.LocalFeed.page
        for mode in ('stopped','receive'):
            with self.subTest(mode=mode):
                before=channels.status(self.cfg,**self.where)['source']['read']
                self.start('rehearse')
                self.push(self.item('during-read-'+mode))
                def change_mode(feed,*args,**kw):
                    result=page(feed,*args,**kw)
                    self.start(mode)
                    return result
                with patch.object(channel_feed.LocalFeed,'page',change_mode):
                    self.tick()
                state=channels.status(self.cfg,**self.where)
                self.assertEqual(state['mode'],mode)
                self.assertEqual(state['source']['read'],before)
                self.assertEqual(self.f.rows('runtime_turns'),[])
                self.assertEqual(self.f.fake.requests,[])
                self.start('receive')
                self.tick()
                self.assertEqual(channels.status(self.cfg,**self.where)['source']['read'],before+1)
                self.assertEqual(self.f.rows('runtime_turns'),[])

    def test_missing_feed_identity_is_a_stopped_source_not_an_unhandled_error(self):
        self.start()
        path=channel_feed.location(self.cfg)
        feed=channel_feed.LocalFeed(path,self.f.target.room,self.f.target.group_key,self.f.target.owner_key)
        with closing(db.connect(path)) as conn:
            conn.execute('DELETE FROM feed_identity')
        with self.assertRaises(Discontinuity):
            feed.head()
        self.tick()
        state=channels.status(self.cfg,**self.where)
        self.assertFalse(state['source']['ready'])
        self.assertEqual(state['mode'],'stopped')

    def test_restored_feed_and_world_continue_the_same_checked_cursor(self):
        from pathlib import Path
        self.start()
        self.push(self.item("before"))
        self.tick()
        result=snapshot.create(self.f.path.parent)
        restored=snapshot.verify(result["backup"],restore=True)
        folder=Path(restored["restored"])
        cfg=replace(self.cfg,raw=deep_merge(self.cfg.raw,{"paths":{"world_db":str(folder/"world.db")}}))
        old=channels.status(cfg,**self.where)
        channels.configure(cfg,**self.where,revision=old["revision"],mode="receive",now=self.f.clock)
        channels.ingest(cfg,**self.where,items=[self.item("after","恢复后的新发言")])
        control=channels.Controller(cfg,None)
        self.addCleanup(control.close)
        control.tick(now=self.f.clock)
        final=channels.status(cfg,**self.where)
        self.assertEqual(final["source"],dict(ready=True,total=2,read=2))
        with closing(db.connect(folder/"world.db",readonly=True)) as world:
            self.assertEqual(world.execute("SELECT count(*) FROM messages WHERE source_local_id IN ('before','after')").fetchone()[0],2)


if __name__=="__main__":
    unittest.main()
