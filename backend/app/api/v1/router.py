from fastapi import APIRouter

from app.api.v1.endpoints import auth, elearning, rbac

api_router = APIRouter()
api_router.include_router(auth.router, prefix="/auth", tags=["Auth"])
api_router.include_router(rbac.router, tags=["RBAC & Users"])
api_router.include_router(elearning.router, prefix="/elearning", tags=["E-Learning"])
