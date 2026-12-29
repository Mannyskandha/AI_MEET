"""Sends mail from a configured Gmail account using its app password."""
import os
import smtplib
from email.message import EmailMessage
from email.utils import formataddr, make_msgid


class NotSent(Exception):
    """Gmail definitely did not send the mail."""


class SendUncertain(Exception):
    """The connection broke during sending, so the mail may or may not have gone out."""


class Gmail:
    def __init__(self, address=None, password=None):
        self._configured_address = address
        self._configured_password = password

    @property
    def address(self):
        address = self._configured_address
        if address is None:
            address = os.environ.get("GMAIL_ADDRESS", "")
        return address.strip()

    @property
    def _password(self):
        # Google displays app passwords in groups of four separated by spaces.
        password = self._configured_password
        if password is None:
            password = os.environ.get("GMAIL_APP_PASSWORD", "")
        return "".join(password.split())

    @property
    def connected(self):
        return bool(self.address and self._password)

    def send(self, sender_name, recipient, subject, text, html):
        msg = EmailMessage()
        msg["From"] = formataddr((sender_name, self.address))
        msg["To"] = recipient
        msg["Subject"] = subject
        msg["Message-ID"] = make_msgid(domain=self.address.rpartition("@")[2])
        msg.set_content(text)
        msg.add_alternative(html, subtype="html")
        server = None
        try:
            try:
                server = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60)
            except (OSError, smtplib.SMTPException) as e:
                raise NotSent(f"Could not connect to Gmail. Check the internet connection. ({e})") from e
            try:
                server.login(self.address, self._password)
            except (smtplib.SMTPAuthenticationError, smtplib.SMTPServerDisconnected) as e:
                # Gmail sometimes hangs up on a wrong password instead of answering.
                raise NotSent("Gmail did not accept the sign-in. Use the 16-letter Google App Password belonging to"
                              " the configured sender address, not the normal account password.") from e
            except (OSError, smtplib.SMTPException) as e:
                raise NotSent(f"Could not sign in to Gmail. ({e})") from e
            try:
                server.send_message(msg)
            except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as e:
                raise NotSent(f"Gmail refused the mail: {e}") from e
            except (OSError, smtplib.SMTPException) as e:
                raise SendUncertain("The connection to Gmail dropped while sending.") from e
        finally:
            if server:
                server.close()
