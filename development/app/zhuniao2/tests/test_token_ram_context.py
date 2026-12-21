"""Temporary DB and fake model only; no model/network/service invocation."""
import json
from types import SimpleNamespace
import pytest
from zhuniao import work_context as wc, brain, execution, memory
from zhuniao.context_budget import estimate_request, capacity

class Config(dict):
    __getattr__ = dict.get

def test_archives_atomic_idempotent_and_light(zb_db, monkeypatch):
    messages = [{'role':'system','content':'fixed'}]+[{'role':'user','content':str(i)} for i in range(8)]
    wc.save('a','b',messages)
    one=wc.compress('a','b','light',keep_last=4,expected_revision=1)
    assert wc.compress('a','b','light',keep_last=4,expected_revision=1)['archive_id']==one['archive_id']
    two=wc.compress('a','b','',keep_last=2,expected_revision=2)
    files=list(wc.archive_directory().rglob('*.json'))
    assert len(files)==2 and two['archive_id']!=one['archive_id']
    assert all(m['role']!='system' for path in files for m in json.loads(path.read_text('utf-8'))['snapshot'])
    assert wc.load('a','b')['messages']==[messages[0]]+messages[-2:]
    before=wc.load('a','b')
    with pytest.raises(wc.Conflict):wc.compress('a','b','',keep_last=2,expected_revision=1)
    assert wc.load('a','b')==before
    wc.save('a','b',messages,expected_revision=before['revision'])
    def fail(*a,**k):raise OSError('fake full disk')
    monkeypatch.setattr(wc,'_store_archive',fail)
    with pytest.raises(OSError):wc.compress('a','b','',keep_last=2,expected_revision=4)
    assert wc.load('a','b')['messages']==messages

def test_summary_not_recompressed_and_group_intact(zb_db):
    group=[{'role':'assistant','tool_calls':[{'id':'x','function':{'name':'x','arguments':'{}'}}]}, {'role':'tool','tool_call_id':'x','content':'result'}]
    msgs=[{'role':'user','content':'first'}]+group+[{'role':'user','content':str(i)} for i in range(6)]
    wc.save('x','y',msgs)
    one=wc.compress('x','y','light one',keep_last=4,expected_revision=1)
    two=wc.compress('x','y','light two',keep_last=2,expected_revision=2)
    assert two['messages'][0]['content']==one['messages'][0]['content']
    wc._normalize_messages(two['messages'])
    assert group[0] in wc.read_archive('x','y',one['archive_id'])['messages']

def test_shared_brain_transients_sources_and_nextstep(zb_db,monkeypatch):
    requests=[]
    def model(msgs,**kw):
        requests.append(msgs)
        return {'choices':[{'message':{'content':'answer'}}], 'usage':{'completion_tokens':2}}
    deps=SimpleNamespace(config=Config(llm_temperature=.1,llm_max_tokens=100), chat=model,dispatch=lambda *a,**k:None,
                         compose=lambda text,**kw:[{'role':'system','content':'fixed recall ephemeral'},{'role':'user','content':text}])
    for uid,where,text in [('a','private:a','first'),('b','group:2','second')]:
        ctx=execution.ExecutionContext(actor=uid,where_key=where,grants={},budget=execution.Budget())
        result=brain.think(text,context=ctx,dependencies=deps,next_step_messages=lambda:[{'role':'user','content':'notice','transient':True,'transient_memory':'temporary','source':{'message_id':'1','where_key':'group:3'}}])
        assert result.ok,result.error
    stored=wc.load_shared()['messages']
    assert [m['content'] for m in stored]==['first','answer','second','answer']
    assert stored[0]['source']['where_key']=='private:a'
    assert 'first' in json.dumps(requests[-1]) and 'temporary' in json.dumps(requests[-1])
    assert brain.latest_metrics()['usage_source']=='api'

def test_concurrent_delta_preserves_completed_tools(zb_db):
    first = wc.append_shared([{'role':'user','content':'a'}], [])
    base = first['messages']
    wc.append_shared(base+[{'role':'user','content':'b'}], base)
    group=[{'role':'assistant','tool_calls':[{'id':'done','function':{'name':'action','arguments':'{}'}}]}, {'role':'tool','tool_call_id':'done','content':'already executed'}]
    result=wc.append_shared(base+group, base)
    assert [m.get('content') for m in result['messages']]==['a','b',None,'already executed']
    wc._normalize_messages(result['messages'])
    assert wc.append_shared(base+group, base)==result


