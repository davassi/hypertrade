"""Private FastAPI app factory. Does not import Hyperliquid or the webhook daemon."""

import hmac
import sqlite3
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ..version import __version__
from .client import BrokerError
from .config import Settings
from .models import (
    Account,
    CloseReceipt,
    Identifier,
    InstrumentRules,
    Order,
    OrderCommand,
    Positions,
    Refused,
    Symbol,
)
from .service import Executor

_bearer = HTTPBearer(auto_error=False)


def _strategy(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> str:
    presented = credentials.credentials.encode() if credentials else b""
    tokens = request.app.state.executor.settings.tokens
    matches = [
        strategy
        for strategy, token in tokens.items()
        if hmac.compare_digest(token.get_secret_value().encode(), presented)
    ]
    if len(matches) != 1 or len(request.headers.getlist("authorization")) != 1:
        raise Refused(401, "A valid bot token is required")
    request.app.state.executor.connect()
    return matches[0]


Strategy = Annotated[str, Depends(_strategy)]


def create_app(
    settings: Settings | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
) -> FastAPI:
    """Build the sole executor for this instance. Network access is lazy and injectable."""
    executor = Executor(settings or Settings(), transport)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            executor.close()

    app = FastAPI(
        title="HyperTrade eToro",
        version=__version__,
        lifespan=lifespan,
        openapi_url=None,
        redirect_slashes=False,
    )
    app.state.executor = executor
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def request_limits(request: Request, call_next):
        if request.method == "POST":
            if (
                request.headers.get("content-type", "").split(";")[0].strip().lower()
                != "application/json"
            ):
                return JSONResponse({"detail": "JSON required"}, status_code=415)
            length = request.headers.get("content-length", "")
            if (
                not length.isascii()
                or not length.isdigit()
                or "transfer-encoding" in request.headers
            ):
                return JSONResponse({"detail": "Content-Length required"}, status_code=411)
            if len(length) > 5 or int(length) > 8192:
                return JSONResponse({"detail": "Command too large"}, status_code=413)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(Refused)
    async def refused(_request, exc):
        headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else {}
        return JSONResponse({"detail": str(exc)}, status_code=exc.status, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def invalid(_request, exc):
        # Do not echo request inputs (including any accidentally supplied secrets).
        errors = [{"field": list(e["loc"]), "type": e["type"]} for e in exc.errors()]
        return JSONResponse({"detail": errors}, status_code=422)

    @app.exception_handler(BrokerError)
    async def unavailable(_request, exc):
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else {}
        return JSONResponse(
            {"detail": "eToro Demo unavailable", "upstream_status": exc.status},
            status_code=503,
            headers=headers,
        )

    @app.exception_handler(sqlite3.Error)
    async def db_unavailable(_request, _exc):
        return JSONResponse({"detail": "Execution ledger unavailable"}, status_code=503)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "alive"}

    private = APIRouter(dependencies=[Depends(_strategy)])

    @private.get("/ready")
    def ready(strategy: Strategy) -> dict:
        state = executor.account(strategy)
        return {"status": "ready", "mode": state.mode, "entries_enabled": state.entries_enabled}

    @private.get("/v1/account")
    def account(strategy: Strategy) -> Account:
        return executor.account(strategy)

    @private.get("/v1/instruments")
    def instrument(symbol: Symbol) -> InstrumentRules:
        return executor.rules(symbol)

    @private.post("/v1/orders")
    def submit(cmd: OrderCommand, strategy: Strategy, response: Response) -> Order:
        if cmd.strategy_id != strategy:
            raise Refused(403, "Token does not authorize this strategy")
        order = executor.submit(cmd)
        if not order.terminal:
            response.status_code = 202
        if order.retry_after:
            response.headers["Retry-After"] = str(order.retry_after)
        return order

    @private.get("/v1/orders")
    def pending(strategy: Strategy) -> list[Order]:
        return executor.ledger.pending(strategy)

    @private.post("/v1/orders/{command_id}/verify-close")
    def verify_close(command_id: Identifier, receipt: CloseReceipt, strategy: Strategy) -> Order:
        return executor.verify_close(executor.ledger.get(strategy, command_id), receipt.order_id)

    @private.get("/v1/orders/{command_id}")
    def poll(command_id: Identifier, strategy: Strategy, response: Response) -> Order:
        order = executor.reconcile(executor.ledger.get(strategy, command_id))
        if order.retry_after:
            response.headers["Retry-After"] = str(order.retry_after)
        return order

    @private.get("/v1/positions")
    def positions(strategy: Strategy) -> Positions:
        return executor.positions(strategy)

    app.include_router(private)
    return app
