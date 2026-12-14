import base64
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, unquote, urlsplit

from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from azure.storage.blob import UserDelegationKey

from backend.shared.content import BlobLinks, ContentService
from backend.shared.settings import Settings
from tests.uc01_chat.test_app import make_app

PDF = "UC-02/UC-02-9/documents/ระเบียบการลา.pdf"
PDF_BYTES = b"%PDF-1.7 test content"


class FakeResults:
    def __init__(self, docs):
        self.docs = docs

    def __aiter__(self):
        return self._iter()

    async def _iter(self):
        for doc in self.docs:
            yield doc


class FakeSearchClient:
    """Returns a hit when the filter names one of the indexed paths; records every filter."""

    def __init__(self, indexed_paths):
        self.indexed_paths = indexed_paths
        self.filters = []

    async def search(self, **kwargs):
        self.filters.append(kwargs["filter"])
        hit = any(f"filepath eq '{p}'" in kwargs["filter"] for p in self.indexed_paths)
        return FakeResults([{"id": "c1"}] if hit else [])


class SdkChunks:
    """Like the chunk iterator of azure.storage.blob.aio: async only, but it also defines __iter__."""

    def __init__(self, data: bytes):
        self.data = data
        self.position = 0

    def __iter__(self):
        raise TypeError("Async stream must be iterated asynchronously.")

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.position >= len(self.data):
            raise StopAsyncIteration
        chunk = self.data[self.position : self.position + 8]
        self.position += 8
        return chunk


class FakeDownloader:
    def __init__(self, data: bytes):
        self.data = data
        self.size = len(data)

    def chunks(self):
        return SdkChunks(self.data)


class FakeBlob:
    def __init__(self, files, name):
        self.files = files
        self.name = name

    async def download_blob(self):
        if self.name not in self.files:
            raise ResourceNotFoundError("The specified blob does not exist.")
        return FakeDownloader(self.files[self.name])

    async def get_blob_properties(self):
        if self.name not in self.files:
            raise ResourceNotFoundError("The specified blob does not exist.")
        data = self.files[self.name]
        return SimpleNamespace(etag=f'"0x{len(data):X}"', last_modified="2026-12-01T00:00:00Z", size=len(data))


class FakeContainer:
    def __init__(self, files):
        self.files = files
        self.requested = []

    def get_blob_client(self, name):
        self.requested.append(name)
        return FakeBlob(self.files, name)


class FakeBlobService:
    """Gives user delegation keys like azure.storage.blob.aio.BlobServiceClient and records each request."""

    account_name = "stdevtest"
    url = "https://stdevtest.blob.core.windows.net/"

    def __init__(self, refuse: bool = False):
        self.refuse = refuse
        self.key_requests = []

    async def get_user_delegation_key(self, key_start_time, key_expiry_time, **kwargs):
        if self.refuse:
            raise HttpResponseError("This request is not authorized to perform this operation using this permission.")
        self.key_requests.append((key_start_time, key_expiry_time))
        key = UserDelegationKey()
        key.signed_oid = "11111111-1111-1111-1111-111111111111"
        key.signed_tid = "22222222-2222-2222-2222-222222222222"
        key.signed_start = key_start_time.strftime("%Y-%m-%dT%H:%M:%SZ")
        key.signed_expiry = key_expiry_time.strftime("%Y-%m-%dT%H:%M:%SZ")
        key.signed_service = "b"
        key.signed_version = "2025-11-05"
        key.value = base64.b64encode(b"k" * 32).decode("ascii")
        return key


def content_factory(indexed_paths, files, holder=None, blob_service=None):
    def build(settings: Settings) -> ContentService:
        service = ContentService(
            settings, FakeSearchClient(indexed_paths), FakeContainer(files), blob_service_client=blob_service
        )
        if holder is not None:
            holder.append(service)
        return service

    return build


def url(path: str) -> str:
    return "/content/" + quote(path)


