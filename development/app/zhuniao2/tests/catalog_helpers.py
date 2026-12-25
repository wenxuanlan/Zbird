"""Inspect the session's actual menu and separate, low-authority directory."""
from zhuniao.tool_catalog import parse_directory


def directory(messages):
    catalogs = [m for m in messages if str(m.get('content')).startswith('【可查的工具目录')]
    if not catalogs:
        return {}
    assert len(catalogs) == 1 and catalogs[0]['role'] == 'user'
    groups = parse_directory(catalogs[0]['content'])
    flat = {name: hint for items in groups.values() for name, hint in items.items()}
    assert len(flat) == sum(map(len, groups.values()))
    return flat


def capabilities(messages, schemas):
    return {s['function']['name'] for s in schemas if s['function']['name'] != 'load_tools'} | directory(messages).keys()


def schemas_by_name(tools):
    return {s['function']['name']: s for s in tools}
