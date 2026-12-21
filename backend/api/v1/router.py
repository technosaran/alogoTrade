"""API v1 router registration."""

from fastapi import APIRouter

from backend.api.v1.system import router as system_router

api_v1_router = APIRouter()
api_v1_router.include_router(system_router, tags=["system"])