async def test_allowed_file_is_streamed_inline():
    holder = []
    app, _ = make_app(content=content_factory([PDF], {PDF: PDF_BYTES}, holder))
    async with app.test_app():
        response = await app.test_client().get(url(PDF))
        assert response.status_code == 200
        assert await response.get_data() == PDF_BYTES
    assert response.mimetype == "application/pdf"
    assert response.headers["Content-Disposition"].startswith("inline; filename*=UTF-8''")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    search_filter = holder[0].search_client.filters[0]
    assert "UC-02-9" in search_filter and "share_uc" in search_filter and "document_status eq 'active'" in search_filter


async def test_file_outside_user_scope_is_not_found():
    holder = []
    app, _ = make_app(content=content_factory([], {PDF: PDF_BYTES}, holder))
    async with app.test_app():
        response = await app.test_client().get(url(PDF))
        assert response.status_code == 404
    assert holder[0].container_client.requested == []  # storage is never touched


async def test_indexed_file_missing_in_storage_is_not_found():
    app, _ = make_app(content=content_factory([PDF], {}))
    async with app.test_app():
        response = await app.test_client().get(url(PDF))
        assert response.status_code == 404


async def test_path_traversal_is_rejected_before_search():
    holder = []
    app, _ = make_app(content=content_factory(["../secret.pdf"], {}, holder))
    async with app.test_app():
        response = await app.test_client().get("/content/a/%2E%2E/secret.pdf")
        assert response.status_code == 404
    assert holder[0].search_client.filters == []


async def test_html_is_downloaded_not_rendered():
    page = "UC-02/UC-02-9/documents/report.html"
    app, _ = make_app(content=content_factory([page], {page: b"<script>alert(1)</script>"}))
    async with app.test_app():
        response = await app.test_client().get(url(page))
        assert response.status_code == 200
    assert response.headers["Content-Disposition"].startswith("attachment;")


async def test_user_without_scope_gets_403():
    app, _ = make_app(
        content=content_factory([PDF], {PDF: PDF_BYTES}), uc_code="UC-03", dev_department_code="20401234"
    )
    async with app.test_app():
        response = await app.test_client().get(url(PDF))
        assert response.status_code == 403


async def test_content_not_configured_returns_404():
    app, _ = make_app()
    async with app.test_app():
        response = await app.test_client().get(url(PDF))
        assert response.status_code == 404


def test_check_path_rejects_unsafe_paths():
    import pytest

    from backend.shared.content import ContentNotFound, check_path

    for bad in ["", "a/../b.pdf", "../b.pdf", "a\\b.pdf", "a/./b.pdf", "a\nb.pdf"]:
        with pytest.raises(ContentNotFound):
            check_path(bad)
    assert check_path(PDF) == PDF


def test_filter_escapes_quotes_and_prefix_is_removed(user):
    settings = Settings(_env_file=None, uc_code="UC-02", content_path_prefix="docs-uc2/")
    service = ContentService(settings, None, None)
    assert "filepath eq 'O''Neil.pdf'" in service.build_filter(user, "O'Neil.pdf")
    assert service.blob_name("docs-uc2/UC-02/a.pdf") == "UC-02/a.pdf"


CSV = "UC-02/UC-02-9/documents/ยอดขาย 2563.csv"
CSV_BYTES = "ประเภท,ปริมาณ\nDaughter,87745\n".encode("utf-8")
LINKS = dict(content_link_secret="link-test-secret", content_link_base_url="http://host.docker.internal:50505")


async def test_csv_is_served_as_text_csv():
    app, _ = make_app(content=content_factory([CSV], {CSV: CSV_BYTES}))
    async with app.test_app():
        response = await app.test_client().get(url(CSV))
    assert response.mimetype == "text/csv"
    assert response.headers["Content-Disposition"].startswith("attachment;")