def test_budget_sources_images_and_cap():
    cfg=Config(llm_model='m',llm_base_url='https://p',llm_context_model='m',llm_context_endpoint='https://p',llm_context_verified=8000,llm_context_source='verified',llm_context_window=12000,llm_context_manual_model='m',llm_context_manual_endpoint='https://p')
    result=estimate_request([{'role':'system','content':'s'},{'role':'user','content':[{'type':'image_url','image_url':{'url':'data:xxx'}}]}],[{'tool':'x'}],200,cfg)
    assert result['window']==8000 and result['image_tokens']==4096 and result['system_tokens']>0 and result['tools_tokens']>0
    cfg['llm_base_url']='https://other'
    assert capacity(cfg)['source']=='unknown-bounded-fallback'

def test_shared_compress_tool_reloads_complete_group(zb_db):
    from zhuniao.tools import tool_snapshot, call_spec
    from zhuniao.tools import work_context as work_tools
    wc.append_shared([{'role':'user','content':str(i)} for i in range(8)], [])
    calls=0
    def model(messages,**kwargs):
        nonlocal calls
        calls+=1
        if calls==1:
            # Explicitly request a small release at low occupancy; keep_last is now a minimum.
            return {'choices':[{'message':{'tool_calls':[{'id':'compress-test','type':'function','function':{'name':'compress_context','arguments':'{"summary":"", "keep_last":2, "release_tokens":10}'}}]}}]}
        assert not any(m.get('content')=='0' for m in messages)
        return {'choices':[{'message':{'content':'done'}}]}
    ctx=execution.ExecutionContext(actor='actor',where_key='group:1',grants={'compress_context':tool_snapshot()['compress_context']},budget=execution.Budget())
    deps=SimpleNamespace(config=Config(llm_temperature=.1,llm_max_tokens=100),chat=model,dispatch=call_spec,compose=lambda text,**kw:[{'role':'system','content':'fixed'},{'role':'user','content':text}])
    result=brain.think('current',context=ctx,dependencies=deps)
    assert result.ok,result.error
    stored=wc.load_shared()
    assert len(stored['archives'])==1
    assert stored['messages'][-1]['content']=='done'
    wc._normalize_messages(stored['messages'])


def test_summary_in_middle_is_preserved(zb_db):
    summary={'role':'user','content':wc.SUMMARY_HEADER+' old','archive_ref':'old'}
    messages=[{'role':'user','content':'raw'},summary]+[{'role':'user','content':str(i)} for i in range(4)]
    wc.save('middle','s',messages)
    result=wc.compress('middle','s','new',keep_last=2,expected_revision=1)
    assert summary in result['messages']
    assert wc.read_archive('middle','s',result['archive_id'])['messages']==messages[:1]
    assert wc.search_archives('middle','s','raw')['archives'][0]['id']==result['archive_id']


def test_provider_capabilities_mock():
    from zhuniao.context_budget import discover
    cfg=Config(llm_model='mock-m',llm_base_url='https://mock.invalid')
    got=discover(cfg, lambda url: {'data':[{'id':'mock-m','limit':{'context':8192,'output':1000}}]})
    assert got['llm_context_source']=='provider-models'
    budget=estimate_request([],[],4000,dict(cfg,**got))
    assert budget['output_reserve']==1000
    with pytest.raises(ValueError):capacity({'llm_context_window':-1})
    with pytest.raises(ValueError):capacity({'llm_context_window':'1000'})


def test_shared_knowledge_impression_and_summary_readers(zb_db, monkeypatch):
    from zhuniao import corpus, daily_summaries, db
    corpus.teach('shared question', 'shared answer', where_key='private:a')
    assert corpus.answer_for('shared question', where_key='group:b')['answer']=='shared answer'
    memory.add_impression('person', 'shared impression', section=5)
    assert memory.chat_impressions('group:b', who='person')
    monkeypatch.setattr(daily_summaries, 'active', lambda conn: True)
    monkeypatch.setattr(daily_summaries, '_summary_source', lambda conn,row: object())
    captured=[]
    def fake_rows(conn, sql, params=()):
        captured.append(sql)
        return [{'id':1,'content':'shared summary','snapshot':json.dumps([{'id':99,'ts_ms':1}]),'where_key':'private:a'}] if 'FROM daily_summaries' in sql else []
    monkeypatch.setattr(daily_summaries, '_rows', fake_rows)
    with db.ro() as conn:
        found=daily_summaries.candidates(conn, 'group:b', 'shared summary')
    assert found[0]['where_key']=='private:a'
    assert not any('where_key=?' in sql for sql in captured)


def test_shared_recall_keeps_embedding(zb_db,monkeypatch):
    memory.remember('shared fact',where_key='private:a')
    seen=[]
    monkeypatch.setattr(memory,'semantic_scores',lambda query,candidates,**kw:seen.append((query,candidates)) or {})
    assert memory.recall('shared fact',where_key='group:b')
    assert seen and seen[0][1][0]['where_key']=='private:a'
