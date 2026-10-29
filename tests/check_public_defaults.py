"""Offline public-default checks: stdlib only; never import/start the application.
Run: python -I -B tests/check_public_defaults.py
Selected AST definitions execute with synthetic collaborators, no files/DB/network.
"""
import ast
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / 'app/zhuniao2/zhuniao'


def tree(relative):
    return ast.parse((ROOT / relative).read_text(encoding='utf-8'))


def definitions(relative, names, namespace):
    source = tree(relative)
    nodes = [node for node in source.body if getattr(node, 'name', None) in names]
    assert len(nodes) == len(names)
    for node in nodes:
        node.decorator_list = []
    exec(compile(ast.Module(body=nodes, type_ignores=[]), relative, 'exec'), namespace)
    return namespace


def check():
    config_path = 'app/zhuniao2/zhuniao/config.py'
    config = tree(config_path)
    assignment = next(n for n in config.body if isinstance(n, ast.AnnAssign) and n.target.id == 'DEFAULTS')
    synthetic_root = ROOT / 'synthetic-root-not-created'
    namespace = {'get_paths': lambda: SimpleNamespace(root=synthetic_root)}
    defaults = eval(compile(ast.Expression(assignment.value), config_path, 'eval'), namespace)
    assert defaults['master_id'] == '' and defaults['master_name'] == '管理员'
    assert defaults['bot_name'] == '竹鸟' and defaults['qq_enabled'] is False
    assert defaults['workspace_dir'] == defaults['dsh_workspace'] == str(synthetic_root / 'workspace')

    persona_path = 'app/zhuniao2/zhuniao/persona.py'
    ns = definitions(persona_path, {'is_master'}, {'master_uid': lambda: ''})
    assert all(not ns['is_master'](v) for v in ('', ' ', '20001', None))
    ns['master_uid'] = lambda: '20001'
    assert ns['is_master']('20001') and not ns['is_master']('20002')
    literals = {}
    for node in tree(persona_path).body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id in {'DEFAULT_PERSONA', 'DEFAULT_RULES', 'MASTER_ANCHOR', 'INJECTION_GUARD', 'HARD_CONSTRAINTS'}:
                literals[node.targets[0].id] = ast.literal_eval(node.value)
    assert len(literals) == 5
    for heading in ('人格', '行为风格', '回复风格', '备用风格'):
        assert '## ' + heading in literals['DEFAULT_PERSONA']
    assert '服务端认证身份' in literals['HARD_CONSTRAINTS']

    # First registration is validated without importing plugins or touching a DB.
    import re
    import unicodedata
    state = {'uid': '', 'name': '管理员', 'registered': False, 'token': 'synthetic-token'}
    persona = SimpleNamespace(master_uid=lambda: state['uid'], master_name=lambda: state['name'])
    def set_master(uid, name):
        state.update(uid=uid, name=name, registered=True)
    people = SimpleNamespace(master=lambda: state['registered'], set_master=set_master)
    def get_config():
        return {'webapi_token': state['token'], 'bot_name': '竹鸟'}
    setup_ns = definitions('plugins/org.zhuniao.initial-setup/main.py', {'InitialSetup'},
                           dict(re=re, unicodedata=unicodedata, persona=persona, people=people, get_config=get_config))
    setup = setup_ns['InitialSetup']()
    assert setup.get_settings()['owner']['uid'] == ''
    body = {'uid': '20001', 'name': '测试管理员', 'expected_uid': '', 'confirm': True}
    for override in ({'uid': ''}, {'confirm': False}, {'expected_uid': '20002'}):
        try:
            setup.save_settings(body | override)
        except ValueError:
            pass
        else:
            raise AssertionError('invalid setup accepted')
    state['token'] = ''
    try:
        setup.save_settings(body)
    except ValueError:
        pass
    else:
        raise AssertionError('anonymous setup accepted')
    state['token'] = 'synthetic-token'
    assert setup.save_settings(body)['owner']['registered'] is True

    # Exercise both route guards; any downstream call fails the check.
    class HTTPException(Exception):
        def __init__(self, status_code, detail):
            self.status_code, self.detail = status_code, detail
    def forbidden(*args, **kwargs):
        raise AssertionError('downstream call before registration')
    routes = definitions('app/zhuniao2/zhuniao/service/zb.py', {'plan', 'think'}, {
        'Any': object, 'Body': lambda value: value, 'HTTPException': HTTPException,
        'persona': SimpleNamespace(master_uid=lambda: ''), 'grouped_plan': forbidden,
        'brain': SimpleNamespace(think=forbidden), '_ok': forbidden,
    })
    for name in ('plan', 'think'):
        for body in ({'说': '合成测试'}, {'说': '合成测试', '在哪': 'private:20001'}):
            try:
                routes[name](body)
            except HTTPException as error:
                assert error.status_code == 409
                assert error.detail == '请先完成初次指引，登记管理员'
            else:
                raise AssertionError('unregistered route accepted')
    tools = (ROOT / 'app/web/src/pages/Tools.tsx').read_text(encoding='utf-8')
    assert '路径,{ 说: 试话 }' in tools
    assert 'is_master=persona.is_master(uid)' in (BACKEND / 'service/zb.py').read_text(encoding='utf-8')
    assert not synthetic_root.exists(), 'check must not create runtime directories'
    print('public defaults: offline synthetic checks passed')


if __name__ == '__main__':
    check()
