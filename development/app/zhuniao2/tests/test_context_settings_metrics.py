"""Temp config and fake model only; no live settings/model/service writes."""
from types import SimpleNamespace
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from zhuniao import brain, config, context_budget, execution, persona, work_grants
from zhuniao.service.work_scene_api import router


def test_window_expected_route_and_endpoint_isolation(zb_db, monkeypatch):
    import hashlib
    import json
    monkeypatch.setenv('ZB_LLM_MODEL', '模型-A')
    monkeypatch.setenv('ZB_LLM_BASE_URL', 'https://one.invalid/v1/')
    monkeypatch.setattr(persona, 'master_uid', lambda: 'test-owner')
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    path = '/api/zb/work-scene/context-window'
    first = context_budget.current_capacity()
    route = first['route_id']
    canonical = json.dumps(['https://one.invalid/v1', '模型-A'], ensure_ascii=False, separators=(',', ':'))
    assert route == hashlib.sha256(canonical.encode()).hexdigest()
    assert 'one.invalid' not in str(first)
    monkeypatch.setenv('ZB_LLM_BASE_URL', 'https://one.invalid/v1')
    assert context_budget.current_capacity()['route_id'] == route
    write = {'window': 6789, 'expected_route': route}
    got = client.post(path, json=write)
    assert got.status_code == 200 and got.json()['route_id'] == route
    assert got.json()['manual_window'] == 6789 and 'one.invalid' not in got.text
    for endpoint, model in [('https://two.invalid/v1', '模型-A'), ('https://one.invalid/v1', '模型-B')]:
        monkeypatch.setenv('ZB_LLM_BASE_URL', endpoint)
        monkeypatch.setenv('ZB_LLM_MODEL', model)
        assert context_budget.current_capacity()['route_id'] != route
        rejected = client.post(path, json={**write, 'window': 0})
        assert rejected.status_code == 409 and '.invalid' not in rejected.text
        assert config.get_config().get('llm_context_window') == 6789
        assert context_budget.current_capacity()['manual_window'] == 0


def test_window_persist_reload_and_permission_readback(zb_db, monkeypatch):
    monkeypatch.setenv('ZB_LLM_MODEL', 'fake-model')
    monkeypatch.setenv('ZB_LLM_BASE_URL', 'https://fake.invalid/v1')
    monkeypatch.setattr(persona, 'master_uid', lambda: 'test-owner')
    monkeypatch.setattr(work_grants, '_SELECTED', work_grants.Selection())
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    config.patch_config(dict(llm_context_verified=8000, llm_context_model='fake-model',
                             llm_context_endpoint='https://fake.invalid/v1'))
    got = client.post('/api/zb/work-scene/context-window', json={'window': 12000})
    assert got.status_code == 200
    assert got.json()['manual_window'] == 12000 and got.json()['window'] == 8000
    config.set_config(config.load_config())
    assert context_budget.current_capacity()['manual_window'] == 12000
    assert context_budget.current_capacity()['window'] == 8000
    assert client.post('/api/zb/work-scene/context-window', json={'window': 0}).json()['manual_window'] == 0
    monkeypatch.setenv('ZB_LLM_MODEL', 'another-model')
    assert context_budget.current_capacity()['manual_window'] == 0
    post = client.post('/api/zb/work-scene/permissions', json={'mode':'danger-full-access'})
    get = client.get('/api/zb/work-scene/permissions')
    assert post.status_code == 405
    assert get.status_code == 200
    assert get.json()['mode'] == 'read-only'
    assert not get.json().get('all_tools_open')
    assert get.json()['command_backend'] == 'current-windows-account'
    assert get.json()['file_boundary'] == 'controlled-workspace-tools'
    assert get.json()['os_sandbox'] is False
    assert get.json()['restart_mode'] == 'read-only'
    generation = get.json()['generation']
    config.set_config(config.load_config())
    monkeypatch.setattr(work_grants, '_SELECTED', None)  # New process policy initialization.
    restored = client.get('/api/zb/work-scene/permissions').json()
    assert restored['mode'] == 'read-only'
    assert restored['generation'] != generation


@pytest.mark.parametrize('usage,cached,ratio', [
    ({'prompt_tokens':100,'completion_tokens':4,'prompt_tokens_details':{'cached_tokens':25}},25,.25),
    ({'prompt_tokens':100,'completion_tokens':4,'prompt_cache_hit_tokens':0},0,0),
    ({'prompt_tokens':0,'completion_tokens':4,'prompt_cache_hit_tokens':0},0,None),
    ({'prompt_tokens':100,'completion_tokens':4},None,None),
    ({'prompt_tokens':100,'completion_tokens':4,'prompt_cache_hit_tokens':True},None,None),
])
def test_metrics_usage_and_stale_reset(zb_db, usage, cached, ratio):
    class Config(dict):
        __getattr__ = dict.get
    brain._LATEST_METRICS.update(model_request_tok_s=999, cache_hit_ratio=1)
    def model(*args, **kwargs):
        assert 'model_request_tok_s' not in brain.latest_metrics()
        assert 'cache_hit_ratio' not in brain.latest_metrics()
        return {'choices':[{'message':{'content':'done'}}], 'usage':usage}
    deps=SimpleNamespace(config=Config(llm_temperature=.1,llm_max_tokens=100), chat=model,
                         dispatch=lambda *a,**k:None, compose=lambda text,**kw:[{'role':'user','content':text}])
    result=brain.think('test', context=execution.ExecutionContext('test','private:test',{}), dependencies=deps)
    assert result.ok, result.error
    metrics=brain.latest_metrics()
    assert metrics['cached_input_tokens_actual'] == cached
    assert metrics['cache_hit_ratio'] == ratio
    assert metrics['output_tokens_actual'] == 4
    assert metrics['model_request_tok_s'] is None or metrics['model_request_tok_s'] >= 0
    assert metrics['input_estimate'] != 100


