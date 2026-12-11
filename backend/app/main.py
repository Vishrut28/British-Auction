import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import live, services
from app.clock import get_now
from app.config import settings
from app.db import SessionLocal, get_db
from app.engine import BidRejected
from app.schemas import (
    BidCreate,
    BidResult,
    EventOut,
    RfqCreate,
    RfqDetail,
    RfqList,
    SupplierCreate,
    SupplierOut,
)

Db = Annotated[Session, Depends(get_db)]
Now = Annotated[datetime, Depends(get_now)]

# A WebSocket idle this long gets a ping, so proxies keep the connection open.
WS_PING_SECONDS = 25.0


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    stop = asyncio.Event()
    relay = None
    if settings.live_updates == "redis":
        relay = asyncio.create_task(live.relay_from_redis(stop))
    yield
    stop.set()
    if relay is not None:
        with contextlib.suppress(asyncio.CancelledError):
            await relay


app = FastAPI(
    lifespan=lifespan,
    title="British Auction RFQ",
    description=(
        "RFQs with British auction bidding: bids near the close extend the auction, "
        "never past the forced close."
    ),
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(services.NotFound)
def _not_found(_: Request, exc: services.NotFound) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content={"detail": str(exc)})


@app.exception_handler(services.Conflict)
def _conflict(_: Request, exc: services.Conflict) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"detail": str(exc)})


@app.exception_handler(BidRejected)
def _bid_rejected(_: Request, exc: BidRejected) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"detail": str(exc)})


@app.get("/api/health")
def health(db: Db) -> dict[str, str]:
    db.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.get("/api/time")
def server_time(now: Now) -> dict[str, datetime]:
    """The server clock, so the UI countdown can correct for a wrong local clock."""
    return {"server_time": now}


# --- Suppliers ------------------------------------------------------------------------


@app.get("/api/suppliers", response_model=list[SupplierOut])
def list_suppliers(db: Db):
    return services.list_suppliers(db)


@app.post("/api/suppliers", response_model=SupplierOut, status_code=status.HTTP_201_CREATED)
def create_supplier(data: SupplierCreate, db: Db):
    return services.create_supplier(db, data)


# --- RFQs -----------------------------------------------------------------------------
# Reads first run the close sweep (idempotent), so the status and the activity
# log are complete even when the background worker is not running.


@app.get("/api/rfqs", response_model=RfqList)
def list_rfqs(db: Db, now: Now):
    services.sync_statuses(db, now)
    return {"server_time": now, "items": services.list_rfqs(db, now)}


@app.post("/api/rfqs", response_model=RfqDetail, status_code=status.HTTP_201_CREATED)
def create_rfq(data: RfqCreate, db: Db, now: Now):
    try:
        rfq = services.create_rfq(db, data, now)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    return services.rfq_detail(db, rfq.id, now)


@app.get("/api/rfqs/{rfq_id}", response_model=RfqDetail)
def get_rfq(rfq_id: int, db: Db, now: Now):
    services.sync_statuses(db, now, rfq_id)
    return services.rfq_detail(db, rfq_id, now)


@app.get("/api/rfqs/{rfq_id}/events", response_model=list[EventOut])
def list_events(rfq_id: int, db: Db, now: Now):
    services.get_rfq(db, rfq_id)  # 404 if unknown
    services.sync_statuses(db, now, rfq_id)
    return services.list_events(db, rfq_id)


@app.post("/api/rfqs/{rfq_id}/bids", response_model=BidResult, status_code=status.HTTP_201_CREATED)
def place_bid(rfq_id: int, data: BidCreate, db: Db, now: Now):
    return services.place_bid(db, rfq_id, data, now)


# --- Live updates ---------------------------------------------------------------------
# The server pushes {"type": "rfq_changed", "rfq_id", "reason"} and the page
# refetches over REST. See app/live.py.


@app.websocket("/api/ws/rfqs")
async def rfq_list_updates(ws: WebSocket) -> None:
    """Every RFQ change, for the list page."""
    await _stream(ws, live.ALL)


@app.websocket("/api/ws/rfqs/{rfq_id}")
async def rfq_updates(ws: WebSocket, rfq_id: int) -> None:
    """Changes to one RFQ, for its details page."""
    with SessionLocal() as db:
        try:
            services.get_rfq(db, rfq_id)
        except services.NotFound:
            await ws.close(code=4404, reason="RFQ not found")
            return
    await _stream(ws, rfq_id)


async def _stream(ws: WebSocket, key: object) -> None:
    await ws.accept()
    queue = live.hub.subscribe(key)
    # Clients send nothing; reading only notices that they went away.
    closed = asyncio.create_task(_until_disconnect(ws))
    try:
        await ws.send_json({"type": "ready"})
        while True:
            message = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait(
                {message, closed}, timeout=WS_PING_SECONDS, return_when=asyncio.FIRST_COMPLETED
            )
            if closed in done:
                message.cancel()
                return
            if message in done:
                await ws.send_json(message.result())
            else:
                message.cancel()
                await ws.send_json({"type": "ping"})
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        closed.cancel()
        live.hub.unsubscribe(key, queue)


async def _until_disconnect(ws: WebSocket) -> None:
    with contextlib.suppress(WebSocketDisconnect, RuntimeError):
        while True:
            await ws.receive_text()
