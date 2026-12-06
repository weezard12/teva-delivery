"""Sending the package photo to the customer: SMTP today, any provider through ``Mailer``.

A send is marked as sent before it starts and is never repeated by itself: when the answer is
lost after the message was handed over, the job becomes uncertain and waits for a person.
Errors and logs never hold the address, the text or the server's answer.
"""

import logging
import smtplib
import ssl
import threading
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from ..domain.errors import ProviderError
from ..domain.ports import MailMessage, MailReceipt

logger = logging.getLogger("teva_delivery.mail")


def build_message(
    message: MailMessage, *, sender: str, sender_name: str, reply_to: str = ""
) -> EmailMessage:
    email = EmailMessage()
    email["From"] = formataddr((sender_name, sender)) if sender_name else sender
    email["To"] = message.to
    email["Subject"] = message.subject
    if reply_to:
        email["Reply-To"] = reply_to
    domain = sender.rpartition("@")[2] or None
    email["Message-ID"] = message.message_id or make_msgid(domain=domain)
    email.set_content(message.text, charset="utf-8")
    email.add_alternative(message.html, subtype="html", charset="utf-8")
    html_part = email.get_body(preferencelist=("html",))
    for attachment in message.attachments:
        maintype, _, subtype = attachment.content_type.partition("/")
        if attachment.content_id and html_part is not None:
            # Shown inside the HTML part, which refers to it as cid:<content_id>.
            html_part.add_related(
                attachment.data,
                maintype=maintype,
                subtype=subtype,
                cid=f"<{attachment.content_id}>",
                filename=attachment.filename,
                disposition="inline",
            )
        else:
            email.add_attachment(
                attachment.data, maintype=maintype, subtype=subtype, filename=attachment.filename
            )
    return email


def _quit(server: smtplib.SMTP) -> None:
    """Says goodbye; the message is sent or refused by now, whatever the answer is."""
    try:
        server.quit()
    except OSError, smtplib.SMTPException:
        server.close()


class SmtpMailer:
    """Any provider that offers SMTP (Google Workspace, Microsoft 365, Brevo, SendGrid...)."""

    name = "smtp"

    def __init__(
        self,
        host: str,
        port: int,
        *,
        security: str,
        username: str,
        password: str,
        sender: str,
        sender_name: str,
        reply_to: str = "",
        timeout: float = 30,
    ) -> None:
        self.host = host
        self.port = port
        self.security = security
        self.username = username
        self.password = password
        self.sender = sender
        self.sender_name = sender_name
        self.reply_to = reply_to
        self.timeout = timeout

    def _connect(self) -> smtplib.SMTP:
        context = ssl.create_default_context()
        if self.security == "ssl":
            return smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout, context=context)
        server = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
        if self.security == "starttls":
            server.starttls(context=context)
        return server

    def send(self, message: MailMessage) -> MailReceipt:
        email = build_message(
            message, sender=self.sender, sender_name=self.sender_name, reply_to=self.reply_to
        )
        try:
            server = self._connect()
        except (OSError, smtplib.SMTPException) as error:
            # Nothing was handed over: safe to try again later.
            logger.warning(
                "The mail server could not be reached",
                extra={"event": {"error": type(error).__name__}},
            )
            raise ProviderError("mail_unavailable", retryable=True, sent=False) from None
        try:
            try:
                if self.username:
                    server.login(self.username, self.password)
            except smtplib.SMTPAuthenticationError:
                raise ProviderError("mail_auth_failed", retryable=False, sent=False) from None
            except (OSError, smtplib.SMTPException) as error:
                # Signing in failed: nothing was handed over.
                logger.warning(
                    "The mail server refused to sign in",
                    extra={"event": {"error": type(error).__name__}},
                )
                raise ProviderError("mail_unavailable", retryable=True, sent=False) from None
            try:
                refused = server.send_message(email, from_addr=self.sender, to_addrs=[message.to])
            except smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused:
                raise ProviderError("mail_refused", retryable=False, sent=False) from None
            except smtplib.SMTPDataError as error:
                # The server read the message and said no: it was not sent.
                retryable = 400 <= error.smtp_code < 500
                raise ProviderError("mail_refused", retryable=retryable, sent=False) from None
            except (OSError, smtplib.SMTPException) as error:
                # The connection broke while the message was on its way: it may have left.
                logger.warning(
                    "The mail server's answer was lost",
                    extra={"event": {"error": type(error).__name__}},
                )
                raise ProviderError("mail_uncertain", retryable=False, sent=True) from None
        finally:
            _quit(server)
        if refused:
            raise ProviderError("mail_refused", retryable=False, sent=False)
        return MailReceipt(provider=self.name, message_id=str(email["Message-ID"]))


class DemoMailer:
    """Demo mode and the tests: keeps every message in memory, sends none."""

    name = "demo"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.sent: list[MailMessage] = []
        # A test sets it to make the next sends fail like a provider would.
        self.fail_with: ProviderError | None = None

    def send(self, message: MailMessage) -> MailReceipt:
        # Built as a real message would be, so a mistake in it shows in demo mode too.
        build_message(message, sender="warehouse@example.com", sender_name="לוין טבע")
        with self._lock:
            if self.fail_with is not None:
                raise self.fail_with
            self.sent.append(message)
            return MailReceipt(provider=self.name, message_id=message.message_id)
