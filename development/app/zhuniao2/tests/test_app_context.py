"""Actual inbound pipeline with instance storage, transport, clock and real tool loop."""
import asyncio
from uuid import uuid4
from functools import partial
from types import SimpleNamespace as NS
import pytest
from zhuniao.app_context import AppContext, Model
from zhuniao.loop import Loop
from zhuniao import execution
from zhuniao.outbound_gate import OutboundGate, bind_operation
from zhuniao.tools import ToolSpec, call_spec

class Inline:
    def __init__(self, revoke): self.calls=[]; self.revoke=revoke
    async def run(self, fn, *args, **kwargs):
        self.calls.append(fn)
        return fn(*args, **kwargs)
    def snapshot(self): return ()

class Config(dict):
    llm_temperature=0.1
    llm_max_tokens=2400

class Fixture:
    def __init__(self, label):
        self.label=label; self.rows=[]; self.sent=[]; self.requests=[]; self.now=0; self.mode='normal'
        self.cfg=Config(chat_max_rounds=3,webapi_token=label)
        spec=ToolSpec('local', 'instance tool', lambda: self.tool())
        self.context=AppContext(self.cfg, NS(monotonic=lambda:self.now,sleep=self.sleep),
            NS(record_images=lambda *a:self.rows.append(('image',a)),is_muted=lambda *a:self.mode=='mute',add_turn=lambda *a,**k:self.rows.append(('turn',a))),
            NS(plan=self.plan,record_outgoing=self.outgoing),
            NS(run_on_incoming=self.incoming,run_on_command=lambda *a:'command',run_on_outgoing=lambda *a:self.rows.append(('hook',a))),
            NS(parse_decision=lambda t:(1,True) if t=='approve' else None,decide=lambda *a:{'ok':True,'会话':'private:2'},classify=lambda *a,**k:{'档':self.mode},place=lambda *a,**k:{'编号':1}),
            NS(can_speak=lambda w:True,report=lambda text,**k:{'parts':[{'text':p,'delay_ms':1} for p in text.split('|')]},wait=lambda w:0,send=self.send),
            Model(self.cfg,self.request,self.compose,partial(call_spec,audit=lambda name,args,**kw:self.rows.append(('audit',name,kw)))), {'local':spec},Inline,lambda uid:uid=='1')
        self.loop=Loop(self.context);self.gate=OutboundGate('standalone')
    async def sleep(self,n): self.now+=n;await asyncio.sleep(0)
    def tool(self):self.rows.append(('tool',self.label));return {'ok':True,'text':self.label,'emitted':self.mode=='emitted'}
    def compose(self,text,**kwargs):
        self.rows.append(('compose',kwargs['where_key']))
        return [{'role':'system','content':self.label},{'role':'user','content':text}]
    def request(self,messages,**kwargs):
        self.requests.append(messages.copy())
        if self.mode=='reasoning': msg={'reasoning_content':'private reasoning'}
        elif len(self.requests) % 2:msg={'tool_calls':[{'id':uuid4().hex,'function':{'name':'local','arguments':'{}'}}]}
        else:msg={'content':self.label+'|tail'}
        return {'choices':[{'message':msg}],'usage':{'prompt_tokens':1,'completion_tokens':1,'total_tokens':2}}
    def incoming(self,d):
        self.rows.append(('incoming',d['text']))
        if self.mode=='swallow':return None
        return {**d,'text':'rewrite'} if self.mode=='rewrite' else d
    def plan(self,w,u,t,**k):self.rows.append(('message',t));return {'沉默':self.mode=='silent','是不是主人':u=='1','记忆':self.label}
    def outgoing(self,*a):
        if self.mode=='ledger':raise ValueError('ledger failed')
        self.rows.append(('outgoing',a))
    async def send(self,w,t,**k):self.sent.append((w,t));return {'ok':self.mode!='unknown','status':'unknown' if self.mode=='unknown' else 'confirmed'}
    async def handle(self, incoming):
        """Each asyncio.run has its own owner loop, even for a reused fixture."""
        from zhuniao.main_runtime import MainRuntime
        runtime = self.loop.main_runtime = MainRuntime()
        runtime.start(self.gate)
        try:
            await self.loop._handle(incoming)
        finally:
            assert (await runtime.stop(5))["clean"]
    async def run(self,text='hi',uid='1'):
        token=self.gate.new_operation();ctx=self.context.permission(uid,'private:1')
        try:
            with bind_operation(token),execution.bind(ctx):
                await self.handle({'where':'private:1','uid':uid,'text':text,'图片':['image']})
        finally:self.gate.revoke(token)
        return ctx

@pytest.fixture
def app_context_factory(tmp_path):
    from zhuniao import config as config_mod, db as db_mod, paths as paths_mod
    from zhuniao.config import load_config
    from zhuniao.paths import ZbPaths
    fresh = ZbPaths(root=tmp_path / "zb").ensure()
    saved = (paths_mod.PATHS, config_mod._CONFIG, db_mod._DB_OVERRIDE)
    paths_mod.PATHS = fresh
    config_mod.set_config(load_config(zb_paths=fresh).with_overrides(workspace_dir=str(tmp_path / "workspace")))
    db_mod.bind_db(fresh.db_file)
    db_mod.init_schema()
    fixtures=[]
    def make(label):
        f=Fixture(label);fixtures.append(f);return f
    yield make
    for f in fixtures:f.gate.close()
    paths_mod.PATHS, config_mod._CONFIG, db_mod._DB_OVERRIDE = saved

