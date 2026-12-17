import json
from io import BytesIO
from pathlib import PurePosixPath
from urllib.parse import quote, urlsplit
from zipfile import BadZipFile, ZipFile

import google.auth
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
import requests

from config import OAUTH_CLIENT, OAUTH_TOKEN, ROOT

DOC_MIME = "application/vnd.google-apps.document"
FOLDER_MIME = "application/vnd.google-apps.folder"
DRIVE_API = "https://www.googleapis.com/drive/v3"
DOCS_API = "https://docs.googleapis.com/v1"
SCOPES = (
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/documents.readonly",
)
IMAGE_FORMATS = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp", "GIF": ".gif"}
MAX_IMAGE_BYTES = 30 * 1024 * 1024


class DriveError(RuntimeError):
    pass


def credentials():
    """Prefer existing ADC, using the same read-only approach as the BTG connector."""
    try:
        existing, _ = google.auth.default(scopes=SCOPES)
        return existing
    except google.auth.exceptions.DefaultCredentialsError:
        pass

    try:
        for path in (OAUTH_CLIENT, OAUTH_TOKEN):
            if path.resolve().is_relative_to(ROOT):
                raise DriveError("Store Google OAuth files outside the repository.")
        if OAUTH_TOKEN.is_file():
            saved = json.loads(OAUTH_TOKEN.read_text(encoding="utf-8"))
            if set(saved.get("scopes", ())) != set(SCOPES):
                raise DriveError("The saved OAuth token has unexpected scopes. See the README to sign in again.")
            token = Credentials.from_authorized_user_info(saved, SCOPES)
            if not token.valid:
                token.refresh(Request())
            return token
        if not OAUTH_CLIENT.is_file():
            raise DriveError("Google credentials are unavailable. Set up read-only Google access using the README.")
        flow = InstalledAppFlow.from_client_secrets_file(str(OAUTH_CLIENT), SCOPES)
        token = flow.run_local_server(host="127.0.0.1", port=0, timeout_seconds=180)
        if set(token.granted_scopes or token.scopes or ()) != set(SCOPES):
            raise DriveError("Grant both requested read-only Google scopes, then sign in again.")
        OAUTH_TOKEN.parent.mkdir(parents=True, exist_ok=True)
        temporary = OAUTH_TOKEN.with_suffix(".tmp")
        temporary.write_text(token.to_json(), encoding="utf-8")
        temporary.replace(OAUTH_TOKEN)
        return token
    except (GoogleAuthError, requests.RequestException, OSError, ValueError) as error:
        raise DriveError(f"Google authentication failed ({type(error).__name__}). See the README.") from None


class Drive:
    def __init__(self, session=None):
        self.session = session if session is not None else AuthorizedSession(credentials())

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.session.close()

    def _get(self, service, url, **options):
        try:
            response = self.session.get(url, timeout=(10, 45), **options)
        except (requests.RequestException, GoogleAuthError):
            raise DriveError(f"{service} could not connect or refresh access.") from None
        if not response.ok:
            status = response.status_code
            response.close()
            raise DriveError(f"{service} returned HTTP {status}.")
        return response

    def _json(self, service, url, params):
        with self._get(service, url, params=params) as response:
            try:
                return response.json()
            except ValueError:
                raise DriveError(f"{service} returned invalid JSON.") from None

    def children(self, parent):
        if not parent or not all(char.isalnum() or char in "_-" for char in parent):
            raise DriveError("Invalid Drive folder ID.")
        params = {
            "q": f"'{parent}' in parents and trashed = false",
            "fields": "nextPageToken,incompleteSearch,files(id,name,mimeType)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "pageSize": 100,
        }
        result, seen = [], set()
        while True:
            data = self._json("Google Drive", f"{DRIVE_API}/files", params)
            if data.get("incompleteSearch"):
                raise DriveError("Google Drive returned an incomplete folder listing.")
            result.extend(data.get("files", []))
            token = data.get("nextPageToken")
            if not token:
                return result
            if token in seen:
                raise DriveError("Google Drive returned a repeated folder page.")
            seen.add(token)
            params["pageToken"] = token

    def document(self, document_id):
        return self._json(
            "Google Docs", f"{DOCS_API}/documents/{quote(document_id, safe='')}",
            {"includeTabsContent": "true", "suggestionsViewMode": "PREVIEW_WITHOUT_SUGGESTIONS"},
        )

    def export_infographic(self, document_id):
        url = f"{DRIVE_API}/files/{quote(document_id, safe='')}/export"
        with self._get("Google Drive", url, params={"mimeType": "application/zip"}) as response:
            try:
                with ZipFile(BytesIO(response.content)) as archive:
                    extensions = set(IMAGE_FORMATS.values()) | {".jpeg"}
                    images = [
                        entry for entry in archive.infolist()
                        if not entry.is_dir() and PurePosixPath(entry.filename).suffix.lower() in extensions
                    ]
                    if len(images) != 1 or images[0].file_size > MAX_IMAGE_BYTES:
                        raise DriveError("The infographic export must contain one supported image.")
                    return archive.read(images[0])
            except (BadZipFile, RuntimeError, NotImplementedError) as error:
                if isinstance(error, DriveError):
                    raise
                raise DriveError("Google Drive returned an invalid infographic ZIP.") from None


def fetch_image(uri):
    # The Docs content URI is already signed. Never send Google credentials to it or log it.
    url = urlsplit(uri or "")
    host = url.hostname or ""
    if url.scheme != "https" or (host != "docs.google.com" and not host.endswith(".googleusercontent.com")):
        raise DriveError("Google Docs did not return a supported infographic URL.")
    try:
        with requests.get(uri, timeout=(10, 45), stream=True) as response:
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_content(chunk_size=256 * 1024):
                data.extend(chunk)
                if len(data) > MAX_IMAGE_BYTES:
                    raise DriveError("The infographic exceeded the image size limit.")
            return bytes(data)
    except requests.RequestException:
        raise DriveError("The signed Google Docs image download failed.") from None
