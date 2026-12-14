"""Files cited in answers, read from the UC's processed store (Blob container docs-ucN).

A file is served only when the user's search filter (scopes, UC and active status) matches
at least one chunk of that file in the UC's index. File access therefore follows the same
rules as search, and the blob container needs no ACL of its own.

A document viewer server (ONLYOFFICE Document Server) downloads the file itself and cannot send
the user's token. For it, the access check is made when the viewer is opened, and the server gets
a link signed for that one file that expires after CONTENT_LINK_SECONDS.

Frontends that show a file from its URL (POST /content, as in the previous backend) get a read-only
SAS link straight to the blob after the same access check. The storage account has no shared key
access, so the link is signed with a user delegation key of the app's identity.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import mimetypes
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from urllib.parse import quote, urlencode

from azure.core.exceptions import HttpResponseError, ResourceNotFoundError

from backend.shared.acl import _odata_literal, build_search_filter
from backend.shared.models import UserContext
from backend.shared.settings import Settings

logger = logging.getLogger(__name__)

# Shown in the browser; anything else is downloaded so that HTML or SVG never runs in the app's origin
INLINE_TYPES = {"application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp", "text/plain"}
# Types that do not depend on the server's registry: Windows maps .csv to application/vnd.ms-excel,
# and the Linux image on Azure has no Office types (.xlsx came back as application/octet-stream)
CONTENT_TYPES = {
    ".csv": "text/csv",
    ".md": "text/markdown",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
    ".xlsb": "application/vnd.ms-excel.sheet.binary.macroEnabled.12",
    ".xls": "application/vnd.ms-excel",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".ppt": "application/vnd.ms-powerpoint",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".odp": "application/vnd.oasis.opendocument.presentation",
    ".rtf": "application/rtf",
    ".msg": "application/vnd.ms-outlook",
}
# ONLYOFFICE editor type per file extension. PDF and images open in the browser from /content.
ONLYOFFICE_TYPES = {
    **dict.fromkeys(("xlsx", "xlsm", "xls", "xlsb", "ods", "csv"), "cell"),
    **dict.fromkeys(("docx", "doc", "odt", "rtf", "txt", "md"), "word"),
    **dict.fromkeys(("pptx", "ppt", "odp"), "slide"),
}


class ContentNotFound(Exception):
    """The file does not exist or the user may not open it (deliberately the same answer)."""


class ContentLinkUnavailable(Exception):
    """Storage refused the user delegation key, e.g. the app's identity has no Storage Blob Data role."""


@dataclass
class ContentFile:
    name: str
    content_type: str
    size: int
    inline: bool
    chunks: AsyncIterator[bytes]


async def stream(chunks) -> AsyncIterator[bytes]:
    """The chunk iterator of the async Blob SDK also defines __iter__ (it raises), so Quart would
    take it for a sync iterable. A plain async generator is streamed as it should be."""
    async for chunk in chunks:
        yield chunk


def check_path(filepath: str) -> str:
    if (
        not filepath
        or len(filepath) > 1024
        or "\\" in filepath
        or any(ord(c) < 32 for c in filepath)
        or any(part in (".", "..") for part in filepath.split("/"))
    ):
        raise ContentNotFound(filepath)
    return filepath


def content_type_of(name: str) -> str:
    return (
        CONTENT_TYPES.get(PurePosixPath(name).suffix.lower())
        or mimetypes.guess_type(name)[0]
        or "application/octet-stream"
    )


