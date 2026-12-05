"""Builds the FastAPI application. Uvicorn starts it with ``teva_delivery.app:create_app``."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from sqlalchemy.exc import SQLAlchemyError

from . import __version__
from .api import health
from .api.errors import register_error_handlers
from .api.middleware import RequestContextMiddleware
from .api.v1.router import build_router
from .core.clock import Clock, utc_now
from .core.config import Settings
from .core.logbook import LogBook
from .core.logging import configure_logging
from .domain.ports import PlaceDirectory
from .persistence.database import Database
from .providers.factory import (
    build_mock_providers,
    build_places,
    build_providers,
    build_safe_providers,
    close_providers,
)
from .providers.konimbo import KonimboClient
from .providers.places import OfficialPlaces
from .providers.video import VideoTools
from .providers.workspace_auth import auth_client
from .services.container import Services, build_services
from .services.context import Context, Providers
from .services.events import EventBus
from .services.media_worker import MediaWorker
from .services.shared_settings import bring_together
from .services.stores import Stores

logger = logging.getLogger("teva_delivery.app")


def create_app(
    settings: Settings | None = None,
    *,
    providers: Providers | None = None,
    database: Database | None = None,
    mock_providers: Providers | None = None,
    mock_database: Database | None = None,
    safe_providers: Providers | None = None,
    safe_database: Database | None = None,
    clock: Clock = utc_now,
    auth_transport: httpx.AsyncBaseTransport | None = None,
    start_worker: bool | None = None,
    places: PlaceDirectory | None = None,
) -> FastAPI:
    """Wire settings, the databases, providers and services into the app.

    In live mode, with ``TEVA_KONIMBO_TOKEN`` safe mode runs next to normal mode, and with
    ``TEVA_KONIMBO_MOCK_URL`` the mock Konimbo store does, each with a database, providers,
    services and worker of its own (``services/stores.py``). Tests pass their own providers,
    databases, a manual clock and a mock transport for the workspace auth service, and usually
    run the worker by hand instead of in its thread.
    """
    config = settings or Settings()
    book = LogBook(config.log_directory)
    configure_logging(config.log_level, config.log_format, book)
    bus = EventBus()
    db = database or Database(config.database_url)
    context = Context(settings=config, db=db, providers=Providers(), clock=clock)
    context.events = bus.for_store(context.store_kind)
    own_providers = providers is None
    context.providers = providers or build_providers(config, clock, context.config)
    # The official address lists: one for every mode, read from data.gov.il in live mode.
    own_places = places is None
    context.places = places or build_places(config, clock)
    if isinstance(context.providers.store, KonimboClient):
        # The client itself refuses a write to an order outside a trial of normal mode.
        context.providers.store.guard_writes(context.may_write)
    mock: Services | None = None
    if config.konimbo_mock_configured:
        mock_context = Context(
            settings=config,
            db=mock_database or Database(config.database_url_for("mock")),
            providers=mock_providers or build_mock_providers(config, context.providers),
            clock=clock,
            events=bus.for_store("mock"),
            store="mock",
        )
        mock_context.places = context.places
        mock = build_services(mock_context)
    safe: Services | None = None
    if config.konimbo_safe_configured:
        safe_context = Context(
            settings=config,
            db=safe_database or Database(config.database_url_for("safe")),
            providers=safe_providers or build_safe_providers(config, context.providers),
            clock=clock,
            events=bus.for_store("safe"),
            store="safe",
        )
        # Safe and normal mode read the same Konimbo: they work by one set of settings, and
        # what one has just read of it the other does not read again.
        safe_context.runtime = context.runtime
        safe_context.readings = context.readings
        safe_context.places = context.places
        safe_context.shares_settings = context.shares_settings = True
        safe = build_services(safe_context)
    stores = Stores(build_services(context), mock, bus, safe=safe)
    # Each store's own (closed at the end): built here rather than passed in by a test.
    own_mock = mock is not None and mock_database is None
    own_safe = safe is not None and safe_database is None
    run_worker = config.worker_enabled if start_worker is None else start_worker
    # Joins clips and deletes old media for every mode, in a thread of its own.
    media_worker = MediaWorker(
        lambda: [stack.context for stack in stores.all()],
        VideoTools(),
        cap_gb=lambda: stores.primary.context.config().media_cap_gb,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        stores.primary.context.db.migrate()
        for stack in [stack for stack in stores.all() if stack is not stores.primary]:
            try:
                stack.context.db.migrate()
            except (SQLAlchemyError, OSError) as error:
                # Its database is missing or unreachable: the other stores still start. The
                # error's text may name hosts or users, so only its type is logged.
                logger.error(
                    "A store's database could not be prepared",
                    extra={
                        "event": {
                            "store": stack.context.store_kind,
                            "error": type(error).__name__,
                        }
                    },
                )
                stores.drop(stack, "database_unavailable")
        try:
            if stores.safe is not None:
                # Once: the settings safe mode worked by become the ones both modes share.
                try:
                    bring_together(context.runtime, stores.safe.context.db, context.now())
                except SQLAlchemyError as error:
                    # Tried again at the next start; meanwhile both modes work by the
                    # primary database's settings as they are.
                    logger.error(
                        "The modes' settings could not be brought together",
                        extra={"event": {"error": type(error).__name__}},
                    )
            for stack in stores.all():
                refuse_another_store(stack)
            stores.load()
            logger.info(
                "The service started",
                extra={
                    "event": {
                        "version": __version__,
                        "stores": [stack.context.store_kind for stack in stores.all()],
                        "serving": stores.active().context.store_kind,
                        "log_files": book.kept_in_files,
                    }
                },
            )
            if run_worker:
                for stack in stores.all():
                    stack.worker.start()
                if context.providers.media is not None:
                    media_worker.start()
            if config.auth_url is None:
                yield
                return
            async with auth_client(
                str(config.auth_url), config.auth_service_key.get_secret_value(), auth_transport
            ) as client:
                app.state.auth_client = client
                yield
        finally:
            media_worker.stop()
            for stack in stores.all():
                stack.worker.stop()
            if own_providers:
                close_providers(context.providers)
            if own_places and isinstance(context.places, OfficialPlaces):
                context.places.close()
            # Only these stores' store clients are their own; speech and AI are the primary's.
            if mock is not None and mock_providers is None:
                close_providers(Providers(store=mock.context.providers.store))
            if safe is not None and safe_providers is None:
                close_providers(Providers(store=safe.context.providers.store))
            if database is None:
                db.dispose()
            if mock is not None and own_mock:
                mock.context.db.dispose()
            if safe is not None and own_safe:
                safe.context.db.dispose()

    app = FastAPI(
        title="Teva Delivery",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.stores = stores
    app.state.media_worker = media_worker
    app.state.logbook = book
    app.add_middleware(RequestContextMiddleware)
    register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(build_router())
    return app


def services_of(app: FastAPI) -> Services:
    """The services of the store the screens serve now."""
    return stores_of(app).active()


def stores_of(app: FastAPI) -> Stores:
    stores: Stores = app.state.stores
    return stores


def refuse_another_store(services: Services) -> None:
    """Do not start on a database whose orders came from another store.

    Order numbers of the demo store, the mock store and Konimbo can be the same: a pending
    status write for a test order would reach the real order with that number. Safe mode's
    orders are real, but their packing was a test, and must never look like normal mode's.
    """
    recorded = services.sync.store_conflict()
    if recorded is None:
        return
    logger.error(
        "The database holds orders of another store; give each store a database of its own",
        extra={
            "event": {
                "code": "store_changed",
                "recorded": recorded,
                "configured": services.context.store_kind,
            }
        },
    )
    raise RuntimeError("The database holds orders of another store.")
