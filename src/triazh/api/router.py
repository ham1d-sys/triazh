from fastapi import APIRouter

from triazh.api.endpoint import router as endpoint_router

router = APIRouter()

router.include_router(endpoint_router, prefix="/triazh", tags=["triazh"])
