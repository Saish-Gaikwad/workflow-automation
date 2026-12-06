"""Approval-gated email delivery for generated follow-up reminders."""
from email.message import EmailMessage
from email.utils import parseaddr
import os
import re
import smtplib
import ssl


class NotificationError(RuntimeError):
    pass


def mail_settings():
    host = os.getenv("SMTP_HOST", "").strip()
    sender = os.getenv("SMTP_FROM", "").strip()
    if not host or not sender:
        raise NotificationError("Email delivery is not configured (set SMTP_HOST and SMTP_FROM).")
    try:
        port = int(os.getenv("SMTP_PORT", "587"))
    except ValueError as exc:
        raise NotificationError("SMTP_PORT must be a valid port number.") from exc
    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    if bool(username) != bool(password):
        raise NotificationError("Set both SMTP_USERNAME and SMTP_PASSWORD, or leave both blank.")
    return {"host": host, "port": port, "sender": sender, "username": username,
            "password": password, "starttls": os.getenv("SMTP_STARTTLS", "true").lower() not in {"0", "false", "no"}}


def email_ready():
    try:
        mail_settings()
        return True
    except NotificationError:
        return False


def valid_email(address):
    if not address or any(char in address for char in "\r\n"):
        return False
    parsed = parseaddr(address)[1]
    return parsed == address and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", address) is not None


def send_email(recipient, subject, body):
    if not valid_email(recipient):
        raise NotificationError("A valid assignee email is required before sending this reminder.")
    settings = mail_settings()
    message = EmailMessage()
    message["From"] = settings["sender"]
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    try:
        if settings["port"] == 465:
            with smtplib.SMTP_SSL(settings["host"], settings["port"], timeout=20,
                                  context=ssl.create_default_context()) as server:
                if settings["username"]:
                    server.login(settings["username"], settings["password"])
                refused = server.send_message(message)
        else:
            with smtplib.SMTP(settings["host"], settings["port"], timeout=20) as server:
                if settings["starttls"]:
                    server.starttls(context=ssl.create_default_context())
                if settings["username"]:
                    server.login(settings["username"], settings["password"])
                refused = server.send_message(message)
        if refused:
            raise NotificationError("SMTP refused delivery to the recipient.")
    except NotificationError:
        raise
    except (OSError, smtplib.SMTPException) as exc:
        raise NotificationError(f"Email delivery failed: {exc}") from exc
