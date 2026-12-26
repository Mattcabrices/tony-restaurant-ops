"""Authenticated by the existing application's host/session/CSRF middleware."""
from fastapi import APIRouter
from .operator_contracts import OperatorQuery, QUERY_ADAPTER
from .toast_query_contracts import ToastQuery,capabilities as toast_capabilities
from .providers import ProviderError
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict
from datetime import date


class HistoryCollection(BaseModel):
    model_config=ConfigDict(extra='forbid')
    start:date
    end:date


def operator_router(service):
    router=APIRouter(prefix='/api/operator',tags=['Operator workspace'])

    @router.get('/capabilities')
    def capabilities(): return service.capabilities()

    @router.get('/schema')
    def schema(): return {'schema_version':'tony.operator.v1','request':QUERY_ADAPTER.json_schema()}

    @router.get('/toast/capabilities')
    def toast_catalog():return toast_capabilities()

    @router.post('/toast/query')
    async def toast_query(body:ToastQuery):
        cfg=service.ops.settings()
        if cfg['demo']:raise HTTPException(409,'Live Toast mode is required.')
        try:
            return await service.ops.toast_explorer.query(body.model_dump(mode='json'),cfg['closeout_hour'],cfg.get('overtime_multiplier'))
        except ValueError:raise HTTPException(422,'Toast query dates or fields are invalid.') from None
        except ProviderError:raise HTTPException(503,'Toast source is unavailable; check permissions and retry.') from None

    @router.get('/toast/history')
    def toast_history():
        history=service.ops.toast_explorer.history
        return history.status() if history else {'available':False,'reason':'Local history is not configured.'}

    @router.post('/toast/history/collect')
    async def collect_history(body:HistoryCollection):
        # Authenticated deterministic owner route, deliberately not an AI tool.
        if body.start>body.end or (body.end-body.start).days>6:
            raise HTTPException(422,'Collect 1–7 explicitly selected business dates per resumable batch.')
        cfg=service.ops.settings()
        if cfg['demo']:raise HTTPException(409,'Live Toast mode is required.')
        if not service.ops.toast_explorer.history:raise HTTPException(409,'History is not configured.')
        try:
            result=await service.ops.toast_explorer.query({'dataset':'orders','source':'live',
                'start':body.start.isoformat(),'end':body.end.isoformat(),'group_by':['day']},cfg['closeout_hour'])
            return {'read':result,'history':service.ops.toast_explorer.history.status()}
        except ValueError:raise HTTPException(422,'Invalid collection dates.') from None
        except ProviderError:raise HTTPException(503,'Toast collection unavailable; previous history is retained.') from None

    @router.post('/query')
    async def query(body: OperatorQuery):
        return await service.execute(body.model_dump(mode='json'))

    @router.get('/queries')
    def recent_queries():
        return {'schema_version':'tony.operator.v1','queries':service.ops.db.rows(
            'SELECT request_id,kind,started_at,finished_at,status,elapsed_ms,error_code FROM operator_queries_v1 ORDER BY started_at DESC LIMIT 30')}

    return router
