"""观察取数不用模型、不持事务。定期作业用自主时钟和独立身份，预览沿用本轮授权。"""
from __future__ import annotations

import asyncio
import contextvars

import httpx

from . import autonomy_state, config, execution, observation_program as program, observations
from . import outbound_gate, work_events, work_grants
from .logx import get_logger
from .textutil import now_ms
from .tools import TOOLS, net, workspace


log = get_logger("observation_jobs")
TIMEOUT_S = 15.0


class _Failed(Exception):
    """只有由本模块产生的固定错误码能进入运行记录。"""


async def _worker(fn, *args, **kwargs):
    # 取消 asyncio 等待不等于线程已退出。截止后丢弃结果，仍由宿主持有到真实收口。
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


def _required(job):
    if not job["source_ref"].startswith("https://") or job.get("script_path"):
        yield "read_file", workspace.read_file
    if job["source_ref"].startswith("https://"):
        yield "web_read", net.web_read


def _check_access(job):
    ctx = execution.current()
    if not ctx or program.workspace_key() != job["workspace_key"]:
        raise _Failed("cancelled")
    work_grants.require(ctx.file_policy)
    for name, handler in _required(job):
        spec = TOOLS.get(name)
        if (spec is None or spec.name != name or spec.handler is not handler
                or spec.source != handler.__module__ or not ctx.permits(spec)):
            raise _Failed("capability_unavailable")
    if job["source_ref"].startswith("https://"):
        try:
            program.validate_source(job["source_ref"])
        except ValueError:
            raise _Failed("source_denied") from None


async def _check_skill(job):
    """只核对固定版依赖，不给作业追加工具，也不把技能读取放进监护轮询。"""
    if "skill_id" in job:
        from . import skills
        if not await _worker(skills.binding_available, job["skill_id"], job["skill_revision"]):
            raise _Failed("skill_unavailable")


async def read_source(job: dict) -> str:
    generation = config.observation_revision()
    _check_access(job)
    url = job["source_ref"]
    if not url.startswith("https://"):
        max_age = job.get("program", {}).get("max_age_ms")
        options = {} if max_age is None else {"max_age_ms": max_age}
        try:
            return await _worker(program.read_local, url, job["workspace_key"], **options)
        except program.StaleSource:
            raise _Failed("stale_source") from None
        except ValueError:
            raise _Failed("file_unavailable") from None

    headers = {"User-Agent": net.UA, "Accept-Encoding": "identity"}
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=TIMEOUT_S) as client:
        _check_access(job)
        # 客户端准备也可能让出执行权；撤权后马上恢复，不能让旧请求越过发送点。
        token = outbound_gate.current_operation()
        if not token or not token.gate.snapshot()["accepting"] or generation != config.observation_revision():
            raise _Failed("cancelled")
        with outbound_gate.permit():
            async with client.stream("GET", url, headers=headers) as response:
                if response.status_code != 200:
                    raise _Failed({403: "http_403", 429: "http_429"}.get(response.status_code, "http_status"))
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise _Failed("unsupported_encoding")
                data = bytearray()
                async for chunk in response.aiter_raw():
                    if len(data) + len(chunk) > program.MAX_INPUT:
                        raise _Failed("input_too_large")
                    data.extend(chunk)
                return data.decode("utf-8")


def _preview_program(job):
    # HTTPS 已由 _check_access 复核；本地也先验证路径，再读取脚本或技能快照。
    if not job["source_ref"].startswith("https://"):
        try:
            program.validate_source(job["source_ref"])
        except ValueError:
            raise _Failed("file_unavailable") from None
    if "skill_id" in job:
        from . import skills
        try:
            skill = skills.binding(job["skill_id"], job["skill_revision"])
        except ValueError:
            raise _Failed("skill_unavailable") from None
        script, version = skill["program"], skill["script_version"]
    else:
        script, version = program.load_program(job.get("script_path", ""))
    try:
        program.validate_freshness(job["source_ref"], script)
    except ValueError:
        raise _Failed("invalid_freshness") from None
    return script, version


