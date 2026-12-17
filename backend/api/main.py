import asyncio
from contextlib import asynccontextmanager, suppress
from fastapi import FastAPI
from db.repository import expire_pending_research_tasks, mark_running_tasks_interrupted

from api.routes import router

async def expire_plans_periodically():
    while True:
        # Also catches reloads where the previous PID was briefly still alive
        # when the replacement process first inspected SQLite.
        await asyncio.to_thread(mark_running_tasks_interrupted)
        await asyncio.to_thread(expire_pending_research_tasks)
        await asyncio.sleep(30)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # A running task can only belong to a server process that is no longer alive
    # when this single-process API starts. Make it explicitly resumable.
    await asyncio.to_thread(mark_running_tasks_interrupted)
    await asyncio.to_thread(expire_pending_research_tasks)
    expiry_worker = asyncio.create_task(expire_plans_periodically())
    try:
        yield
    finally:
        expiry_worker.cancel()
        with suppress(asyncio.CancelledError):
            await expiry_worker


app = FastAPI(title="Deep Research API", lifespan=lifespan)
app.include_router(router)