def test_office_files_get_their_type_where_the_server_does_not_know_it(monkeypatch):
    import mimetypes

    from backend.shared.content import content_type_of

    monkeypatch.setattr(mimetypes, "guess_type", lambda *args, **kwargs: (None, None))  # like the Linux image on Azure
    assert content_type_of("รายงาน/202609.xlsx") == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert content_type_of("a/Report.XLSM") == "application/vnd.ms-excel.sheet.macroEnabled.12"
    assert content_type_of("a/b.docx").endswith("wordprocessingml.document")
    assert content_type_of("a/b.pptx").endswith("presentationml.presentation")
    assert content_type_of("a/b.odp") == "application/vnd.oasis.opendocument.presentation"
    assert content_type_of("a/b.unknown") == "application/octet-stream"


async def test_spreadsheet_link_and_download_carry_the_spreadsheet_type(monkeypatch):
    import mimetypes

    monkeypatch.setattr(mimetypes, "guess_type", lambda *args, **kwargs: (None, None))
    sheet = "UC-02/UC-02-9/documents/202609.xlsx"
    app, _ = make_app(
        content=content_factory([sheet], {sheet: b"PK\x03\x04"}, blob_service=FakeBlobService()), content_container="docs-uc2"
    )
    async with app.test_app():
        client = app.test_client()
        download = await client.get(url(sheet))
        body = await (await client.post("/content", json={"citation": sheet})).get_json()
    xlsx = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert download.mimetype == xlsx and download.headers["Content-Disposition"].startswith("attachment;")
    assert body["content_type"] == xlsx
    query = parse_qs(urlsplit(body["url"]).query)
    assert query["rsct"] == [xlsx] and query["rscd"][0].startswith("attachment;")


async def test_viewer_gets_a_signed_link_and_an_onlyoffice_config():
    import jwt

    app, _ = make_app(
        content=content_factory([CSV], {CSV: CSV_BYTES}), onlyoffice_url="http://localhost:8080/",
        onlyoffice_jwt_secret="onlyoffice-test-secret", **LINKS,
    )
    async with app.test_app():
        client = app.test_client()
        response = await client.get("/content-viewer/" + quote(CSV))
        assert response.status_code == 200
        body = await response.get_json()
        link = urlsplit(body["url"])
        assert f"{link.scheme}://{link.netloc}" == "http://host.docker.internal:50505"
        # the viewer server has no user token: the signed link alone opens the file
        file = await client.get(f"{link.path}?{link.query}", headers={"Authorization": ""})
        assert file.status_code == 200 and await file.get_data() == CSV_BYTES
        assert file.headers["Content-Disposition"].startswith("attachment;")
    assert body["file_type"] == "csv" and body["document_type"] == "cell" and body["content_type"] == "text/csv"
    assert body["onlyoffice_url"] == "http://localhost:8080"
    config = body["onlyoffice_config"]
    assert config["document"] == {"fileType": "csv", "key": body["key"], "title": "ยอดขาย 2563.csv", "url": body["url"]}
    assert config["editorConfig"]["mode"] == "view"
    assert config["editorConfig"]["user"] == {"id": "dev-user", "name": "Dev User"}  # no name prompt in the viewer
    claims = jwt.decode(config["token"], "onlyoffice-test-secret", algorithms=["HS256"])
    assert claims["document"]["url"] == body["url"] and claims["exp"] == body["expires"]
    assert len(body["key"]) <= 128 and body["key"].isalnum()


async def test_signed_link_is_bound_to_its_file_and_expires():
    clock = [1_000_000.0]
    holder = []

    def build(settings):
        service = ContentService(
            settings, FakeSearchClient([CSV, PDF]), FakeContainer({CSV: CSV_BYTES, PDF: PDF_BYTES}),
            clock=lambda: clock[0],
        )
        holder.append(service)
        return service

    app, _ = make_app(content=build, **LINKS)
    async with app.test_app():
        client = app.test_client()
        body = await (await client.get("/content-viewer/" + quote(CSV))).get_json()
        query = parse_qs(urlsplit(body["url"]).query)
        expires, signature = query["expires"][0], query["signature"][0]
        holder[0].container_client.requested.clear()

        async def status(path, expires=expires, signature=signature):
            return (await client.get(f"/content-link/{quote(path)}?expires={expires}&signature={signature}")).status_code

        assert await status(CSV) == 200
        assert await status(PDF) == 404  # another file
        assert await status(CSV, expires=str(int(expires) + 600)) == 404  # changed expiry
        assert await status(CSV, signature=signature[:-2] + "AA") == 404
        assert await status(CSV, signature="") == 404
        assert await status(CSV, expires="x") == 404
        clock[0] += 301
        assert await status(CSV) == 404  # expired
    assert holder[0].container_client.requested == [holder[0].blob_name(CSV)]  # only the valid link read storage


