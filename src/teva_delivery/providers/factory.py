"""Builds the providers the settings ask for. A provider that is not configured stays ``None``.

Demo mode uses the in-memory store, Cargo and printer. Live mode connects each real service
only when its settings are present, so the service starts (and shows what is missing) before
the Konimbo and Cargo keys arrive. Speech recognition and the AI interpreter work in both.
"""

from collections.abc import Callable
from contextlib import suppress
from datetime import timedelta

from ..core.clock import Clock
from ..core.config import Settings
from ..domain.ports import Mailer, ObjectStore
from ..services.context import Providers
from ..services.warehouse_config import WarehouseConfig
from .cargo import CargoClient
from .demo import DemoCarrier, DemoPrinter, DemoStore
from .interpreter import ClaudeInterpreter
from .konimbo import KonimboClient
from .mail import DemoMailer, SmtpMailer
from .mock_admin import MockStoreAdmin
from .object_store import LocalObjectStore, S3ObjectStore
from .places import GovIlClient, OfficialPlaces
from .printer import PrinterClient
from .speech import SpeechClient


def build_providers(
    settings: Settings, clock: Clock, config: Callable[[], WarehouseConfig]
) -> Providers:
    providers = Providers()
    if settings.mode == "demo":
        providers.store = DemoStore(clock, config)
        providers.carrier = DemoCarrier()
        providers.printer = DemoPrinter()
    else:
        if settings.konimbo_configured:
            providers.store = KonimboClient(
                settings.konimbo_token.get_secret_value(), budget=settings.konimbo_request_budget
            )
        if settings.cargo_token.get_secret_value():
            providers.carrier = CargoClient(
                settings.cargo_token.get_secret_value(), website=settings.cargo_website
            )
        if settings.printer_url is not None:
            providers.printer = PrinterClient(
                str(settings.printer_url), token=settings.printer_token.get_secret_value()
            )
    if settings.stt_url is not None:
        providers.transcriber = SpeechClient(
            str(settings.stt_url), token=settings.stt_token.get_secret_value()
        )
    if settings.ai_provider == "anthropic":
        providers.interpreter = ClaudeInterpreter(
            settings.anthropic_api_key.get_secret_value(), model=settings.ai_model
        )
    providers.media = build_media(settings)
    providers.mailer = build_mailer(settings)
    return providers


def build_places(settings: Settings, clock: Clock) -> OfficialPlaces:
    """The official address lists: the localities shipped with the service, and in live mode
    the localities and streets read from data.gov.il, kept in ``<data_dir>/places``."""
    reads = settings.mode == "live" and settings.address_lists_days > 0
    return OfficialPlaces(
        settings.data_dir / "places",
        GovIlClient() if reads else None,
        every=timedelta(days=settings.address_lists_days),
        clock=clock,
    )


def build_media(settings: Settings) -> ObjectStore | None:
    """The bucket of clips and photos; demo mode keeps them in a folder when none is set."""
    if settings.storage_url is not None:
        return S3ObjectStore(
            str(settings.storage_url).rstrip("/"),
            settings.storage_bucket,
            region=settings.storage_region,
            access_key=settings.storage_access_key.get_secret_value(),
            secret_key=settings.storage_secret_key.get_secret_value(),
        )
    if settings.mode == "demo":
        return LocalObjectStore(settings.media_directory)
    return None


def build_mailer(settings: Settings) -> Mailer | None:
    if settings.mail_provider == "smtp":
        return SmtpMailer(
            settings.mail_smtp_host,
            settings.mail_smtp_port,
            security=settings.mail_smtp_security,
            username=settings.mail_smtp_username,
            password=settings.mail_smtp_password.get_secret_value(),
            sender=settings.mail_from.strip(),
            sender_name=settings.mail_from_name,
            reply_to=settings.mail_reply_to.strip(),
        )
    # Demo mode keeps its emails in memory.
    return DemoMailer() if settings.mode == "demo" else None


def build_safe_providers(settings: Settings, shared: Providers) -> Providers:
    """Safe mode: the real Konimbo, read only, with the speech and AI of the real one.

    The client refuses every write (``read_only``) and shares the request budget of normal
    mode's client, because Konimbo counts requests per token. Like the mock store, safe mode
    never reaches Cargo or the label printer: no shipment is ever made for its orders, so a
    label fetched for one would belong to someone else.
    """
    primary = shared.store
    budget = (
        primary.budget if isinstance(primary, KonimboClient) else settings.konimbo_request_budget
    )
    return Providers(
        store=KonimboClient(
            settings.konimbo_token.get_secret_value(), budget=budget, read_only=True
        ),
        transcriber=shared.transcriber,
        interpreter=shared.interpreter,
        # The same bucket (its clips under "safe/"); no mailer: safe mode never sends.
        media=shared.media,
    )


def build_mock_providers(settings: Settings, shared: Providers) -> Providers:
    """The mock Konimbo store, with the speech and AI of the real one but no Cargo or printer.

    The mock's shipment numbers are invented: a Cargo label fetched for one would belong to a
    real customer's shipment, so the mock store never reaches Cargo or the label printer.
    """
    return Providers(
        store=KonimboClient(
            settings.konimbo_mock_token.get_secret_value(),
            budget=settings.konimbo_request_budget,
            base_url=settings.konimbo_mock_base_url,
        ),
        transcriber=shared.transcriber,
        interpreter=shared.interpreter,
        mock_reset=MockStoreAdmin(
            settings.konimbo_mock_token.get_secret_value(),
            base_url=settings.konimbo_mock_base_url,
        ),
        # The same bucket (its clips under "mock/"); no mailer: the mock store never sends.
        media=shared.media,
    )


def close_providers(providers: Providers) -> None:
    for provider in (
        providers.store,
        providers.carrier,
        providers.printer,
        providers.transcriber,
        providers.interpreter,
        providers.mock_reset,
        providers.media,
        providers.mailer,
    ):
        close = getattr(provider, "close", None)
        if callable(close):
            with suppress(Exception):
                close()
