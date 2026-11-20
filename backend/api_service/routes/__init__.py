"""各微服务路由聚合（版本由每个服务在自己的 prefix 中声明）。"""
from fastapi import APIRouter

from api_service.routes import auth, chat, knowledge, system

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(knowledge.router)
api_router.include_router(chat.router)
api_router.include_router(system.router)
