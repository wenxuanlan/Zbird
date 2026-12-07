"""Active image reads: bounded pixels, execution-owned memory, no image history."""
from __future__ import annotations

import base64
import io
import os
from pathlib import Path
import re
import stat

from PIL import Image, ImageOps

from . import Param, TOOLS, register
from . import workspace
from .. import execution, file_url, gallery, private_chat, work_grants
from ..outbound_gate import GateClosed, current_operation
from ..paths import get_paths

MAX_BYTES = 32 * 1024 * 1024
MAX_PIXELS = 16_000_000
FORMATS = {'PNG', 'JPEG', 'WEBP', 'GIF', 'BMP'}
UNSEEN = '图片读取失败，本次没有提供图片。请检查来源是否可用。'


class _Prepared(dict):
    """Only the built-in handler creates this request-only material."""
    def __init__(self, context, parts, metadata):
        super().__init__(observation='image', parts=parts, metadata=metadata)
        self.owner = (context.id, context.actor, context.where_key)
        self.policy = context.file_policy


def check(context, spec):
    if (spec is not SPEC or spec.handler is not read_image
            or TOOLS.get('read_image') is not SPEC or not context.permits(SPEC)):
        raise PermissionError('image permission unavailable')
    context.budget.check()
    token = current_operation()
    if token is not None:
        token.gate.check(token)
    work_grants.require(context.file_policy)


def accept(payload, context, spec):
    check(context, spec)
    return (type(payload) is _Prepared and getattr(payload, 'dispatched', None) is SPEC
            and payload.owner ==
            (context.id, context.actor, context.where_key) and payload.policy is context.file_policy)


def _file(path, roots, check_io):
    # Check lexical ancestry before resolving: links in any ancestor are rejected.
    path = Path(os.path.abspath(path))
    roots = [Path(os.path.abspath(root)) for root in roots]
    if not any(path != root and path.is_relative_to(root) for root in roots):
        raise ValueError('image outside controlled roots')
    for ancestor in reversed((path, *path.parents)):
        check_io()
        info = ancestor.lstat()
        if workspace._is_reparse(info) or stat.S_ISLNK(info.st_mode):
            raise ValueError('image link denied')
    check_io()
    info = workspace._need_file(path)
    if info.st_size > MAX_BYTES:
        raise ValueError('image byte limit')
    check_io()
    with path.open('rb') as handle:
        check_io()
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError('image byte limit')
    return data


def _prepare(data, check_io):
    from ..vision import _phone_preview
    check_io()
    with Image.open(io.BytesIO(data)) as image:
        if image.format not in FORMATS or image.width * image.height > MAX_PIXELS:
            raise ValueError('image format or pixel limit')
        animated = bool(getattr(image, 'is_animated', False))
        image.verify()
    check_io()
    with Image.open(io.BytesIO(data)) as image:
        image.seek(0)
        image = ImageOps.exif_transpose(image)
        original = image.size
        image.thumbnail((1536, 1536))
        image = image.convert('RGBA')
        background = Image.new('RGB', image.size, 'white')
        background.paste(image, mask=image.getchannel('A'))
        check_io()
        preview, size = _phone_preview(background)
    check_io()
    text = '【read_image 图片预览】以下为本次读取的图片，可直接查看其中内容。'
    if animated:
        text += '动图提供首帧。'
    return ([{'type': 'text', 'text': text}, {'type': 'image_url', 'image_url': {
        'url': 'data:image/jpeg;base64,' + base64.b64encode(preview).decode('ascii')}}],
        {'original_size': original, 'preview_size': size, 'first_frame_only': animated})


@register('read_image',
          '主动读取图片，并把图片预览随工具结果提供给你；可直接根据附图观察和回答。'
          'source支持当前工作区路径、图库#ID、current:1/2、recent:稳定ID。'
          '图库/最近图片清单仅列元数据，需本工具读取图片。',
          [Param('source', 'string', '必填：工作区路径 / #图库ID / current:1或2 / recent:稳定ID', required=True)],
          scope='图库')
def read_image(source: str):
    context = execution.current()
    staged = None
    try:
        if context is None or not isinstance(source, str) or not source.strip():
            raise ValueError('image source required')
        source = source.strip()
        check_io = lambda: check(context, SPEC)
        check_io()
        with work_grants.operation(context.file_policy), workspace._LOCK:
            check_io()
            paths = get_paths()
            if source in ('current:1', 'current:2'):
                from ..vision import get_current_image
                data = get_current_image(source)
            elif re.fullmatch(r'recent:[1-9][0-9]*', source):
                from ..db import one
                if not context.where_key:
                    raise ValueError('image scene required')
                check_io()
                record = one('SELECT url FROM chat_images WHERE id=? AND where_key=?',
                             (int(source.split(':')[1]), context.where_key))
                if not record:
                    raise ValueError('image unavailable')
                check_io()
                url = record['url']
                staged = (private_chat.stage_local_attachment(url, check_io)
                          if private_chat.is_local_attachment_url(url)
                          else file_url.download(url, paths.workspace_dir / 'vision', check_io))
                data = _file(staged, (staged.parent,), check_io)
            elif re.fullmatch(r'#[1-9][0-9]*', source):
                check_io()
                record = gallery.get(int(source[1:]))
                if not record:
                    raise ValueError('image unavailable')
                check_io()
                data = _file(gallery._abs(record['file']),
                             (paths.gallery_dir, workspace.get_root()), check_io)
            else:
                check_io()
                root, path, _ = workspace._target(source)
                data = _file(path, (root,), check_io)
            parts, metadata = _prepare(data, check_io)
            check_io()
            return {'ok': True, 'text': '', 'payload': _Prepared(context, parts, metadata)}
    except (execution.BudgetExceeded, GateClosed):
        raise
    except Exception:
        return {'ok': False, 'text': UNSEEN, 'payload': None, 'error_code': 'image_unavailable'}
    finally:
        if staged is not None:
            file_url.discard(staged)


SPEC = TOOLS['read_image']
