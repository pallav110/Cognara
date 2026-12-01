"""Build MongoDB client URIs, including credential injection for SRV hosts."""

from __future__ import annotations

import urllib.parse
from dataclasses import dataclass
from typing import Optional
from urllib.parse import unquote, urlparse, urlunparse


@dataclass(frozen=True)
class MongoHostParts:
    """Hostname plus optional URI-derived fields when ``host`` is a Mongo URI."""

    host: str
    port: Optional[int] = None
    database: str = ""
    username: str = ""
    password: str = ""


def split_mongo_host(host: str) -> MongoHostParts:
    """Return hostname (and URI extras) when ``host`` is ``mongodb://`` / ``mongodb+srv://``.

    Spice ``mongodb_host`` must be a hostname. A full URI pasted as host nests
    ``@`` inside the constructed connection string and the driver rejects it as
    an unencoded password.
    """
    host_text = str(host or "").strip()
    if not host_text:
        return MongoHostParts(host="localhost")
    if not (
        host_text.startswith("mongodb://") or host_text.startswith("mongodb+srv://")
    ):
        return MongoHostParts(host=host_text)

    parsed = urlparse(host_text)
    hostname = (parsed.hostname or "").strip()
    if not hostname:
        return MongoHostParts(host=host_text)

    db = (parsed.path or "").lstrip("/")
    if "/" in db:
        db = db.split("/", 1)[0]
    return MongoHostParts(
        host=hostname,
        port=parsed.port,
        database=db,
        username=unquote(parsed.username) if parsed.username else "",
        password=unquote(parsed.password) if parsed.password else "",
    )


def build_mongo_connection_string(
    *,
    host: str,
    port: int | None = None,
    database: str = "",
    username: str = "",
    password: str = "",
    auth_source: str = "admin",
) -> str:
    """Return a Mongo URI. Inject user/pass when host is a URI with no userinfo."""
    host_text = str(host or "").strip()
    user = str(username or "").strip()
    raw_pass = str(password or "")
    db_name = str(database or "").strip()
    auth_db = str(auth_source or "admin").strip() or "admin"

    if host_text.startswith("mongodb://") or host_text.startswith("mongodb+srv://"):
        return _inject_mongo_uri_credentials(
            host_text,
            username=user,
            password=raw_pass,
        )

    port_str = f":{int(port)}" if port is not None else ""
    if not user:
        return f"mongodb://{host_text}{port_str}/{db_name}"
    safe_user = urllib.parse.quote_plus(user)
    safe_pass = urllib.parse.quote_plus(raw_pass)
    return (
        f"mongodb://{safe_user}:{safe_pass}@{host_text}{port_str}/"
        f"{db_name}?authSource={auth_db}"
    )


def _inject_mongo_uri_credentials(uri: str, *, username: str, password: str) -> str:
    if not username:
        return uri
    parsed = urlparse(uri)
    if parsed.username:
        return uri
    hostname = parsed.hostname
    if not hostname:
        return uri
    safe_user = urllib.parse.quote_plus(username)
    safe_pass = urllib.parse.quote_plus(password)
    if parsed.port:
        netloc = f"{safe_user}:{safe_pass}@{hostname}:{parsed.port}"
    else:
        netloc = f"{safe_user}:{safe_pass}@{hostname}"
    path = parsed.path if parsed.path else ""
    return urlunparse(
        (parsed.scheme, netloc, path, parsed.params, parsed.query, parsed.fragment)
    )
