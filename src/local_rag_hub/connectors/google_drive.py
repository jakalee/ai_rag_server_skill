"""google_drive: Drive API v3 adapter. OAuth token JSON lives in the CredentialStore only."""
import datetime
import json
from typing import Iterator, Optional

import httpx

from ..errors import AuthError, ConnectorError
from .base import Connector, DocRef, RawDocument

API = "https://www.googleapis.com/drive/v3"
TOKEN_URL = "https://oauth2.googleapis.com/token"
FOLDER = "application/vnd.google-apps.folder"
EXPORTS = {  # google native type -> (export mime, extension)
    "application/vnd.google-apps.document": ("text/plain", ".txt"),
    "application/vnd.google-apps.presentation": ("text/plain", ".txt"),
    "application/vnd.google-apps.spreadsheet": ("text/csv", ".csv"),
}


def _parse_rfc3339(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class GoogleDrive(Connector):
    type = "google_drive"
    origin = "drive"

    def _cred(self) -> dict:
        cred = self.credential_json()
        if not cred:
            raise ConnectorError("no OAuth credential configured for this Google Drive source (set credential_id)")
        if not (cred.get("access_token") or cred.get("refresh_token")):
            raise ConnectorError("credential has neither access_token nor refresh_token")
        return cred

    def test_connection(self) -> dict:
        if not self.source.get("credential_id"):
            return self.fail("not configured: a credential holding the OAuth token is required", status="not_configured")
        try:
            self._cred()
            client = self.ctx.http(verify=True)
            resp = self._call(client, "GET", API + "/about", params={"fields": "user(displayName)"})
        except ConnectorError as e:
            return self.fail(str(e), status="error")
        except Exception as e:
            return self.fail("request failed: %s" % type(e).__name__, status="unreachable")
        if resp.status_code >= 400:
            return self.fail("Drive API answered HTTP %d" % resp.status_code, status="http_error")
        return self.ok("Drive API reachable with the stored token")

    # ---- authenticated call with one refresh retry
    def _call(self, client, method, url, **kw):
        cred = self._cred()
        resp = client.request(method, url, headers={"Authorization": "Bearer %s" % cred.get("access_token", "")}, **kw)
        if resp.status_code == 401 and cred.get("refresh_token") and cred.get("client_id") and cred.get("client_secret"):
            tok = client.post(TOKEN_URL, data={"grant_type": "refresh_token", "refresh_token": cred["refresh_token"],
                                               "client_id": cred["client_id"], "client_secret": cred["client_secret"]})
            if tok.status_code != 200 or not tok.json().get("access_token"):
                raise AuthError("OAuth token refresh failed (HTTP %d): re-authorize this source" % tok.status_code)
            cred["access_token"] = tok.json()["access_token"]
            if self.ctx.credentials is not None:
                self.ctx.credentials.rotate(self.source["credential_id"], json.dumps(cred))
            resp = client.request(method, url, headers={"Authorization": "Bearer %s" % cred["access_token"]}, **kw)
        return resp

    def _list(self, client, q: str):
        token = None
        while True:
            params = {"q": q, "pageSize": 100, "fields":
                      "nextPageToken,incompleteSearch,files(id,name,mimeType,modifiedTime,md5Checksum,version,size,owners(displayName),webViewLink)"}
            if token:
                params["pageToken"] = token
            resp = self._call(client, "GET", API + "/files", params=params)
            if resp.status_code == 401:
                raise AuthError("Drive authorization failed (HTTP 401): token expired or revoked")
            if resp.status_code >= 400:
                raise ConnectorError("Drive list failed: HTTP %d" % resp.status_code)
            body = resp.json()
            if body.get("incompleteSearch"):
                self.complete_inventory = False
            for f in body.get("files", []):
                yield f
            token = body.get("nextPageToken")
            if not token:
                return

    def discover(self) -> Iterator[DocRef]:
        self._cred()
        client = self._client = self.ctx.http(verify=True)
        self._files = {}
        self.complete_inventory = True
        max_depth = int(self.config.get("max_depth", 5))
        if self.config.get("query"):
            roots = [(self.config["query"], 0)]
        else:
            roots = [("'%s' in parents and trashed=false" % self.config["folder_id"], 0)]
        stack = list(roots)
        while stack:
            q, depth = stack.pop()
            for f in self._list(client, q):
                mime = f.get("mimeType", "")
                if mime == FOLDER:
                    if depth < max_depth:
                        stack.append(("'%s' in parents and trashed=false" % f["id"], depth + 1))
                    continue
                if mime in EXPORTS:
                    name = f["name"] + EXPORTS[mime][1]
                elif mime.startswith("application/vnd.google-apps."):
                    continue
                else:
                    name = f["name"]
                if not self.name_allowed(name):
                    continue
                size = int(f["size"]) if str(f.get("size", "")).isdigit() else None
                if size is not None and size > self.max_bytes():
                    continue
                loc = f.get("webViewLink") or "https://drive.google.com/file/d/%s/view" % f["id"]
                owners = f.get("owners") or []
                self._files[loc] = (f, name, mime)
                yield DocRef(location=loc, name=name, size=size, modified_at=_parse_rfc3339(f.get("modifiedTime")),
                             fingerprint=":".join(str(f.get(key, "")) for key in ("id", "modifiedTime", "md5Checksum", "version"))
                             if any(f.get(key) for key in ("modifiedTime", "md5Checksum", "version")) else "",
                             extra={"author": owners[0].get("displayName", "") if owners else ""})

    def fetch(self, ref: DocRef) -> RawDocument:
        f, name, mime = self._files[ref.location]
        if mime in EXPORTS:
            resp = self._call(self._client, "GET", "%s/files/%s/export" % (API, f["id"]), params={"mimeType": EXPORTS[mime][0]})
        else:
            resp = self._call(self._client, "GET", "%s/files/%s" % (API, f["id"]), params={"alt": "media"})
        if resp.status_code == 401:
            raise AuthError("Drive authorization failed")
        if resp.status_code != 200:
            raise ConnectorError("Drive download of %s failed: HTTP %d" % (name, resp.status_code))
        return RawDocument(location=ref.location, name=name, data=resp.content, modified_at=ref.modified_at,
                           author=ref.extra.get("author", ""), origin="drive",
                           meta={"drive_id": f["id"], "mime": mime, "http_status": 200, "tls_verified": True})

    def close(self):
        if hasattr(self, "_client"):
            self._client.close()
