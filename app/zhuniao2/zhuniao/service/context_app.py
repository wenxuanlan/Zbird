"""Explicit independent turn app. No legacy CRUD/plugins/startup are mounted."""
from fastapi import FastAPI, Body, HTTPException, Request
from fastapi.responses import JSONResponse
from ..loop import Loop
from .. import execution
from ..outbound_gate import OutboundGate, bind_operation


def create_context_app(context):
    if context.legacy:
        raise ValueError('independent app requires instance dependencies')
    app = FastAPI()
    loop = Loop(context)
    gate = OutboundGate('standalone')
    app.state.context, app.state.turn_loop = context, loop
    active = set()
    app.state.active_turns = active
    app.state.clean_shutdown = None

    @app.middleware('http')
    async def auth(request: Request, call_next):
        token = str(context.config.get('webapi_token') or '')
        if token and request.url.path.startswith('/api') and request.url.path != '/api/health':
            if (request.headers.get('x-zb-token') or request.query_params.get('token')) != token:
                return JSONResponse({'ok': False, '为什么': '口令不对'}, status_code=401)
        return await call_next(request)

    @app.on_event('startup')
    async def start():
        loop.start(gate)

    @app.on_event('shutdown')
    async def close():
        import asyncio
        import time
        deadline = time.monotonic() + 5
        gate.close()
        for task in tuple(active):
            task.cancel()
        if active:
            await asyncio.wait(tuple(active), timeout=max(0.0, deadline - time.monotonic()))
        state = await loop.stop(deadline=deadline)
        app.state.clean_shutdown = not active and state['clean']
        if not app.state.clean_shutdown:
            raise RuntimeError('independent turn app still owns active work')

    @app.get('/api/health')
    async def health():
        return {'ok': True, 'mode': 'independent-turn'}

    @app.post('/api/talk')
    async def talk(payload: dict = Body(...)):
        text = str(payload.get('text') or '')
        if not text:
            raise HTTPException(400, '没说话')
        where = str(payload.get('where') or 'web:console')
        import asyncio
        token = gate.new_operation()
        task = asyncio.current_task()
        active.add(task)
        try:
            with bind_operation(token), execution.bind(context.permission('web-management', where)):
                thought = await loop.main_runtime.submit_wait(text,
                    context=execution.current(), dependencies=context.model,
                    tools=bool(payload.get('tools', True)))
            return {'ok': thought.ok, '她说': thought.text,
                '用了工具': [{'名字': c.get('name'), '参数': c.get('args'), '成不成': c.get('ok'), '结果': c.get('text')} for c in thought.calls],
                '轮数': thought.rounds, '错误': thought.error}
        finally:
            gate.revoke(token)
            active.discard(task)
    return app