async def _collect_once(job, token, deadline, current, *, mode):
    """预览和定期作业共用限时监护、取数、解释与交付前复核。"""
    loop = asyncio.get_running_loop()

    def check():
        if not current():
            raise _Failed("cancelled")
        token.gate.check(token)
        _check_access(job)
        if loop.time() >= deadline:
            raise _Failed("timeout")

    def evaluate(script, text):
        with work_events.observation_script(mode, job):
            return program.evaluate(script, text)

    async def collect():
        if mode == "preview":
            check()
            job["program"], job["script_version"] = await _worker(_preview_program, job)
        await _check_skill(job)
        check()
        text = await read_source(job)
        check()
        value = await _worker(evaluate, job["program"], text)
        await _check_skill(job)
        return value

    task = asyncio.create_task(collect())
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=min(0.1, max(0, deadline - loop.time())))
            check()
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    check()
    return task.result()


async def preview(job):
    """只用调用者的执行上下文与出站门禁，不领取任务，也不撤销上层持有的令牌。"""
    ctx = execution.current()
    spec = TOOLS.get("observations")
    if not ctx or not spec:
        raise _Failed("capability_unavailable")
    generation = config.observation_revision()
    deadline = asyncio.get_running_loop().time() + TIMEOUT_S

    def current():
        ctx.budget.check()
        return (generation == config.observation_revision() and token.gate.snapshot()["accepting"]
                and TOOLS.get("observations") is spec and ctx.permits(spec))

    try:
        with outbound_gate.operation_scope() as token:
            return await _collect_once(job, token, deadline, current, mode="preview")
    except (execution.BudgetExceeded, outbound_gate.GateClosed, work_grants.PolicyDenied):
        raise _Failed("cancelled") from None
    except (TimeoutError, httpx.TimeoutException):
        raise _Failed("timeout") from None
    except httpx.HTTPError:
        raise _Failed("network") from None


class Jobs:
    def __init__(self, *, now=now_ms, available=lambda: True):
        self._now = now
        self._available = available
        self._recovered = False
        self._closed = False
        self._generation = 0
        self._task: asyncio.Task | None = None

    @property
    def pending(self) -> bool:
        return self._task is not None and not self._task.done()

    def close(self):
        self._closed = True

    def interrupt(self):
        # 停止又立刻恢复，也不能让停止前的响应提交到当前基线。
        self._generation += 1

    async def wait(self, timeout=None):
        if self.pending:
            await asyncio.wait({self._task}, timeout=timeout)

    def _enabled(self, gate):
        return (not self._closed and self._available() and autonomy_state.intention_enabled()
                and (gate is None or gate.snapshot()["accepting"]))

    def _epoch(self):
        return self._generation, config.observation_revision()

    def tick(self, now_ms: int, *, gate=None) -> bool:
        if not self._recovered:
            observations.recover(now_ms)
            self._recovered = True
        generation = self._epoch()
        if self.pending or not self._enabled(gate):
            return False
        job = observations.claim_due(now_ms)
        if job is None:
            return False
        self._task = asyncio.create_task(self._run(job, gate, generation),
                                         name="zb-observation", context=contextvars.Context())
        return True

    async def _observe(self, job, token, generation, deadline):
        def current():
            return generation == self._epoch() and self._enabled(token.gate) and observations.is_current(job)

        return await _collect_once(job, token, deadline, current, mode="scheduled")

    async def _run(self, job, gate, generation):
        loop = asyncio.get_running_loop()
        start = loop.time()
        error, value = "cancelled", None
        try:
            ctx = execution.service_context("observation:" + job["run_id"], names={k for k, _ in _required(job)})
            scope = outbound_gate.bind_operation(gate.new_operation()) if gate else outbound_gate.operation_scope()
            with execution.bind(ctx), scope as token:
                try:
                    value = await self._observe(job, token, generation, start + TIMEOUT_S)
                    error = ""
                finally:
                    token.gate.revoke(token)
        except _Failed as exc:
            error = str(exc)
        except (outbound_gate.GateClosed, work_grants.PolicyDenied):
            error = "cancelled"
        except (TimeoutError, httpx.TimeoutException):
            error = "timeout"
        except httpx.HTTPError:
            error = "network"
        except ValueError:
            error = "invalid_data"
        except Exception as exc:
            error = "unavailable"
            log.warning("观察运行异常：%s", type(exc).__name__)
        finally:
            try:
                observations.apply_sample(job["observation_id"], job["rule_revision"], job["run_id"], dict(
                    ok=not error, value=value if not error else None, error=error,
                    elapsed_ms=int((loop.time() - start) * 1000), finished_ms=self._now()))
            except Exception as exc:
                # 不重新发起取数；未能写入的在途事实留给下一次启动收口为 unknown。
                log.error("观察结算未完成：%s", type(exc).__name__)
