"""Sends the mail from one fixed Gmail account, using a Gmail app password."""
import os
import smtplib
from email.message import EmailMessage
from email.utils import formataddr, make_msgid


class NotSent(Exception):
    """Gmail definitely did not send the mail."""


class SendUncertain(Exception):
    """The connection broke during sending, so the mail may or may not have gone out."""


class Gmail:
    @property
    def address(self):
        return os.environ.get("GMAIL_ADDRESS", "").strip()

    @property
    def _password(self):
        # Google displays app passwords in groups of four separated by spaces.
        return "".join(os.environ.get("GMAIL_APP_PASSWORD", "").split())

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
                server.login(self.address, self._password)
            except smtplib.SMTPAuthenticationError as e:
                raise NotSent("Gmail rejected the sign-in. Check GMAIL_ADDRESS and GMAIL_APP_PASSWORD in .env.") from e
            except (OSError, smtplib.SMTPException) as e:
                raise NotSent(f"Could not connect to Gmail. Check the internet connection. ({e})") from e
            try:
                server.send_message(msg)
            except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as e:
                raise NotSent(f"Gmail refused the mail: {e}") from e
            except (OSError, smtplib.SMTPException) as e:
                raise SendUncertain("The connection to Gmail dropped while sending.") from e
        finally:
            if server:
                server.close()