class ContentLinks:
    """HMAC-signed links to one file that expire. The signature covers the filepath and the expiry."""

    def __init__(self, secret: str, seconds: int, clock: Callable[[], float] = time.time):
        self.secret = secret.encode("utf-8")
        self.seconds = seconds
        self.clock = clock

    def _signature(self, filepath: str, expires: int) -> str:
        digest = hmac.new(self.secret, f"{expires}\n{filepath}".encode("utf-8"), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

    def sign(self, filepath: str) -> tuple[int, str]:
        expires = int(self.clock()) + self.seconds
        return expires, self._signature(filepath, expires)

    def verify(self, filepath: str, expires: str, signature: str) -> bool:
        try:
            when = int(expires)
        except (TypeError, ValueError):
            return False
        now = self.clock()
        if not now <= when <= now + self.seconds + 60:  # 60 s for clock skew between instances
            return False
        return hmac.compare_digest(self._signature(filepath, when), signature or "")


class BlobLinks:
    """Read-only SAS links to one blob, signed with a user delegation key. The key is asked for once
    and reused until a new link would outlive it."""

    KEY_LIFETIME = timedelta(hours=1)
    MARGIN = timedelta(minutes=5)  # clock skew between this app and Storage

    def __init__(self, service_client, container: str, seconds: int, clock: Callable[[], float] = time.time):
        self.service_client = service_client
        self.container = container
        self.seconds = seconds
        self.clock = clock
        self._key = None
        self._key_expiry: datetime | None = None
        self._lock = asyncio.Lock()

    async def _delegation_key(self, now: datetime, until: datetime):
        async with self._lock:
            if self._key is None or self._key_expiry < until + self.MARGIN:
                expiry = until + self.KEY_LIFETIME
                self._key = await self.service_client.get_user_delegation_key(now - self.MARGIN, expiry)
                self._key_expiry = expiry
            return self._key

    async def link(self, blob_name: str) -> tuple[str, datetime]:
        from azure.storage.blob import BlobSasPermissions, generate_blob_sas

        now = datetime.fromtimestamp(self.clock(), UTC).replace(microsecond=0)
        expiry = now + timedelta(seconds=self.seconds)
        key = await self._delegation_key(now, expiry)
        content_type = content_type_of(blob_name)
        # Like file_response: HTML and other active types download instead of rendering
        disposition = "inline" if content_type in INLINE_TYPES else "attachment"
        sas = generate_blob_sas(
            account_name=self.service_client.account_name,
            container_name=self.container,
            blob_name=blob_name,
            user_delegation_key=key,
            permission=BlobSasPermissions(read=True),
            start=now - self.MARGIN,
            expiry=expiry,
            content_type=content_type,
            content_disposition=f"{disposition}; filename*=UTF-8''{quote(PurePosixPath(blob_name).name)}",
        )
        base = self.service_client.url.rstrip("/")
        return f"{base}/{quote(self.container)}/{quote(blob_name)}?{sas}", expiry


class ContentService:
    def __init__(
        self,
        settings: Settings,
        search_client,
        container_client,
        clock: Callable[[], float] = time.time,
        *,
        blob_service_client=None,
    ):
        self.settings = settings
        self.search_client = search_client
        self.container_client = container_client
        self.clock = clock
        secret = settings.content_link_secret.get_secret_value() if settings.content_link_secret else ""
        self.links = ContentLinks(secret, settings.content_link_seconds, clock) if secret else None
        self.blob_links = (
            BlobLinks(blob_service_client, settings.content_container, settings.content_link_seconds, clock)
            if blob_service_client is not None
            else None
        )

    def build_filter(self, user: UserContext, filepath: str) -> str:
        s = self.settings
        acl = build_search_filter(
            user,
            knowledge_groups=None,
            share_uc_field=s.search_field_share_uc,
            share_with_field=s.search_field_share_with,
            share_with_is_collection=s.search_field_share_with_is_collection,
            knowledge_group_field=s.search_field_knowledge_group,
            knowledge_group_is_collection=s.search_field_knowledge_group_is_collection,
            status_field=s.search_field_status,
            active_status=s.search_active_status,
            acl_enabled=s.search_acl_enabled,
            owner_department_field=s.search_field_owner_department,
        )
        clause = f"{s.search_field_filepath} eq {_odata_literal(filepath)}"
        return f"{acl} and ({clause})" if acl else clause

    async def is_allowed(self, user: UserContext, filepath: str) -> bool:
        results = await self.search_client.search(
            search_text="*",
            filter=self.build_filter(user, filepath),
            select=[self.settings.search_field_id],
            top=1,
        )
        async for _ in results:
            return True
        return False

    def blob_name(self, filepath: str) -> str:
        prefix = self.settings.content_path_prefix
        if prefix and filepath.startswith(prefix):
            filepath = filepath[len(prefix) :]
        return filepath.lstrip("/")

    async def allowed_blob(self, user: UserContext, filepath: str) -> str:
        check_path(filepath)
        if not await self.is_allowed(user, filepath):
            logger.info("content denied or not indexed user=%s path=%s", user.user_id, filepath)
            raise ContentNotFound(filepath)
        return self.blob_name(filepath)

    async def download(self, filepath: str, name: str) -> ContentFile:
        try:
            downloader = await self.container_client.get_blob_client(name).download_blob()
        except ResourceNotFoundError as exc:
            logger.warning("content indexed but missing in storage path=%s", filepath)
            raise ContentNotFound(filepath) from exc
        content_type = content_type_of(name)
        return ContentFile(
            name=PurePosixPath(name).name,
            content_type=content_type,
            size=downloader.size,
            inline=content_type in INLINE_TYPES,
            chunks=stream(downloader.chunks()),
        )

    async def open(self, user: UserContext, filepath: str) -> ContentFile:
        return await self.download(filepath, await self.allowed_blob(user, filepath))

    async def blob_link(self, user: UserContext, filepath: str) -> dict:
        """A read-only link straight to a cited file in Blob storage, valid for CONTENT_LINK_SECONDS.
        Access is checked as for open(); after that the link alone opens the file until it expires."""
        if self.blob_links is None:
            raise ContentNotFound(filepath)
        name = await self.allowed_blob(user, filepath)
        try:
            await self.container_client.get_blob_client(name).get_blob_properties()
        except ResourceNotFoundError as exc:
            logger.warning("content indexed but missing in storage path=%s", filepath)
            raise ContentNotFound(filepath) from exc
        try:
            url, expires = await self.blob_links.link(name)
        except HttpResponseError as exc:
            logger.warning("user delegation key refused: %s", exc)
            raise ContentLinkUnavailable(filepath) from exc
        return {
            "data": url,  # the field the previous frontend reads
            "url": url,
            "expires": expires.isoformat().replace("+00:00", "Z"),
            "title": PurePosixPath(name).name,
            "content_type": content_type_of(name),
        }

    async def open_link(self, filepath: str, expires: str, signature: str) -> ContentFile:
        """The file of a signed link. The user's access was checked when the link was made."""
        check_path(filepath)
        if self.links is None or not self.links.verify(filepath, expires, signature):
            logger.info("content link rejected path=%s", filepath)
            raise ContentNotFound(filepath)
        return await self.download(filepath, self.blob_name(filepath))

    async def viewer(self, user: UserContext, filepath: str, base_url: str) -> dict:
        """What a viewer needs to open a cited file: a signed link and, when the file type and the
        settings allow it, an ONLYOFFICE editor config signed with the Document Server's secret."""
        if self.links is None:
            raise ContentNotFound(filepath)
        name = await self.allowed_blob(user, filepath)
        try:
            properties = await self.container_client.get_blob_client(name).get_blob_properties()
        except ResourceNotFoundError as exc:
            logger.warning("content indexed but missing in storage path=%s", filepath)
            raise ContentNotFound(filepath) from exc
        expires, signature = self.links.sign(filepath)
        url = f"{base_url.rstrip('/')}/content-link/{quote(filepath)}?" + urlencode(
            {"expires": expires, "signature": signature}
        )
        title = PurePosixPath(name).name
        extension = PurePosixPath(name).suffix.lower().lstrip(".")
        # Changes when the file is replaced, so the Document Server does not show a cached old version
        version = f"{filepath}\n{properties.etag}\n{properties.last_modified}"
        key = hashlib.sha256(version.encode("utf-8")).hexdigest()[:40]
        document_type = ONLYOFFICE_TYPES.get(extension)
        config = None
        secret = self.settings.onlyoffice_jwt_secret
        if document_type and secret:
            import jwt

            config = {
                "documentType": document_type,
                "document": {"fileType": extension, "key": key, "title": title, "url": url},
                "editorConfig": {
                    "mode": "view",
                    "lang": "en",
                    # Named, so the viewer does not ask for a name for collaboration
                    "user": {"id": user.user_id, "name": user.display_name or user.email or user.user_id},
                },
            }
            config["token"] = jwt.encode(
                {**config, "exp": expires}, secret.get_secret_value(), algorithm="HS256"
            )
        return {
            "title": title,
            "file_type": extension,
            "content_type": content_type_of(name),
            "url": url,
            "expires": expires,
            "key": key,
            "document_type": document_type,
            "onlyoffice_url": self.settings.onlyoffice_url.rstrip("/") or None,
            "onlyoffice_config": config,
        }
