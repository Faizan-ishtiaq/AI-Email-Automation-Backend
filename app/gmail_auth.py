
from html.parser import HTMLParser
import os
import json
import base64
import re

from pathlib import Path
from email.message import EmailMessage
from email.utils import parseaddr

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from google_auth_oauthlib.flow import Flow
from dotenv import load_dotenv
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request as GoogleRequest
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from app.services.email_service import analyze_email
from app.schemas import EmailAnalysis, ReplyRequest


class HTMLTextExtractor(HTMLParser):

    def __init__(self):
        super().__init__()
        self.text = []
        self.skip_content = False

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self.skip_content = True

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self.skip_content = False

    def handle_data(self, data):
        if not self.skip_content:
            text = data.strip()

            if text:
                self.text.append(text)

    def get_text(self):
        return "\n".join(self.text)


def clean_email_text(text: str) -> str:
    """Remove invisible formatting characters and normalize whitespace."""

    invisible_chars = [
        "\u200b",
        "\u200c",
        "\u200d",
        "\ufeff",
        "\u00ad",
        "\u2060",
        "\u034f",
    ]

    for char in invisible_chars:
        text = text.replace(char, "")

    text = text.replace("\u00a0", " ").replace("\u2007", " ")

    text = re.sub(r"[ \t]+", " ", text)

    text = "\n".join(
        line.strip() for line in text.splitlines()
    )

    return text.strip()


load_dotenv()

# Allow HTTP only for local development
os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"

router = APIRouter()

CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")
CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET")
REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI")

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
]

# Temporary OAuth state storage
oauth_states = {}

# Local token storage
TOKEN_FILE = (
    Path(__file__).resolve().parent.parent / "token.json"
)


def create_oauth_flow(state=None):

    return Flow.from_client_config(
        {
            "web": {
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": [REDIRECT_URI],
            }
        },
        scopes=SCOPES,
        state=state,
    )


def get_gmail_service():
    """Load Gmail credentials from Vercel or local token.json."""

    token_json = os.getenv("GMAIL_TOKEN_JSON")

    try:
        if token_json:
            credentials = Credentials.from_authorized_user_info(
                json.loads(token_json),
                SCOPES,
            )

        elif TOKEN_FILE.exists():
            credentials = Credentials.from_authorized_user_file(
                str(TOKEN_FILE),
                SCOPES,
            )

        else:
            raise HTTPException(
                status_code=401,
                detail="Gmail is not connected. Visit /auth/login first.",
            )

        # Refresh access token if expired
        if credentials.expired and credentials.refresh_token:
            credentials.refresh(GoogleRequest())

            # Save refreshed credentials locally only
            if not token_json:
                TOKEN_FILE.write_text(credentials.to_json())

        if not credentials.valid:
            raise HTTPException(
                status_code=401,
                detail="Gmail authentication has expired. Please reconnect Gmail.",
            )

        return build(
            "gmail",
            "v1",
            credentials=credentials,
        )

    except HTTPException:
        raise

    except Exception as exc:
        raise HTTPException(
            status_code=401,
            detail=f"Failed to authenticate with Gmail: {str(exc)}",
        )


@router.get("/auth/login")
def gmail_login():

    flow = create_oauth_flow()

    flow.redirect_uri = REDIRECT_URI

    authorization_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )

    oauth_states[state] = flow

    return RedirectResponse(authorization_url)


@router.get("/auth/callback")
def gmail_callback(request: Request):

    state = request.query_params.get("state")

    if not state or state not in oauth_states:
        raise HTTPException(
            status_code=400,
            detail="Invalid OAuth state",
        )

    flow = oauth_states[state]

    flow.redirect_uri = REDIRECT_URI

    try:
        flow.fetch_token(
            authorization_response=str(request.url)
        )

    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail=f"OAuth token exchange failed: {str(exc)}",
        )

    credentials = flow.credentials

    # Save credentials locally only.
    # Vercel uses GMAIL_TOKEN_JSON instead.
    if not os.getenv("GMAIL_TOKEN_JSON"):
        TOKEN_FILE.write_text(credentials.to_json())

    oauth_states.pop(state)

    return {
        "message": "Gmail OAuth completed successfully.",
        "token_saved_locally": not bool(os.getenv("GMAIL_TOKEN_JSON")),
        "note": "On Vercel, update GMAIL_TOKEN_JSON with the new credentials if you reconnect Gmail."
    }


def decode_email_body(data: str) -> str:

    decoded_bytes = base64.urlsafe_b64decode(data)

    return decoded_bytes.decode(
        "utf-8",
        errors="replace",
    )


def collect_email_parts(payload: dict) -> tuple[list[str], list[str]]:

    plain_text_parts = []
    html_parts = []

    mime_type = payload.get("mimeType")
    body_data = payload.get("body", {}).get("data")

    if body_data:
        decoded_body = decode_email_body(body_data)

        if mime_type == "text/plain":
            plain_text_parts.append(decoded_body)

        elif mime_type == "text/html":
            html_parts.append(decoded_body)

    for part in payload.get("parts", []):

        plain_parts_nested, html_parts_nested = collect_email_parts(part)

        plain_text_parts.extend(plain_parts_nested)
        html_parts.extend(html_parts_nested)

    return plain_text_parts, html_parts


