"""网易云只读观察：本机客户端当前歌曲/歌词，以及公开评论。"""
from __future__ import annotations

import json
import re
import time
from urllib.parse import urlsplit

import httpx

from .. import execution
from . import TOOLS, Param, register

# 固定表达式；不接受调用者提供的 JavaScript，不派发播放/账号动作。
_NOW = """(() => {
  if (!window.__ww) {
    webpackJsonp.push([[-991337], {991337: function(m, e, require) {
      window.__ww = require;
    }}, [[991337]]]);
  }
  const req = window.__ww;
  if (!req) throw new Error('unsupported client');
  for (const mod of Object.values(req.c || {})) {
    for (const core of Object.values(mod.exports || {})) {
      if (!core || typeof core.getStore !== 'function' || typeof core.getDispatch !== 'function') continue;
      const p = core.getStore().playing || {};
      const cur = p.curPlaying || {};
      const tr = cur.track || p.curTrack || {};
      return {songId: String(cur.resourceId || tr.id || p.resourceTrackId || ''),
        title: tr.name || p.resourceName || '',
        artist: (tr.artists || p.resourceArtists || []).map(a => a.name).join('/'),
        playing: p.playingState === 2, currentLine: String(p.playingLyric || '')};
    }
  }
  throw new Error('unsupported client');
})()"""


def _get_json(url: str):
    # 固定目标、禁环境代理/重定向；限制解压后的响应，避免无限读。
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=6) as client:
        with client.stream('GET', url, headers={
            'User-Agent': 'Mozilla/5.0', 'Referer': 'https://music.163.com/',
        }) as response:
            if response.status_code != 200:
                raise ValueError('HTTP response rejected')
            body = bytearray()
            for part in response.iter_bytes(chunk_size=65536):
                context = execution.current()
                if context is not None:
                    context.budget.check()
                body.extend(part)
                if len(body) > 1024 * 1024:
                    raise ValueError('response too large')
            return json.loads(body)


def _now():
    from websockets.sync.client import connect

    pages = _get_json('http://127.0.0.1:9222/json')
    if not isinstance(pages, list):
        raise ValueError('unsupported targets')
    target = None
    for page in pages:
        if not isinstance(page, dict) or page.get('type') != 'page':
            continue
        url = urlsplit(str(page.get('url', '')))
        if url.scheme == 'https' and url.hostname == 'music.163.com' and not url.username and not url.password and url.port in (None, 443):
            target = page
            break
    if target is None:
        raise ValueError('no music target')
    ws = urlsplit(str(target.get('webSocketDebuggerUrl', '')))
    if (ws.scheme != 'ws' or ws.hostname not in ('127.0.0.1', 'localhost') or ws.port != 9222
            or ws.username is not None or ws.password is not None or ws.query or ws.fragment
            or not re.fullmatch(r'/devtools/page/[A-Za-z0-9_-]+', ws.path)):
        raise ValueError('unsafe debugger target')
    # sync.connect 不跟随重定向；固定实际连接IP，不依赖localhost解析。
    with connect('ws://127.0.0.1:9222' + ws.path, proxy=None, open_timeout=6,
                 close_timeout=1, max_size=1024 * 1024) as socket:
        socket.send(json.dumps({'id': 1, 'method': 'Runtime.evaluate', 'params': {
            'expression': _NOW, 'returnByValue': True, 'awaitPromise': True}}))
        deadline = time.monotonic() + 8
        while True:
            reply = json.loads(socket.recv(timeout=max(0, deadline - time.monotonic())))
            if reply.get('id') != 1:
                if time.monotonic() >= deadline:
                    raise TimeoutError('CDP timeout')
                continue
            result = reply.get('result', {})
            if 'error' in reply or 'exceptionDetails' in result:
                raise ValueError('unsupported client response')
            value = result.get('result', {}).get('value')
            if not isinstance(value, dict) or not isinstance(value.get('title'), str) or not value['title']:
                raise ValueError('no current track')
            if not all(isinstance(value.get(k), str) for k in ('songId', 'artist', 'currentLine')) or type(value.get('playing')) is not bool:
                raise ValueError('unsupported playing state')
            return value


@register('ncm_now', '查看本机网易云当前歌曲及正在唱的歌词；需客户端已开启本地9222调试端口。仅主人可用，不控制播放。',
          scope='音乐', danger=True)
def ncm_now():
    context = execution.current()
    if context is None or not context.permits(TOOLS['ncm_now']):
        return {'ok': False, 'text': '没有本机音乐观察授权。', 'error_code': 'execution_capability_denied'}
    try:
        context.budget.check()
        value = _now()
    except execution.BudgetExceeded:
        raise
    except Exception:
        return {'ok': False, 'text': '读不到网易云当前歌曲：客户端未开放本地9222、没有当前歌曲或客户端接口不兼容。', 'error_code': 'ncm_unavailable'}
    return {'ok': True, 'text': f"《{value['title']}》 - {value['artist']}（{'播放中' if value['playing'] else '暂停中'}）\n歌曲编号：{value['songId']}\n当前歌词：{value['currentLine'] or '未知（客户端未提供）'}",
            'payload': value}


@register('ncm_comments', '读取网易云歌曲公开热评及最新评论；songId可取ncm_now返回的歌曲编号。',
          [Param('songId', 'string', '数字歌曲编号', required=True), Param('limit', 'int', '各取几条，1~20', default=5)], scope='上网')
def ncm_comments(songId: str, limit: int = 5):
    if not isinstance(songId, str) or not re.fullmatch(r'[0-9]{1,20}', songId) or type(limit) is not int or not 1 <= limit <= 20:
        return {'ok': False, 'text': '歌曲编号必须为数字，条数必须为1~20的整数。'}
    try:
        data = _get_json(f'https://music.163.com/api/v1/resource/comments/R_SO_4_{songId}?limit={limit}&offset=0')
        if not isinstance(data, dict) or data.get('code') != 200 or type(data.get('total')) is not int:
            raise ValueError('API rejected request')
        lines = [f"这首歌共 {data['total']} 条评论"]
        for key, title in (('hotComments', '热评'), ('comments', '最新')):
            entries = data.get(key)
            if not isinstance(entries, list):
                raise ValueError('unsupported comments')
            lines.append(f'【{title}】')
            for item in entries[:limit]:
                if not isinstance(item.get('content'), str) or not isinstance(item.get('user'), dict):
                    raise ValueError('unsupported comment')
                lines.append(f"{item['user'].get('nickname', '')}（{item.get('likedCount', 0)}赞）：{item['content'][:500]}")
        return {'ok': True, 'text': '\n'.join(lines)}
    except execution.BudgetExceeded:
        raise
    except Exception:
        return {'ok': False, 'text': '公开评论接口不可用、拒绝请求或返回格式已变化。', 'error_code': 'ncm_comments_unavailable'}