async def test_viewer_checks_access_and_configuration():
    app, _ = make_app(content=content_factory([], {CSV: CSV_BYTES}), **LINKS)
    async with app.test_app():
        assert (await app.test_client().get("/content-viewer/" + quote(CSV))).status_code == 404
    app, _ = make_app(content=content_factory([CSV], {CSV: CSV_BYTES}))  # no link secret
    async with app.test_app():
        client = app.test_client()
        assert (await client.get("/content-viewer/" + quote(CSV))).status_code == 404
        assert (await client.get("/content-link/" + quote(CSV) + "?expires=1&signature=x")).status_code == 404


async def test_pdf_and_missing_onlyoffice_secret_get_no_editor_config():
    app, _ = make_app(
        content=content_factory([PDF, CSV], {PDF: PDF_BYTES, CSV: CSV_BYTES}),
        onlyoffice_jwt_secret="onlyoffice-test-secret", **LINKS,
    )
    async with app.test_app():
        pdf = await (await app.test_client().get("/content-viewer/" + quote(PDF))).get_json()
    assert pdf["document_type"] is None and pdf["onlyoffice_config"] is None  # PDF opens from /content
    app, _ = make_app(content=content_factory([CSV], {CSV: CSV_BYTES}), **LINKS)
    async with app.test_app():
        csv = await (await app.test_client().get("/content-viewer/" + quote(CSV))).get_json()
    assert csv["document_type"] == "cell" and csv["onlyoffice_config"] is None and csv["url"]


async def test_key_changes_when_the_file_is_replaced():
    files = {CSV: CSV_BYTES}
    app, _ = make_app(content=content_factory([CSV], files), **LINKS)
    async with app.test_app():
        client = app.test_client()
        first = (await (await client.get("/content-viewer/" + quote(CSV))).get_json())["key"]
        files[CSV] = CSV_BYTES + b"Mother,20\n"
        second = (await (await client.get("/content-viewer/" + quote(CSV))).get_json())["key"]
    assert first != second


# POST /content: the previous backend's contract, {"citation": filepath} -> {"data": link}
BLOB = dict(content_container="docs-uc2")


def sas_of(link: str) -> dict:
    return {k: v[0] for k, v in parse_qs(urlsplit(link).query).items()}


async def test_post_content_gives_a_read_only_link_straight_to_the_blob():
    holder, blob_service = [], FakeBlobService()
    app, _ = make_app(content=content_factory([PDF], {PDF: PDF_BYTES}, holder, blob_service), **BLOB)
    async with app.test_app():
        client = app.test_client()
        before = datetime.now(UTC)
        response = await client.post("/content", json={"citation": PDF})
        assert response.status_code == 200
        body = await response.get_json()
        again = await (await client.post("/content", json={"citation": PDF})).get_json()
    assert body["data"] == body["url"]  # the previous frontend reads data
    link = urlsplit(body["url"])
    assert f"{link.scheme}://{link.netloc}" == "https://stdevtest.blob.core.windows.net"
    assert unquote(link.path) == "/docs-uc2/" + PDF
    sas = sas_of(body["url"])
    assert sas["sp"] == "r" and sas["sr"] == "b"  # read only, this one blob
    assert sas["skoid"] == "11111111-1111-1111-1111-111111111111" and sas["sig"]  # user delegation SAS
    assert sas["rsct"] == "application/pdf"
    assert sas["rscd"] == "inline; filename*=UTF-8''" + quote("ระเบียบการลา.pdf")
    assert sas["se"] == body["expires"]
    lifetime = datetime.fromisoformat(body["expires"].replace("Z", "+00:00")) - before
    assert timedelta(seconds=290) < lifetime <= timedelta(seconds=301)  # CONTENT_LINK_SECONDS = 300
    assert body["title"] == "ระเบียบการลา.pdf" and body["content_type"] == "application/pdf"
    assert again["url"].startswith("https://") and len(blob_service.key_requests) == 1  # the key is reused
    assert "share_uc" in holder[0].search_client.filters[0]  # same access check as GET /content


