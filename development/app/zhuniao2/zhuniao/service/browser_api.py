"""专属浏览器的管理入口。只读按需页面截图，输入直达已接管的标签。"""

import math
from contextlib import contextmanager
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Response

from .. import browser_profile
from ..tools import browser
from .manual import ManualRoute


router = APIRouter(prefix='/api/zb/browser', tags=['专属浏览器'], route_class=ManualRoute)


class _InvalidPoint(ValueError):
    pass


@contextmanager
def _errors():
    try:
        yield
    except _InvalidPoint:
        raise HTTPException(422, '坐标超出当前画面。') from None
    except browser_profile.BrowserError as exc:
        raise HTTPException(409, str(exc)) from None
    except Exception:
        # 不透传 CDP 错误、网址或输入内容；断线并不能证明动作没有到达。
        raise HTTPException(502, '浏览器连接异常，结果未知。请刷新核对。') from None


def _require(condition):
    if not condition:
        raise HTTPException(422, '请检查浏览器操作参数。')


def _generation(body):
    _require(isinstance(body, dict) and isinstance(body.get('generation'), str) and body['generation'])
    return body['generation']


@router.get('')
def status():
    with _errors():
        return browser_profile.manager.status()


@router.post('/control')
def control(body: Any = Body(None)):
    generation = _generation(body)
    _require(body.keys() == {'generation', 'action'} and body['action'] in (
        'dedicated', 'external', 'start', 'stop', 'take', 'give'))
    with _errors():
        return browser_profile.manager.control(body['action'], generation)


def _pages(lease):
    pages = {}
    for page in browser._pages(lease.endpoint):
        try:
            browser._url(page.get('url'))
        except ValueError:
            continue
        pages[page['id']] = page
    return pages


def _page(pages, raw_id):
    if raw_id not in pages:
        raise browser_profile.BrowserError('页面已变化，请重新查看。')
    return pages[raw_id]['webSocketDebuggerUrl']


def _viewport(cdp):
    # Input.dispatchMouseEvent 的坐标是视口 CSS 像素，不是 JPEG 物理像素。
    metrics = cdp.call('Page.getLayoutMetrics')
    viewport = metrics.get('cssVisualViewport') or metrics['cssLayoutViewport']
    width, height = round(viewport['clientWidth']), round(viewport['clientHeight'])
    if width <= 0 or height <= 0:
        raise ValueError('invalid viewport')
    # 默认截图还含滚动条。按当前页面偏移裁取内容视口，避免前端按整图缩放产生偏差。
    return dict(x=viewport.get('pageX', 0), y=viewport.get('pageY', 0), width=width, height=height, scale=1)


@router.post('/view')
def view(response: Response, body: Any = Body(None)):
    generation = _generation(body)
    tab_id = body.get('tab_id', '')
    _require(body.keys() <= {'generation', 'tab_id'} and isinstance(tab_id, str))
    response.headers['Cache-Control'] = 'no-store'
    with _errors(), browser_profile.manager.operation(user=True, generation=generation) as lease:
        raw_id = lease.decode(tab_id) if tab_id else None
        pages = _pages(lease)
        tabs = [{'id': lease.encode(key), 'title': str(p.get('title', '')), 'url': p['url']}
                for key, p in pages.items()]
        if not raw_id and not pages:
            return dict(generation=lease.generation, tabs=[], tab_id='', image='', width=0, height=0)
        if not raw_id:
            raw_id = next(iter(pages))
        with browser._connection(lease.endpoint, _page(pages, raw_id), 'page', []) as cdp:
            document = browser._document(cdp)
            clip = _viewport(cdp)
            data = cdp.call('Page.captureScreenshot', {
                'format': 'jpeg', 'quality': 75, 'clip': clip, 'captureBeyondViewport': False})['data']
            if not isinstance(data, str) or not data:
                raise ValueError('empty screenshot')
            browser._remember(cdp, raw_id, lease, document)
        return dict(generation=lease.generation, tabs=tabs, tab_id=lease.encode(raw_id, observed=True),
                    image='data:image/jpeg;base64,' + data, width=clip['width'], height=clip['height'])


def _validate_input(body):
    action = body.get('action')
    _require(action in ('click', 'scroll', 'type', 'key', 'open'))
    _require(isinstance(body.get('tab_id'), str) and (action == 'open' or body['tab_id']))
    fields = {'generation', 'tab_id', 'action'}
    if action in ('click', 'scroll'):
        numbers = {'x', 'y', 'delta'} if action == 'scroll' else {'x', 'y'}
        _require(body.keys() == fields | numbers)
        _require(all(type(body[k]) in (int, float) and math.isfinite(body[k]) for k in numbers))
    else:
        _require(body.keys() == fields | {'text'} and isinstance(body['text'], str) and body['text'])
        if action == 'key':
            _require(body['text'] in browser.KEYS)
        elif action == 'open':
            try:
                browser._url(body['text'])
            except ValueError:
                raise HTTPException(422, '请填写完整的 HTTP(S) 网址。') from None


def _input(cdp, body):
    action = body['action']
    if action == 'type':
        cdp.call('Input.insertText', {'text': body['text']}, mutate=True)
    elif action == 'key':
        browser._press(cdp, body['text'])
    else:
        x, y = body['x'], body['y']
        clip = _viewport(cdp)
        if not (0 <= x < clip['width'] and 0 <= y < clip['height']):
            raise _InvalidPoint
        if action == 'scroll':
            cdp.call('Input.dispatchMouseEvent', {'type': 'mouseWheel', 'x': x, 'y': y,
                     'deltaX': 0, 'deltaY': body['delta']}, mutate=True)
        else:
            for kind in ('mousePressed', 'mouseReleased'):
                cdp.call('Input.dispatchMouseEvent', {'type': kind, 'x': x, 'y': y,
                         'button': 'left', 'clickCount': 1}, mutate=True)


@router.post('/input')
def send_input(body: Any = Body(None)):
    generation = _generation(body)
    _validate_input(body)
    with _errors(), browser_profile.manager.operation(user=True, generation=generation) as lease:
        if body['action'] == 'open':
            if body['tab_id']:
                lease.decode(body['tab_id'], require_seen=True)
            raw_id, _ = browser._create_target(lease.endpoint, body['text'], [])
            return {'ok': True, 'tab_id': lease.encode(raw_id)}
        raw_id = lease.decode(body['tab_id'], require_seen=True)
        raw = _page(_pages(lease), raw_id)
        with browser._connection(lease.endpoint, raw, 'page', []) as cdp:
            lease.check_document(raw_id, browser._document(cdp))
            _input(cdp, body)
        return {'ok': True}