def extract_email_body(payload: dict) -> str:

    plain_text_parts, html_parts = collect_email_parts(payload)

    # Prefer plain text whenever available
    if plain_text_parts:
        combined_text = "\n".join(plain_text_parts)

        return clean_email_text(combined_text)

    # Fall back to HTML if plain text is unavailable
    if html_parts:

        html_extractor = HTMLTextExtractor()

        html_extractor.feed("\n".join(html_parts))

        return clean_email_text(html_extractor.get_text())

    return "No readable email body found."


def extract_email_data(details: dict) -> dict:
    """Extract sender, subject, date, body and reply headers."""

    headers = (
        details.get("payload", {})
        .get("headers", [])
    )

    email_data = {
        "id": details.get("id", ""),
        "thread_id": details.get("threadId", ""),
        "snippet": clean_email_text(details.get("snippet", "")),
        "sender": "",
        "reply_to": "",
        "subject": "",
        "date": "",
        "body": extract_email_body(
            details.get("payload", {})
        ),
        "message_id_header": "",
        "references": "",
    }

    for header in headers:

        name = header.get("name", "").lower()
        value = header.get("value", "")

        if name == "from":
            email_data["sender"] = value

        elif name == "reply-to":
            email_data["reply_to"] = value

        elif name == "subject":
            email_data["subject"] = value

        elif name == "date":
            email_data["date"] = value

        elif name == "message-id":
            email_data["message_id_header"] = value

        elif name == "references":
            email_data["references"] = value

    return email_data


def fetch_email_by_id(service, message_id: str) -> dict:
    """Fetch and extract one Gmail message using its ID."""

    try:
        details = service.users().messages().get(
            userId="me",
            id=message_id,
            format="full",
        ).execute()

        return extract_email_data(details)

    except HttpError as exc:

        if exc.resp.status == 404:
            raise HTTPException(
                status_code=404,
                detail="Email not found.",
            )

        raise HTTPException(
            status_code=exc.resp.status,
            detail=f"Failed to retrieve email: {str(exc)}",
        )


@router.get("/emails")
def get_emails():

    service = get_gmail_service()

    try:
        results = service.users().messages().list(
            userId="me",
            labelIds=["INBOX"],
            maxResults=10,
        ).execute()

        messages = results.get("messages", [])
        emails = []

        for message in messages:

            email_data = fetch_email_by_id(
                service,
                message["id"],
            )

            emails.append(email_data)

        return {
            "total": len(emails),
            "emails": emails,
        }

    except HTTPException:
        raise

    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to retrieve emails: {str(exc)}",
        )


@router.post(
    "/emails/{message_id}/analyze",
    response_model=EmailAnalysis,
)
def analyze_gmail_email(message_id: str):
    """Fetch one selected Gmail email and analyze it using Groq."""

    service = get_gmail_service()

    email_data = fetch_email_by_id(
        service,
        message_id,
    )

    try:
        analysis = analyze_email(
            sender=email_data["sender"],
            subject=email_data["subject"],
            body=email_data["body"],
        )

        return analysis

    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Email analysis failed: {str(exc)}",
        )


@router.post("/emails/{message_id}/reply")
def send_email_reply(
    message_id: str,
    reply: ReplyRequest,
):
    """Send a reply to an existing Gmail conversation."""

    reply_text = reply.reply_text.strip()

    if not reply_text:
        raise HTTPException(
            status_code=400,
            detail="Reply text cannot be empty.",
        )

    service = get_gmail_service()

    email_data = fetch_email_by_id(
        service,
        message_id,
    )

    recipient_header = (
        email_data.get("reply_to")
        or email_data.get("sender")
    )

    recipient_name, recipient_email = parseaddr(recipient_header)

    if not recipient_email or "@" not in recipient_email:
        raise HTTPException(
            status_code=400,
            detail="Could not determine the original sender's email address.",
        )

    thread_id = email_data.get("thread_id")

    if not thread_id:
        raise HTTPException(
            status_code=400,
            detail="Original Gmail thread ID is missing.",
        )

    original_subject = email_data.get("subject", "")

    if original_subject.lower().startswith("re:"):
        reply_subject = original_subject
    else:
        reply_subject = f"Re: {original_subject}"

    message = EmailMessage()

    message["To"] = recipient_email
    message["Subject"] = reply_subject

    original_message_id = email_data.get("message_id_header", "")
    original_references = email_data.get("references", "")

    if original_message_id:
        message["In-Reply-To"] = original_message_id

        references = original_references.strip()

        if original_message_id not in references:
            references = f"{references} {original_message_id}".strip()

        message["References"] = references

    message.set_content(reply_text)

    encoded_message = base64.urlsafe_b64encode(
        message.as_bytes()
    ).decode("utf-8")

    try:
        sent_message = service.users().messages().send(
            userId="me",
            body={
                "raw": encoded_message,
                "threadId": thread_id,
            },
        ).execute()

        return {
            "success": True,
            "message": "Reply sent successfully!",
            "message_id": sent_message.get("id"),
            "thread_id": sent_message.get("threadId"),
            "recipient": recipient_email,
        }

    except HttpError as exc:
        raise HTTPException(
            status_code=exc.resp.status,
            detail=f"Gmail failed to send the reply: {str(exc)}",
        )

    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to send reply: {str(exc)}",
        )
