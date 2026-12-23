from fastapi import APIRouter

from app.api.v1 import admin, auth, mobile, policies, sync, tasks, webhooks

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(admin.router)
api_router.include_router(policies.router)
api_router.include_router(mobile.router)
api_router.include_router(sync.router)
api_router.include_router(tasks.router)
api_router.include_router(webhooks.router)