@pytest.mark.parametrize('second_usage,expected', [({'prompt_tokens':20,'prompt_cache_hit_tokens':5},15), ({'prompt_tokens':20},None)])
def test_multiple_requests_cache_and_newer_sample(zb_db, second_usage, expected):
    class Config(dict):
        __getattr__ = dict.get
    responses=iter([
        {'choices':[{'message':{'tool_calls':[{'id':'fake','function':{'name':'ungranted','arguments':'{}'}}]}}],
         'usage':{'prompt_tokens':30,'prompt_cache_hit_tokens':10}},
        {'choices':[{'message':{'content':'done'}}], 'usage':second_usage}])
    deps=SimpleNamespace(config=Config(llm_temperature=.1,llm_max_tokens=100), chat=lambda *a,**k:next(responses),
                         dispatch=lambda *a,**k:None, compose=lambda text,**kw:[{'role':'user','content':text}])
    result=brain.think('test', context=execution.ExecutionContext('test','private:test',{}), dependencies=deps)
    assert result.ok, result.error
    assert result.context_metrics['cached_input_tokens_actual'] == expected
    assert result.context_metrics['cache_hit_ratio'] == (.3 if expected is not None else None)
    deps.chat=lambda *a,**k:'plain result without usage'
    result=brain.think('test', context=execution.ExecutionContext('test','private:test',{}), dependencies=deps)
    assert result.context_metrics['cached_input_tokens_actual'] is None
    def newer(*a,**k):
        brain._LATEST_METRICS.clear()
        brain._LATEST_METRICS.update(run_id='newer', running=True)
        return {'choices':[{'message':{'content':'old completed'}}]}
    deps.chat=newer
    brain.think('test', context=execution.ExecutionContext('test','private:test',{}), dependencies=deps)
    assert brain.latest_metrics() == {'run_id':'newer', 'running':True}


@pytest.mark.parametrize('missing', [None, 'first', 'second', 'input', 'output', 'failed'])
def test_live_metrics_and_incomplete_usage(zb_db, monkeypatch, missing):
    from itertools import count
    ticks = count()
    monkeypatch.setattr(brain, 'time', SimpleNamespace(monotonic=lambda: next(ticks) / 10))
    class Config(dict):
        __getattr__ = dict.get
    full = {'prompt_tokens': 100, 'completion_tokens': 4, 'prompt_cache_hit_tokens': 25}
    snapshots = []
    calls = 0
    def model(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            live = brain.latest_metrics()
            assert live['running'] is True and live['input_estimate'] > 0
            assert live['output_reserve'] > 0
            assert live['output_tokens_actual'] == (None if missing == 'first' else 4)
            assert live['cached_input_tokens_actual'] == (None if missing == 'first' else 25)
            if missing != 'first':
                assert live['model_request_tok_s'] > 0 and live['round_tok_s'] > 0
            if missing == 'failed':
                raise brain.LLMError('fake failure', stage='request')
        usage = dict(full)
        if missing == ('first' if calls == 1 else 'second'):
            usage = {}
        if calls == 2 and missing in ('input', 'output'):
            usage.pop('prompt_tokens' if missing == 'input' else 'completion_tokens')
        message = {'tool_calls': [{'id':'fake','function':{'name':'ungranted','arguments':'{}'}}]} if calls == 1 else {'content':'done'}
        return {'choices': [{'message': message}], 'usage': usage}
    deps = SimpleNamespace(config=Config(llm_temperature=.1,llm_max_tokens=100), chat=model,
                           dispatch=lambda *a,**k:None, compose=lambda text,**kw:[{'role':'user','content':text}])
    result = brain.think('test', context=execution.ExecutionContext('test','private:test',{}),
                         dependencies=deps, metrics_callback=snapshots.append)
    assert result.ok == (missing != 'failed'), result.error
    metrics = brain.latest_metrics()
    assert metrics['running'] is False
    assert metrics['output_tokens_actual'] == (8 if missing in (None, 'input') else None)
    assert metrics['input_tokens_actual'] == (200 if missing in (None, 'output') else None)
    assert metrics['cached_input_tokens_actual'] == (50 if missing in (None, 'output') else None)
    assert metrics['cache_hit_ratio'] == (.25 if missing in (None, 'output') else None)
    assert snapshots[-1] == metrics
    assert any(s.get('output_tokens_actual') == 4 and s['running'] for s in snapshots) == (missing != 'first')
