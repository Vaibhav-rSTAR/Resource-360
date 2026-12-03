from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.core.config import settings
from app.api.routes import router
from app.api.planner import router as planner_router
from app.api.master_data import router as master_data_router
from app.api.resources import router as resources_router
from app.api.reports import router as reports_router
from app.db import Base, engine
import app.models

@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)  # Alembic migrations are the production path.
    yield

app = FastAPI(title="Resource360 API", version="0.1.0", description="Resource capacity, allocation and utilization management", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins.split(','), allow_credentials=True, allow_methods=['*'], allow_headers=['*'])
app.include_router(router)
app.include_router(planner_router)
app.include_router(master_data_router)
app.include_router(resources_router)
app.include_router(reports_router)
