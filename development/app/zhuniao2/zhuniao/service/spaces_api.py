"""作品管理端只交换 JSON；脚本与数据不进入普通目录或冲突回执。"""

from contextlib import contextmanager
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Response

from .. import work_grants
from ..tools.spaces import detail
from .manual import ManualRoute


async def _no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/api/zb/spaces", tags=["作品空间"], route_class=ManualRoute,
                   dependencies=[Depends(_no_store)])


@contextmanager
def _operation():
    from .. import spaces

    try:
        yield spaces
    except spaces.OriginConflict:
        raise HTTPException(409, "请核对作品与当前工作区。源目录已有作品、草稿或资料不一致，"
                                 "请在原作品继续修改或另选目录。") from None
    except spaces.Conflict:
        raise HTTPException(409, "作品或数据版本已变化，请重新打开核对。") from None
    except spaces.Missing:
        raise HTTPException(404, "没有这个作品或版本。") from None
    except work_grants.PolicyDenied:
        raise HTTPException(409, "工作区已变化，请重新核对项目目录。") from None
    except ValueError:
        raise HTTPException(422, "请检查作品参数、项目文件和数据结构。") from None


def _require(condition):
    if not condition:
        raise HTTPException(422, "请检查作品请求的字段和版本号。")


@router.get("")
def listing():
    with _operation() as spaces:
        return {"items": spaces.listing()}


@router.get("/{space_id}")
def read(space_id: str):
    with _operation():
        return detail(space_id)


@router.post("")
def save(body: Any = Body(None)):
    _require(isinstance(body, dict) and body.keys() == {"record", "expected_revision"}
             and type(body["expected_revision"]) is int and isinstance(body["record"], dict))
    with _operation() as spaces:
        return spaces.save(body["record"], expected_revision=body["expected_revision"], source="management")


@router.get("/{space_id}/frame/{version}")
def frame(space_id: str, version: int):
    with _operation() as spaces:
        return spaces.frame(space_id, version)


@router.post("/{space_id}/state")
def write_state(space_id: str, body: Any = Body(None)):
    # 只核对发布版号无法识别 v1 → v2 → v1，必须同时核对打开页面时的作品 revision。
    versions = {"version", "expected_data_version", "expected_revision"}
    _require(isinstance(body, dict) and body.keys() == versions | {"data"}
             and all(type(body[key]) is int for key in versions) and isinstance(body["data"], dict))
    with _operation() as spaces:
        return spaces.write_data(space_id, **body)


@router.get("/{space_id}/backup")
def backup(space_id: str):
    with _operation() as spaces:
        return spaces.backup(space_id)


@router.post("/restore")
def restore(body: Any = Body(None)):
    _require(isinstance(body, dict) and body.keys() == {"bundle"} and isinstance(body["bundle"], dict))
    with _operation() as spaces:
        return spaces.restore(body["bundle"])
