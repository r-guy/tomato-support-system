from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import RedirectResponse

from .api.controllers import router
from .core.database import create_schema, should_auto_create_schema
from .api.admin_ui import router as admin_ui_router
from .api.observability import router as observability_router
from .api.prompt_registry import router as prompt_registry_router
from .telemetry.trace_middleware import TraceMiddleware
from .telemetry.traces import TracePublisher

trace_publisher = TracePublisher.from_env()

@asynccontextmanager
async def lifespan(_app: FastAPI):
    if should_auto_create_schema():
        create_schema()
    trace_publisher.start()
    try:
        yield
    finally:
        trace_publisher.stop()


app = FastAPI(title="Tomato AI Gateway", lifespan=lifespan)


@app.get("/", include_in_schema=False)
def homepage():
    """Make the public deployment URL useful by landing on API documentation."""
    return RedirectResponse(url="/docs", status_code=307)


app.include_router(router)
app.include_router(admin_ui_router)
app.include_router(prompt_registry_router)
app.include_router(observability_router)
app.add_middleware(TraceMiddleware, publisher=trace_publisher)
