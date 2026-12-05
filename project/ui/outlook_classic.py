"""Safe Classic Outlook COM helper; never selects a sender by display name or default account."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path


class OutlookFailure(RuntimeError):
    def __init__(self, status: str, message: str, *, safe_to_retry: bool = False):
        super().__init__(message)
        self.status = status
        self.safe_to_retry = safe_to_retry


SUMMARY_CONTENT_ID = "docusync-processing-summary"
PR_ATTACH_CONTENT_ID = "http://schemas.microsoft.com/mapi/proptag/0x3712001F"
PR_ATTACH_MIME_TAG = "http://schemas.microsoft.com/mapi/proptag/0x370E001F"
PR_ATTACHMENT_HIDDEN = "http://schemas.microsoft.com/mapi/proptag/0x7FFE000B"
NOTIFICATION_PROPERTY = "DocuSyncNotificationId"
OL_TEXT = 1
OL_FOLDER_OUTBOX = 4
OL_FOLDER_SENT_MAIL = 5


def submit_message(config: dict, message: dict, *, action: str = "send", application=None) -> dict:
    if action not in {"send", "draft", "verify", "verify_delivery"}:
        raise OutlookFailure("invalid_request", "Unsupported Outlook action.")
    if config.get("method") != "outlook_classic":
        raise OutlookFailure("invalid_config", "Only the configured Classic Outlook COM profile is supported.")
    if config.get("attach_document_outputs") is not False:
        raise OutlookFailure("invalid_config", "Document outputs must not be attached to email notifications.")
    png = Path(message.get("png_path", ""))
    if action not in {"verify", "verify_delivery"}:
        if not config.get("attach_status_image"):
            raise OutlookFailure("invalid_config", "The inline PNG summary is required for completion notifications.")
        if not png.is_file() or png.suffix.casefold() != ".png":
            raise OutlookFailure("attachment_missing", "The generated PNG summary is missing.")
        if f"cid:{SUMMARY_CONTENT_ID}" not in str(message.get("html_body", "")):
            raise OutlookFailure("invalid_request", "The HTML body does not reference the required inline summary image.")

    initialized = False
    send_attempted = False
    try:
        import pythoncom
        import win32com.client

        pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
        initialized = True
        app = application or win32com.client.Dispatch("Outlook.Application")
        namespace = app.Session
        accounts = namespace.Accounts
        expected = str(config.get("from", "")).strip().casefold()
        account = None
        actual_accounts = []
        for index in range(1, accounts.Count + 1):
            candidate = accounts.Item(index)
            smtp = str(getattr(candidate, "SmtpAddress", "") or "").strip()
            actual_accounts.append(smtp)
            if smtp and smtp.casefold() == expected:
                account = candidate
        if account is None:
            raise OutlookFailure("account_mismatch", "The configured From address is not an account in the active Outlook profile.")
        try:
            if bool(namespace.Offline):
                raise OutlookFailure("outlook_offline", "Classic Outlook is offline; no message was submitted.")
        except AttributeError:
            pass

        if action == "verify":
            return {"status": "sender_verified", "connection": "online", "account": expected,
                    "accounts_checked": actual_accounts, "email_sent": False}

        if action == "verify_delivery":
            notification_id = str(message.get("notification_id", ""))
            if not notification_id:
                raise OutlookFailure("invalid_request", "A notification identifier is required for delivery verification.")
            sent = _find_notification(namespace, OL_FOLDER_SENT_MAIL, notification_id)
            if sent:
                return {"status": "sent_confirmed", "account": expected,
                        "entry_id": sent, "delivery_confirmed": True}
            pending = _find_notification(namespace, OL_FOLDER_OUTBOX, notification_id)
            if pending:
                return {"status": "outbox_pending", "account": expected,
                        "entry_id": pending, "delivery_confirmed": False,
                        "error": "The message remains in Outlook Outbox and has not been confirmed as sent."}
            return {"status": "delivery_uncertain", "account": expected,
                    "delivery_confirmed": False,
                    "error": "No matching message is visible in Sent Items or Outbox; it was not resent."}

        mail = app.CreateItem(0)
        mail.SendUsingAccount = account
        mail.To = "; ".join(config.get("to", []))
        mail.CC = "; ".join(config.get("cc", []))
        mail.Subject = str(message["subject"])
        mail.BodyFormat = 2  # Outlook olFormatHTML
        mail.HTMLBody = str(message["html_body"])
        if config.get("attach_status_image"):
            attachment = mail.Attachments.Add(str(png), 1, 0, "DocuSync AI processing summary")
            accessor = attachment.PropertyAccessor
            accessor.SetProperty(PR_ATTACH_CONTENT_ID, SUMMARY_CONTENT_ID)
            accessor.SetProperty(PR_ATTACH_MIME_TAG, "image/png")
            accessor.SetProperty(PR_ATTACHMENT_HIDDEN, True)
        # Never attach source PDFs, XML, PPTX, or extracted document images.
        if action == "draft":
            mail.Save()
            return {"status": "draft_saved", "entry_id": str(getattr(mail, "EntryID", "")),
                    "account": expected, "accounts_checked": actual_accounts}
        notification_id = str(message.get("notification_id", ""))
        if not notification_id:
            raise OutlookFailure("invalid_request", "A notification identifier is required to prevent duplicate sends.")
        property_item = mail.UserProperties.Add(NOTIFICATION_PROPERTY, OL_TEXT, False)
        property_item.Value = notification_id
        # The identifier is an internal Outlook item property, not part of the visible body or subject.
        send_attempted = True
        mail.Send()
        pending_entry = None
        for _ in range(20):
            sent = _find_notification(namespace, OL_FOLDER_SENT_MAIL, notification_id)
            if sent:
                return {"status": "sent_confirmed", "account": expected,
                        "accounts_checked": actual_accounts, "entry_id": sent,
                        "delivery_confirmed": True}
            pending = _find_notification(namespace, OL_FOLDER_OUTBOX, notification_id)
            if pending:
                pending_entry = pending
            time.sleep(1)
        if pending_entry:
            return {"status": "outbox_pending", "account": expected,
                    "accounts_checked": actual_accounts, "entry_id": pending_entry,
                    "delivery_confirmed": False,
                    "error": "The message remains in Outlook Outbox and has not been confirmed as sent."}
        return {"status": "delivery_uncertain", "account": expected,
                "accounts_checked": actual_accounts, "delivery_confirmed": False,
                "error": "Outlook accepted the send request, but no matching Sent Items or Outbox record appeared. Do not resend automatically."}
    except OutlookFailure as error:
        if action == "send":
            error.safe_to_retry = not send_attempted
        raise
    except Exception as error:
        text = str(error)
        if send_attempted:
            raise OutlookFailure("delivery_uncertain",
                                 f"Outlook send was invoked but its result is uncertain: {text}",
                                 safe_to_retry=False) from error
        if "logon session" in text.casefold() or "operation unavailable" in text.casefold():
            status = "outlook_unavailable"
        elif "rpc server" in text.casefold() or "disconnected" in text.casefold():
            status = "outlook_unavailable"
        else:
            status = "outlook_com_error"
        raise OutlookFailure(status, f"Classic Outlook COM failed safely: {text}",
                             safe_to_retry=not send_attempted) from error
    finally:
        if initialized:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass


def _find_notification(namespace, folder_id: int, notification_id: str) -> str | None:
    """Find a notification by its private Outlook UserProperty in Sent Items or Outbox."""
    try:
        items = namespace.GetDefaultFolder(folder_id).Items
        count = int(items.Count)
        # Outlook folders are newest-first by default; cap inspection to recent entries.
        for index in range(1, min(count, 300) + 1):
            item = items.Item(index)
            try:
                properties = item.UserProperties
                prop = properties.Find(NOTIFICATION_PROPERTY, True)
                value = str(prop.Value) if prop is not None else ""
            except Exception:
                value = ""
            if value == notification_id:
                entry = str(getattr(item, "EntryID", "") or "")
                return entry or "matched"
    except Exception:
        return None
    return None


def main() -> int:
    try:
        request = json.load(sys.stdin)
        result = submit_message(request["config"], request["message"], action=request.get("action", "send"))
        print(json.dumps(result))
        return 0
    except OutlookFailure as error:
        result = {"status": error.status, "error": str(error)}
        if request.get("action", "send") == "send":
            result["safe_to_retry"] = error.safe_to_retry
        print(json.dumps(result))
        return 2
    except Exception as error:
        print(json.dumps({"status": "invalid_request", "error": str(error)}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