def test_real_pipeline_isolation(app_context_factory,monkeypatch):
    from zhuniao import brain,advisor,qq,memory,plugins,tools,db
    def fail(*a,**k):raise AssertionError('global fallback')
    for module,name in [(brain,'get_config'),(brain,'chat'),(brain,'compose_messages'),(advisor,'plan'),(qq,'client'),(memory,'add_turn'),(plugins,'run_on_incoming'),(tools,'log_call'),(db,'run')]: monkeypatch.setattr(module,name,fail)
    a,b=app_context_factory('a'),app_context_factory('b')
    async def check():
        ca,cb=await asyncio.gather(a.run('ask-a'),b.run('ask-b'))
        for own,other in ((a,b),(b,a)):
            assert ('message','ask-'+own.label) in own.rows
            assert ('message','ask-'+other.label) not in own.rows
            turns=[r[1] for r in own.rows if r[0]=='turn']
            assert len(turns)==1 and turns[0][2]=='ask-'+own.label and turns[0][3].startswith(own.label+'\n')
            outgoing=[r[1][1] for r in own.rows if r[0]=='outgoing']
            assert outgoing==[own.label,'tail']
            audit=[r for r in own.rows if r[0]=='audit']
            assert len(audit)==1 and audit[0][2]['where_key']=='private:1' and audit[0][2]['result']==own.label
        assert ca.budget.calls==cb.budget.calls==2
        assert a.sent==[('private:1','a'),('private:1','tail')]
        assert b.sent==[('private:1','b'),('private:1','tail')]
        assert ('tool','a') in a.rows and ('tool','b') not in a.rows
        assert execution.current() is None
        a.now=400
        ca.budget.check()  # 持续过程没有旧 300 秒截止；取消仍限于自己的预算。
        ca.budget.cancel()
        with pytest.raises(execution.BudgetExceeded):ca.budget.check()
        cb.budget.check();a.gate.close();await b.run()
    asyncio.run(check())

@pytest.mark.parametrize('mode,text,uid,sends,calls',[
    ('swallow','hi','1',0,0),('mute','hi','1',0,0),('normal','/cmd','1',1,0),
    ('silent','hi','1',0,0),('reasoning','hi','1',0,1),('emitted','hi','1',0,2),
    ('unknown','hi','1',1,2),('ledger','hi','1',2,2),('rewrite','hi','1',2,2),
    ('normal','approve','1',3,2),('红线','hi','2',1,0),('大活','hi','2',1,0)])
def test_stage_contract(app_context_factory,mode,text,uid,sends,calls):
    f=app_context_factory('a');f.mode=mode;asyncio.run(f.run(text,uid))
    assert len(f.sent)==sends
    assert len(f.requests)==calls
    if mode=='rewrite':assert ('message','rewrite') in f.rows
    if mode=='ledger':assert '勿重发' in next(r[1][3] for r in f.rows if r[0]=='turn')


@pytest.mark.parametrize("response", [True, {"ok": True}, {"ok": False}, {"ok": True, "status": "unknown"}])
def test_ambiguous_receipt_stops_before_next_part(app_context_factory, response):
    f = app_context_factory("receipt")
    async def send(where, part, **kw):
        f.sent.append(part)
        return response
    f.loop.context.gateway.send = send
    async def run():
        token = f.gate.new_operation()
        try:
            with bind_operation(token):
                return await f.loop.speak("private:1", "first|second")
        finally:
            f.gate.revoke(token)
    got = asyncio.run(run())
    assert got.status == "unknown" and not got
    assert got.submitted_text == f.sent == ["first"]
    assert all(row[0] != "outgoing" for row in f.rows)


def test_context_app_contract(app_context_factory, monkeypatch):
    import httpx
    from zhuniao.service.app import create_app
    from zhuniao import config,plugins
    def fail(*a,**k):raise AssertionError('unexpected global assembly')
    monkeypatch.setattr(config,'get_config',fail)
    monkeypatch.setattr(plugins,'load_all',fail)
    f=app_context_factory('token')
    app=create_app(context=f.context)
    assert app.state.context is f.context
    async def check():
        for startup in app.router.on_startup:
            await startup()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            assert (await client.post('/api/talk',json={'text':'hi'})).status_code==401
            r=await client.post('/api/talk',json={'text':'hi','where':'web:other'},headers={'x-zb-token':'token'})
            assert ('compose','web:other') in f.rows
            assert r.status_code==200 and set(r.json())=={'ok','她说','用了工具','轮数','错误'}
            assert r.json()['轮数']==2 and not f.sent
            assert (await client.get('/api/history',headers={'x-zb-token':'token'})).status_code==404
        for shutdown in app.router.on_shutdown:
            await shutdown()
        assert execution.current() is None
    asyncio.run(check())


def test_cancellation_restores_instance_context(app_context_factory):
    f=app_context_factory('a');g=app_context_factory('b')
    async def cancel(n):raise asyncio.CancelledError()
    f.context.clock.sleep=cancel
    async def check():
        with pytest.raises(asyncio.CancelledError):await f.run()
        assert execution.current() is None
        await g.run()
        assert not f.sent and len(g.sent)==2
    asyncio.run(check())
