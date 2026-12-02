"""Chunked EEG upload drafts: parts are encrypted on arrival and assembled once."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException, UploadFile
from sqlmodel import Session, SQLModel, create_engine
from starlette.requests import Request

from backend.app.api.uploads import complete_chunked_upload, upload_draft_part
from backend.app.core.config import MAX_PENDING_DRAFT_BYTES, UPLOAD_PART_BYTES
from backend.app.core.middleware import RequestBodyLimitMiddleware
from backend.app.database.repository import get_upload_draft
from backend.app.main import app
from backend.app.services.session_service import (
    UploadDraftStateError,
    cleanup_expired_drafts,
    complete_chunked_upload_draft,
    create_chunked_upload_draft,
    finalize_upload_draft,
    receive_upload_draft_part,
)
from backend.app.services.storage_service import (
    DraftPartError,
    IncompleteDraftError,
    SessionStorage,
    StorageError,
)

PAYLOAD = b"PK\x03\x04SYNTHETIC-CHUNKED-ARCHIVE-0123456789"  # 40 synthetic bytes
PART_BYTES = 16  # parts of 16, 16 and 8 bytes


def part_upload(data: bytes) -> UploadFile:
    return UploadFile(filename="recordings.zip.part", file=io.BytesIO(data))


def parts_of(data: bytes, size: int = PART_BYTES) -> list[bytes]:
    return [data[start : start + size] for start in range(0, len(data), size)]


class ChunkedDraftServiceTests(unittest.TestCase):
    storage_key = b"c" * 32

    def setUp(self) -> None:
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
        self.addCleanup(self.engine.dispose)
        SQLModel.metadata.create_all(self.engine)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.storage = SessionStorage(Path(directory.name) / "sessions", self.storage_key)
        self.db = Session(self.engine)
        self.addCleanup(self.db.close)

    def _start(self, owner: int = 7, total: int = len(PAYLOAD), expires_in: timedelta = timedelta(minutes=30)):
        return asyncio.run(
            create_chunked_upload_draft(
                self.db,
                self.storage,
                total,
                datetime.now(timezone.utc) + expires_in,
                owner,
                part_bytes=PART_BYTES,
            )
        )

    def _send(self, draft_id: str, index: int, data: bytes, owner: int = 7) -> None:
        asyncio.run(
            receive_upload_draft_part(
                self.db, self.storage, draft_id, index, part_upload(data), owner
            )
        )

    def _all_stored_bytes(self) -> bytes:
        return b"".join(
            path.read_bytes() for path in self.storage.root.rglob("*") if path.is_file()
        )

    def test_parts_in_any_order_assemble_into_a_finalizable_encrypted_draft(self) -> None:
        draft, part_count = self._start()
        self.assertEqual(part_count, 3)
        chunks = parts_of(PAYLOAD)
        for index in (2, 0, 1):
            self._send(draft.draft_id, index, chunks[index])

        # Only ciphertext is on disk while parts wait for assembly.
        for chunk in chunks:
            self.assertNotIn(chunk, self._all_stored_bytes())

        completed = complete_chunked_upload_draft(self.db, self.storage, draft.draft_id, 7)
        self.assertTrue(completed.encrypted_path)
        draft_root = self.storage.root / "_drafts" / draft.draft_id
        self.assertFalse((draft_root / "parts").exists())
        self.assertFalse((draft_root / "manifest.json").exists())
        self.assertNotIn(PAYLOAD, self._all_stored_bytes())

        # Completing twice is harmless.
        again = complete_chunked_upload_draft(self.db, self.storage, draft.draft_id, 7)
        self.assertEqual(again.encrypted_path, completed.encrypted_path)

        session = finalize_upload_draft(
            self.db, self.storage, draft.draft_id, "metadata-scrub", owner_user_id=7
        ).session
        plaintext = self.storage.materialize_archive(session.session_id, Path(session.original_path))
        try:
            self.assertEqual(plaintext.read_bytes(), PAYLOAD)
        finally:
            plaintext.unlink()

    def test_missing_part_blocks_completion_and_finalize(self) -> None:
        draft, _ = self._start()
        chunks = parts_of(PAYLOAD)
        self._send(draft.draft_id, 0, chunks[0])
        self._send(draft.draft_id, 2, chunks[2])

        with self.assertRaises(IncompleteDraftError):
            complete_chunked_upload_draft(self.db, self.storage, draft.draft_id, 7)
        with self.assertRaises(UploadDraftStateError):
            finalize_upload_draft(self.db, self.storage, draft.draft_id, "metadata-scrub", owner_user_id=7)
        self.assertFalse(self.storage.draft_path(draft.draft_id).exists())

    def test_parts_must_match_the_declared_layout(self) -> None:
        draft, _ = self._start()
        chunks = parts_of(PAYLOAD)
        with self.assertRaises(DraftPartError):
            self._send(draft.draft_id, 0, chunks[0][:-1])  # too short
        with self.assertRaises(DraftPartError):
            self._send(draft.draft_id, 2, chunks[2] + b"x")  # too long
        with self.assertRaises(DraftPartError):
            self._send(draft.draft_id, 3, b"x")  # beyond the last part
        parts_dir = self.storage.root / "_drafts" / draft.draft_id / "parts"
        self.assertEqual(list(parts_dir.iterdir()), [])

    def test_resent_part_replaces_the_earlier_copy(self) -> None:
        draft, _ = self._start()
        chunks = parts_of(PAYLOAD)
        self._send(draft.draft_id, 0, b"Z" * PART_BYTES)
        for index, chunk in enumerate(chunks):
            self._send(draft.draft_id, index, chunk)
        complete_chunked_upload_draft(self.db, self.storage, draft.draft_id, 7)
        session = finalize_upload_draft(
            self.db, self.storage, draft.draft_id, "metadata-scrub", owner_user_id=7
        ).session
        plaintext = self.storage.materialize_archive(session.session_id, Path(session.original_path))
        try:
            self.assertEqual(plaintext.read_bytes(), PAYLOAD)
        finally:
            plaintext.unlink()

    def test_tampered_part_fails_authentication_without_leaving_an_archive(self) -> None:
        draft, _ = self._start()
        for index, chunk in enumerate(parts_of(PAYLOAD)):
            self._send(draft.draft_id, index, chunk)
        part = self.storage.root / "_drafts" / draft.draft_id / "parts" / "000001.part.enc"
        data = bytearray(part.read_bytes())
        data[-20] ^= 0xFF
        part.write_bytes(bytes(data))

        with self.assertRaises(StorageError):
            complete_chunked_upload_draft(self.db, self.storage, draft.draft_id, 7)
        self.assertFalse(self.storage.draft_path(draft.draft_id).exists())
        self.assertEqual(get_upload_draft(self.db, draft.draft_id, 7).encrypted_path, "")

    def test_other_owners_cannot_send_or_complete_parts(self) -> None:
        draft, _ = self._start(owner=7)
        with self.assertRaises(ValueError):
            self._send(draft.draft_id, 0, parts_of(PAYLOAD)[0], owner=8)
        with self.assertRaises(ValueError):
            complete_chunked_upload_draft(self.db, self.storage, draft.draft_id, 8)

    def test_parts_after_completion_are_rejected(self) -> None:
        draft, _ = self._start()
        chunks = parts_of(PAYLOAD)
        for index, chunk in enumerate(chunks):
            self._send(draft.draft_id, index, chunk)
        complete_chunked_upload_draft(self.db, self.storage, draft.draft_id, 7)
        with self.assertRaises(UploadDraftStateError):
            self._send(draft.draft_id, 0, chunks[0])

    def test_declared_size_counts_against_the_pending_quota(self) -> None:
        with self.assertRaisesRegex(StorageError, "full for this account"):
            self._start(total=MAX_PENDING_DRAFT_BYTES + 1)

    def test_received_parts_count_as_pending_bytes(self) -> None:
        draft, _ = self._start()
        self.assertEqual(self.storage.draft_size(draft.draft_id), 0)
        self._send(draft.draft_id, 0, parts_of(PAYLOAD)[0])
        self.assertGreater(self.storage.draft_size(draft.draft_id), PART_BYTES)

    def test_each_part_extends_the_draft_expiry(self) -> None:
        draft, _ = self._start(expires_in=timedelta(seconds=5))
        before = get_upload_draft(self.db, draft.draft_id, 7).expires_at
        self._send(draft.draft_id, 0, parts_of(PAYLOAD)[0])
        after = get_upload_draft(self.db, draft.draft_id, 7).expires_at
        self.assertGreater(after, before)

    def test_expired_chunked_draft_cleanup_removes_its_parts(self) -> None:
        draft, _ = self._start(expires_in=timedelta(minutes=-1))
        parts_dir = self.storage.root / "_drafts" / draft.draft_id / "parts"
        self.assertTrue(parts_dir.exists())
        with self.assertRaises(ValueError):
            self._send(draft.draft_id, 0, parts_of(PAYLOAD)[0])
        cleanup_expired_drafts(self.db, self.storage)
        self.assertIsNone(get_upload_draft(self.db, draft.draft_id, 7))
        self.assertFalse((self.storage.root / "_drafts" / draft.draft_id).exists())


def make_part_request(body: bytes, content_type: str = "application/octet-stream") -> Request:
    sent = False

    async def receive() -> dict[str, object]:
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    path = "/api/uploads/drafts/UPL-SYNTHETIC/parts/0"
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [
                (b"content-type", content_type.encode("ascii")),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        },
        receive,
    )


class ChunkedDraftRouteTests(unittest.IsolatedAsyncioTestCase):
    async def _post_part(self, error: Exception | None = None, content_type: str = "application/octet-stream"):
        receive = AsyncMock(side_effect=error)
        with (
            patch("backend.app.api.uploads.SessionStorage"),
            patch("backend.app.api.uploads.receive_upload_draft_part", new=receive),
        ):
            return await upload_draft_part(
                "UPL-SYNTHETIC",
                make_part_request(b"part", content_type),
                part_index=0,
                db=None,
                current_user=SimpleNamespace(id=1),
            )

    async def test_part_is_accepted_with_no_content(self) -> None:
        response = await self._post_part()
        self.assertEqual(response.status_code, 204)

    async def test_part_errors_map_to_specific_statuses(self) -> None:
        cases = [
            (DraftPartError("size"), 400),
            (UploadDraftStateError("complete"), 409),
            (ValueError("missing"), 404),
            (StorageError("disk"), 503),
        ]
        for error, expected in cases:
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(HTTPException) as raised:
                    await self._post_part(error)
                self.assertEqual(raised.exception.status_code, expected)

    async def test_multipart_part_is_rejected(self) -> None:
        with self.assertRaises(HTTPException) as raised:
            await self._post_part(content_type="multipart/form-data; boundary=x")
        self.assertEqual(raised.exception.status_code, 415)

    def test_incomplete_draft_completion_is_a_conflict(self) -> None:
        with (
            patch("backend.app.api.uploads.SessionStorage"),
            patch(
                "backend.app.api.uploads.complete_chunked_upload_draft",
                side_effect=IncompleteDraftError("missing parts"),
            ),
            self.assertRaises(HTTPException) as raised,
        ):
            complete_chunked_upload("UPL-SYNTHETIC", db=None, current_user=SimpleNamespace(id=1))
        self.assertEqual(raised.exception.status_code, 409)


class ChunkedDraftHttpFlowTests(unittest.TestCase):
    """Drive the real routes, auth, and body-limit middleware over HTTP."""

    origin = {"Origin": "http://localhost:3000"}

    def setUp(self) -> None:
        import base64
        import os

        from fastapi.testclient import TestClient
        from sqlalchemy.pool import StaticPool

        from backend.app.database.db import get_session

        environment = patch.dict(
            os.environ,
            {
                "APP_ENV": "test",
                "AUTH_MODE": "local-accounts",
                "MDS01_STORAGE_KEY": base64.b64encode(b"h" * 32).decode("ascii"),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name) / "sessions"
        storage_patch = patch(
            "backend.app.api.uploads.SessionStorage",
            side_effect=lambda: SessionStorage(root, b"h" * 32),
        )
        storage_patch.start()
        self.addCleanup(storage_patch.stop)
        engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        self.addCleanup(engine.dispose)
        SQLModel.metadata.create_all(engine)

        def test_session():
            with Session(engine) as session:
                yield session

        app.dependency_overrides[get_session] = test_session
        self.addCleanup(app.dependency_overrides.pop, get_session, None)
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        credentials = {"email": "chunked@example.test", "password": "synthetic test password"}
        self.assertEqual(
            self.client.post("/api/auth/register", json=credentials, headers=self.origin).status_code, 201
        )
        self.assertEqual(
            self.client.post("/api/auth/login", json=credentials, headers=self.origin).status_code, 200
        )

    def test_start_send_complete_then_finalize_is_allowed(self) -> None:
        started = self.client.post(
            "/api/uploads/drafts/chunked", json={"total_bytes": len(PAYLOAD)}, headers=self.origin
        )
        self.assertEqual(started.status_code, 201)
        body = started.json()
        self.assertEqual(body["status"], "receiving")
        self.assertEqual(body["part_count"], 1)
        self.assertEqual(body["part_bytes"], UPLOAD_PART_BYTES)
        draft_path = f"/api/uploads/drafts/{body['draft_id']}"

        early = self.client.post(f"{draft_path}/finalize", data={"privacy_methods": '["metadata-scrub"]'}, headers=self.origin)
        self.assertEqual(early.status_code, 409)

        sent = self.client.post(
            f"{draft_path}/parts/0",
            content=PAYLOAD,
            headers={**self.origin, "Content-Type": "application/octet-stream"},
        )
        self.assertEqual(sent.status_code, 204)
        completed = self.client.post(f"{draft_path}/complete", headers=self.origin)
        self.assertEqual(completed.status_code, 200)
        self.assertEqual(completed.json()["status"], "staged")
        self.assertEqual(self.client.get(draft_path).json()["status"], "staged")
        self.assertEqual(self.client.delete(draft_path, headers=self.origin).status_code, 204)

    def test_declared_size_above_the_upload_limit_is_rejected(self) -> None:
        from backend.app.core.config import MAX_UPLOAD_BYTES

        response = self.client.post(
            "/api/uploads/drafts/chunked",
            json={"total_bytes": MAX_UPLOAD_BYTES + 1},
            headers=self.origin,
        )
        self.assertEqual(response.status_code, 413)


class ChunkedDraftContractTests(unittest.TestCase):
    def test_part_requests_are_bounded_by_the_part_size(self) -> None:
        limit = RequestBodyLimitMiddleware._limit_for
        self.assertEqual(
            limit({"path": "/api/uploads/drafts/UPL-ABC/parts/3"}), UPLOAD_PART_BYTES
        )
        self.assertLessEqual(UPLOAD_PART_BYTES, 90 * 1024 * 1024)
        self.assertEqual(limit({"path": "/api/uploads/drafts/chunked"}), 16 * 1024)

    def test_part_route_advertises_a_raw_binary_body(self) -> None:
        operation = app.openapi()["paths"]["/api/uploads/drafts/{draft_id}/parts/{part_index}"]["post"]
        self.assertIn("application/octet-stream", operation["requestBody"]["content"])


if __name__ == "__main__":
    unittest.main()
