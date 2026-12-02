"""Connector registry."""
from typing import Dict

from .authenticated_web import AuthenticatedWeb
from .base import Connector, Context, DocRef, RawDocument
from .email_imap import Email
from .ftp import Ftp
from .google_drive import GoogleDrive
from .local_folder import LocalFolder
from .public_web import PublicWeb
from .sql_source import SqlSource
from .webdav import WebDav

CONNECTORS = {c.type: c for c in (LocalFolder, PublicWeb, AuthenticatedWeb, WebDav, Ftp, GoogleDrive, Email, SqlSource)}


def get_connector(source: dict, ctx: Context) -> Connector:
    try:
        cls = CONNECTORS[source["type"]]
    except KeyError:
        raise ValueError("unknown source type %r" % source.get("type"))
    return cls(source, ctx)


def capabilities(ctx: Context = None) -> Dict[str, dict]:
    return {t: cls.capability() for t, cls in CONNECTORS.items()}


__all__ = ["CONNECTORS", "Connector", "Context", "DocRef", "RawDocument", "get_connector", "capabilities"]