async def test_post_content_link_downloads_files_that_are_not_shown_inline():
    app, _ = make_app(content=content_factory([CSV], {CSV: CSV_BYTES}, blob_service=FakeBlobService()), **BLOB)
    async with app.test_app():
        body = await (await app.test_client().post("/content", json={"citation": CSV})).get_json()
    sas = sas_of(body["url"])
    assert sas["rsct"] == "text/csv" and sas["rscd"].startswith("attachment; filename*=UTF-8''")


async def test_post_content_checks_access_before_making_a_link():
    blob_service = FakeBlobService()
    holder = []
    app, _ = make_app(content=content_factory([], {PDF: PDF_BYTES}, holder, blob_service), **BLOB)
    async with app.test_app():
        response = await app.test_client().post("/content", json={"citation": PDF})
        assert response.status_code == 404  # outside the user's scopes: same answer as a missing file
    assert holder[0].container_client.requested == [] and blob_service.key_requests == []

    app, _ = make_app(content=content_factory([PDF], {}, blob_service=blob_service), **BLOB)
    async with app.test_app():
        assert (await app.test_client().post("/content", json={"citation": PDF})).status_code == 404  # not in storage
    assert blob_service.key_requests == []

    app, _ = make_app(
        content=content_factory([PDF], {PDF: PDF_BYTES}, blob_service=blob_service), uc_code="UC-03",
        dev_department_code="20401234", **BLOB,
    )
    async with app.test_app():
        assert (await app.test_client().post("/content", json={"citation": PDF})).status_code == 403


async def test_post_content_needs_a_citation_and_link_settings():
    app, _ = make_app(content=content_factory([PDF], {PDF: PDF_BYTES}, blob_service=FakeBlobService()), **BLOB)
    async with app.test_app():
        client = app.test_client()
        for body in ({}, {"citation": ""}, {"citation": "  "}, {"citation": 5}, ["x"]):
            assert (await client.post("/content", json=body)).status_code == 400, body
        assert (await client.post("/content", data="citation=x")).status_code == 400
        assert (await client.post("/content", json={"citation": "a/../b.pdf"})).status_code == 404

    app, _ = make_app(content=content_factory([PDF], {PDF: PDF_BYTES}), **BLOB)  # no blob service client
    async with app.test_app():
        assert (await app.test_client().post("/content", json={"citation": PDF})).status_code == 404


async def test_post_content_reports_a_refused_delegation_key():
    app, _ = make_app(content=content_factory([PDF], {PDF: PDF_BYTES}, blob_service=FakeBlobService(refuse=True)), **BLOB)
    async with app.test_app():
        response = await app.test_client().post("/content", json={"citation": PDF})
        assert response.status_code == 503
        assert "ลิงก์" in (await response.get_json())["error"]


async def test_delegation_key_is_renewed_before_a_link_would_outlive_it():
    clock = [1_000_000.0]
    blob_service = FakeBlobService()
    links = BlobLinks(blob_service, "docs-uc2", 300, clock=lambda: clock[0])
    await links.link(PDF)
    clock[0] += 50 * 60  # the key (1 h past the first link's expiry) still covers a new link
    await links.link(PDF)
    assert len(blob_service.key_requests) == 1
    clock[0] += 8 * 60
    _, expiry = await links.link(PDF)
    assert len(blob_service.key_requests) == 2
    start, key_expiry = blob_service.key_requests[-1]
    assert start < datetime.fromtimestamp(clock[0], UTC) and key_expiry > expiry
