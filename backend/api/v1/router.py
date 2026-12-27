"""API v1 router registration."""

from fastapi import APIRouter

from backend.api.v1.audit import router as audit_router
from backend.api.v1.calendars import router as calendars_router
from backend.api.v1.global_markets import router as global_markets_router
from backend.api.v1.governance import router as governance_router
from backend.api.v1.instruments import router as instruments_router
from backend.api.v1.market_data import router as market_data_router
from backend.api.v1.orders import router as orders_router
from backend.api.v1.paper_trading import router as paper_trading_router
from backend.api.v1.portfolio import router as portfolio_router
from backend.api.v1.portfolio_construction import router as portfolio_construction_router
from backend.api.v1.portfolio_lifecycle import router as portfolio_lifecycle_router
from backend.api.v1.portfolio_risk import router as portfolio_risk_router
from backend.api.v1.research import router as research_router
from backend.api.v1.research_phase5 import router as research_phase5_router
from backend.api.v1.risk import router as risk_router
from backend.api.v1.system import router as system_router

api_v1_router = APIRouter()
api_v1_router.include_router(system_router, tags=["system"])
api_v1_router.include_router(instruments_router)
api_v1_router.include_router(calendars_router)
api_v1_router.include_router(global_markets_router)
api_v1_router.include_router(market_data_router)
api_v1_router.include_router(risk_router)
api_v1_router.include_router(portfolio_router)
api_v1_router.include_router(portfolio_construction_router)
api_v1_router.include_router(portfolio_lifecycle_router)
api_v1_router.include_router(portfolio_risk_router)
api_v1_router.include_router(orders_router)
api_v1_router.include_router(paper_trading_router)
api_v1_router.include_router(research_router)
api_v1_router.include_router(research_phase5_router)
api_v1_router.include_router(governance_router)
api_v1_router.include_router(audit_router)
