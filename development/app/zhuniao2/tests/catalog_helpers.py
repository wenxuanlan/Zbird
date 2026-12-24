"""Inspect the session's actual menu and separate, low-authority directory."""
import json


def directory(messages):
    catalogs = [m for m in messages if str(m.get('content')).startswith('【可查的工具目录')]
    if not catalogs:
        return {}
    assert len(catalogs) == 1 and catalogs[0]['role'] == 'user'
    return json.loads(catalogs[0]['content'].split('\n', 1)[1])


def capabilities(messages, schemas):
    return {s['function']['name'] for s in schemas if s['function']['name'] != 'load_tools'} | directory(messages).keys()


def schemas_by_name(tools):
    return {s['function']['name']: s for s in tools}
