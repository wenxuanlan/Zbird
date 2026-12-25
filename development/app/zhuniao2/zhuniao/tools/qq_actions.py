"""Compact main-menu actions. Legacy names stay registered for existing workflows."""
from .. import execution
from . import TOOLS, Param, register_tool

_FAMILIES = {}


def _family(name, description, members):
    # Resolve only these exact built-ins, never a model-provided handler or gateway action.
    specs = {action: TOOLS[legacy] for action, legacy in members.items()}
    params = next(iter(specs.values())).params
    if any(spec.params != params for spec in specs.values()):
        raise ValueError(f'QQ action parameter mismatch: {name}')

    def invoke(action, **kwargs):
        ctx = execution.current()
        target = specs.get(action) if isinstance(action, str) else None
        if target is None:
            return {'ok': False, 'text': '请明确指定 action：' + ' / '.join(specs)}
        if (ctx is None or not ctx.permits(target) or TOOLS.get(target.name) is not target
                or not ctx.permits(combined) or TOOLS.get(name) is not combined):
            return {'ok': False, 'text': '所选动作当前不可用，未执行。'}
        kwargs.pop('where_key', None)
        kwargs.pop('who', None)
        if kwargs.keys() != {p.name for p in params}:
            return {'ok': False, 'text': '请核对动作参数，未执行。'}
        return target.handler(**kwargs)

    register_tool(name, description, invoke,
                  params=(Param('action', 'string', '必选操作，不设默认值', required=True,
                                enum=tuple(specs)), *params),
                  scope='QQ', danger=any(s.danger for s in specs.values()), tags=('qq', '管理'))
    combined = TOOLS[name]
    _FAMILIES[name] = combined, tuple(specs.values())


def project(granted):
    """Called AFTER checks. A narrowed set must not gain an unavailable operation."""
    visible = dict(granted)
    for name, (combined, members) in _FAMILIES.items():
        if granted.get(name) is not combined:
            continue
        if all(granted.get(m.name) is m for m in members):
            for member in members:
                visible.pop(member.name)
        else:
            visible.pop(name)
    return visible


_family('qq_group_todo', '群待办：set 设置，complete 完成，cancel 撤销公开标记。核对消息归群；未知不重试。',
        {'set': 'qq_group_todo_set', 'complete': 'qq_group_todo_complete', 'cancel': 'qq_group_todo_cancel'})
_family('qq_manage_essence', '群精华：set 设置，remove 取消（不可逆）。核对消息归群；未知不重试。',
        {'set': 'qq_essence_set', 'remove': 'qq_essence_remove'})
_family('qq_group_tag', '群分类的资料标签：add 添加，delete 删除。会修改资料，结果未知不重试。',
        {'add': 'qq_add_group_tag', 'delete': 'qq_delete_group_tag'})
