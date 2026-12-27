"""Opt-in rolling memo drafts while the Studio console is running."""
from contextlib import closing
from threading import Event,Thread
import json

from ..core import events
from ..storage import db
from . import memo


class Calendar:
    def __init__(self,cfg,log):
        self.cfg,self.log=cfg,log
        self.stop=Event()
        self.thread=None
        self.warning=''

    def start(self):
        if self.thread is None:
            self.thread=Thread(target=self._run,name='studio-memo',daemon=False)
            self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()

    def _run(self):
        with events.bind(self.log):
            while not self.stop.is_set():
                try:
                    with closing(db.connect(self.cfg.path('paths.world_db'),readonly=True)) as world:
                        groups=world.execute('SELECT ag.account_scope_id,g.scope_id,g.settings_json '
                            'FROM account_groups ag JOIN groups g ON g.scope_id=ag.group_scope_id '
                            "WHERE ag.state='active' AND g.enabled=1").fetchall()
                    for account,room,raw in groups:
                        if self.stop.is_set():break
                        options=json.loads(raw).get('rolling_memo_options',{}).get(str(account),{})
                        if not options.get('automatic'):continue
                        try:
                            memo.tick(self.cfg,account,room,stopping=self.stop.is_set)
                        except Exception:
                            events.emit('滚动备忘','自动草稿未完成，请核对当前草稿和原话。',
                                        account=account,room=room,level='WARNING')
                    self.warning=''
                except Exception:
                    if not self.warning:
                        events.emit('滚动备忘','暂时无法读取自动整理设置。',level='WARNING')
                    self.warning='unavailable'
                self.stop.wait(45)
