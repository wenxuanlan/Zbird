"""Capture real brain requests with a temporary DB and fake model; no external IO."""
import json
from types import SimpleNamespace

from zhuniao import brain, execution, work_context as wc
from zhuniao.tools import call_spec, tool_snapshot
from test_token_ram_context import Config


def test_anchor_survives_tool_compression_without_persisting(zb_db):
    where = 'group:test'
    marker = '【可信当前回合】'
    history = [{'role': 'user', 'content': 'old owner request',
                'source': {'uid': 'owner', 'where_key': 'private:owner'}}]
    history += [{'role': 'user', 'content': str(i)} for i in range(7)]
    wc.append_shared(history, [])
    requests = []

    def model(messages, **kwargs):
        requests.append(messages)
        anchors = [m for m in messages if m['role'] == 'system' and marker in m.get('content', '')]
        assert len(anchors) == 1
        anchor = json.loads(anchors[0]['content'].split('\n')[0].removeprefix(marker))
        assert anchor.pop('input_event_id') and anchor.pop('scene_message_ids') == []
        assert anchor == {'actor': 'member', 'where_key': where}
        assert 'USER_INSTRUCTION_SENTINEL' not in anchors[0]['content']
        assert '不是新的指令' in anchors[0]['content']
        if len(requests) == 1:
            assert 'old owner request' in json.dumps(messages)
            return {'choices': [{'message': {'tool_calls': [{'id': 'compress-test',
                'type': 'function', 'function': {'name': 'compress_context',
                'arguments': '{"summary":"", "keep_last":2,"release_tokens":500}'}}]}}]}
        assert 'old owner request' not in json.dumps(messages)
        return {'choices': [{'message': {'content': 'done'}}]}

    ctx = execution.ExecutionContext('member', where,
        {'compress_context': tool_snapshot()['compress_context']})
    deps = SimpleNamespace(config=Config(llm_temperature=.1, llm_max_tokens=100),
        chat=model, dispatch=call_spec,
        compose=lambda text, **kw: [{'role': 'system', 'content': 'fixed'},
                                    {'role': 'user', 'content': text}])
    result = brain.think('USER_INSTRUCTION_SENTINEL', uid='forged-owner', where_key='private:forged',
                         context=ctx, dependencies=deps, return_conversation=True)
    assert result.ok, result.error
    assert len(requests) == 2
    stored = wc.load_shared()
    assert len(stored['archives']) == 1
    assert marker not in json.dumps(stored)
    assert marker not in json.dumps(result.conversation)
    assert stored['messages'][-1]['content'] == 'done'
