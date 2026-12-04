"""Media & presentation processing pipelines, upload admission, and artifact delivery (SRP / DIP).

Encapsulates upload deduplication, submission admission, worker execution,
audio/video & PowerPoint pipelines, progressive booklet generation, raw
artifact delivery, and library indexing.  External collaborators are
invoked via :attr:`deps` (:class:`~gamas_bot.bot_deps.BotDependencies`).
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime
from pathlib import Path
import re
import secrets
import shutil
import tempfile
from typing import TYPE_CHECKING, Any

from telethon import Button
from telethon.tl.custom import Message

from . import texts
from .artifact_validation import validate_docx_artifact, validate_pdf_artifact
from .bot_deps import deps_for
from .booklet.telemetry import enter_job_scope, exit_job_scope
from .bot_ui import ACTIVE_LIMIT_MESSAGE, BOOKLET_BUILD_CREDIT_SECONDS
from .db import InsufficientBalanceError, TooManyActiveJobsError
from .db_study_packs import (
    ASSET_KIND_DOCX,
    ASSET_KIND_PDF,
    ASSET_KIND_REVIEW_HTML,
    ASSET_KIND_TRANSCRIPT,
    SOURCE_KIND_ARTIFACT,
    SOURCE_KIND_TRANSCRIPTION,
)
from .docx_export import (
    DocumentMeta,
    build_notes_docx,
    notes_docx_filename,
    resolve_design,
    resolve_fonts,
)
from .notes_pdf import build_notes_pdf, notes_pdf_filename
from .review_sheet import render_booklet_review
from .cpu_pool import run_cpu_bound
from .fileio import AsyncFileReader, run_file_io, run_file_io_resource
from .intake import (
    USER_VISIBLE_ERRORS,
    _safe_user_error_text,
    _sanitize_log_value,
    classify_failure,
)
from .jobs import Job, QueueFullError
from .learning import normalize_content_text
from .logging_config import log_job_id
from .media import MediaInfo, convert_to_pptx
from .metrics import METRICS
from .document_model import NormalizedDocument
from .booklet.pipeline import finalize as finalize_booklet
from .notes import (
    NoteQualityError,
    StructuredNotes,
    StructuringError,
    build_presentation_document,
    structure_presentation,
)
from .presentations import (
    PresentationError,
    align_narration_to_slides,
    slides_outline,
)
from .progress import JobProgress, to_persian_digits
from .stt import RawTranscript, STTError, largest_configured_upload
from .telegram_text import render_pages
from .telegram_transfer import UploadTooLargeError, _reported_upload_bytes
from .titles import FALLBACK_BOOKLET, short_title
from .transcript import build_document

if TYPE_CHECKING:
    from .bot_deps import BotDependencies

logger = logging.getLogger("gamas_bot.bot.jobs")

#: Quality notices are user-facing: an incomplete or recovered artifact must
#: not be presented as fully verified. Keep the split below for other internal
#: notices if needed by future workflows.
_HIDDEN_BOOKLET_NOTICE_KINDS: frozenset[str] = frozenset()


class JobPipelineMixin:
    """Queued media/presentation processing and progressive Telegram delivery."""

    db: Any
    settings: Any
    client: Any
    queue: Any
    deps: BotDependencies
    _shutting_down: bool
    _admission_tasks: set[asyncio.Task[Any]]
    _active_upload_keys: dict[tuple[int, str], str]
    _seen_messages: dict[tuple[int, int], float]
    _media_semaphore: asyncio.Semaphore
    _ack: Any

    async def _require_membership(
        self, event: Any, user_id: int, *, kind: str, callback_data: str = ""
    ) -> bool:
        """Provided by the composed bot; gates one value-delivery action."""
        raise NotImplementedError

    _download_semaphore: asyncio.Semaphore
    _download_reservations: Any
    _upload_semaphore: asyncio.Semaphore

    async def _guard_upload_admission(
        self, event: Any, user_id: int, operation: Any
    ) -> None:
        """Own a file fingerprint from intake through queued/active completion."""
        if self._shutting_down:
            await event.reply("ربات در حال راه‌اندازی مجدد است؛ دوباره تلاش کنید.")
            return
        task = asyncio.current_task()
        if task is not None:
            self._admission_tasks.add(task)
        try:
            fp = self._upload_fingerprint(getattr(event, "message", None))
            if fp is None or self.settings.dedup_window_seconds <= 0:
                await operation(None)
                return
            key = (user_id, fp)
            if key in self._active_upload_keys:
                METRICS.record_deduplicated()
                await event.reply(
                    "⏳ این فایل هم‌اکنون در صف پردازش شما قرار دارد؛ لطفاً تا پایان پردازش منتظر بمانید."
                )
                return
            token = f"intake-{secrets.token_hex(8)}"
            self._active_upload_keys[key] = token
            try:
                await operation(token)
            finally:
                if self._active_upload_keys.get(key) == token:
                    self._active_upload_keys.pop(key, None)
        finally:
            if task is not None:
                self._admission_tasks.discard(task)

    def _track_queued_upload(self, job: Job, token: str | None) -> None:
        if token is None:
            return
        fp = self._upload_fingerprint(job.message)
        key = (job.user_id, fp) if fp is not None else None
        if key is not None and self._active_upload_keys.get(key) == token:
            self._active_upload_keys[key] = job.job_id

    async def _abandon_admission(self, submission_id: int) -> None:
        try:
            await self.db.set_submission_status(
                submission_id,
                "failed",
                error="interrupted during admission",
                error_kind="cancelled",
            )
        except Exception:
            logger.warning(
                "failed to close interrupted admission=%s", submission_id, exc_info=True
            )

    async def _create_admission_submission(
        self, user_id: int, kind: str, filename: str | None
    ) -> int:
        task = asyncio.create_task(
            self.db.create_submission(
                user_id,
                kind,
                filename,
                active_limit=self.settings.max_active_jobs_per_user,
            )
        )
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                submission_id = await task
            except Exception:
                logger.debug("cancelled admission did not create a row", exc_info=True)
            else:
                await self._abandon_admission(submission_id)
            raise

    # ---------------------------------------------------- study pack lifecycle
    #: Submission outcomes map onto pack outcomes: a finished job is ``ready``
    #: unless an output (or its notification) was lost.
    _PACK_STATUS = {
        "done": "ready",
        "partial": "partial",
        "failed": "failed",
        "rejected": "failed",
    }

    @staticmethod
    def _pack_source_type(kind: str) -> str:
        """Normalise a job kind to the pack's ``source_type`` vocabulary."""
        return {"presentation": "pptx", "text": "txt"}.get(kind, kind or "upload")

    def _pack_title(self, filename: str | None) -> str:
        """The upload name is the only honest source of a pack title."""
        return short_title(Path(str(filename or "")).stem, fallback=FALLBACK_BOOKLET)

    async def _open_study_pack(
        self, user_id: int, submission_id: int, *, kind: str, filename: str | None
    ) -> int | None:
        """Create the Study Pack of an accepted submission, exactly once.

        Bookkeeping must never block admission, so a failure here is logged and
        the job still runs: :meth:`_finalize_study_pack` recreates the pack at
        delivery time, which also covers submissions admitted before this
        feature existed.
        """
        try:
            return await self.db.study_packs.study_pack_ensure(
                int(user_id),
                submission_id=int(submission_id),
                title=self._pack_title(filename),
                source_type=self._pack_source_type(kind),
                source_filename=filename or "",
                status="processing",
            )
        except Exception:
            logger.warning(
                "could not open study pack submission=%s", submission_id, exc_info=True
            )
            return None

    async def _close_study_pack(
        self, user_id: int, submission_id: int, *, error: str, error_kind: str
    ) -> None:
        """Fail a pack whose submission never reached delivery."""
        try:
            await self.db.study_packs.study_pack_close_after_job(
                int(user_id), int(submission_id), error=error, error_kind=error_kind
            )
        except Exception:
            logger.warning(
                "could not close study pack submission=%s", submission_id, exc_info=True
            )

    async def _attach_study_assets(
        self, job: Job, pack_id: int, kinds: set[str]
    ) -> None:
        """Attach the pipeline's outputs to the pack without copying bytes.

        Every asset is a reference into storage that already exists: the raw
        transcript is the ``transcriptions`` row and the files are the persisted
        ``submission_binary_artifacts`` the bot's own delivery buttons serve.
        """
        from .artifacts import KIND_BOOKLET, KIND_DOCX, KIND_REVIEW_HTML

        packs = self.db.study_packs
        uid = int(job.user_id)
        transcription = await self.db.transcription(int(job.submission_id))
        text = str((transcription or {}).get("text") or "")
        if text.strip():
            await packs.study_asset_add(
                pack_id,
                uid,
                kind=ASSET_KIND_TRANSCRIPT,
                title="متن خام درس",
                storage_path="",
                mime_type="text/plain; charset=utf-8",
                byte_size=len(text.encode("utf-8")),
                source_kind=SOURCE_KIND_TRANSCRIPTION,
                source_ref=str(int(job.submission_id)),
            )
        for kind, asset_kind, title in (
            (KIND_BOOKLET, ASSET_KIND_PDF, "جزوهٔ PDF"),
            (KIND_DOCX, ASSET_KIND_DOCX, "جزوهٔ Word"),
            (KIND_REVIEW_HTML, ASSET_KIND_REVIEW_HTML, "جزوهٔ مرور تعاملی"),
        ):
            if kind not in kinds:
                continue
            meta = await self.db.binary_artifact_meta(
                int(job.submission_id), uid, kind
            )
            if meta is None:
                continue
            await packs.study_asset_add(
                pack_id,
                uid,
                kind=asset_kind,
                title=title,
                storage_path="",
                mime_type=str(meta.get("content_type") or "application/octet-stream"),
                byte_size=int(meta.get("byte_size") or 0),
                sha256=str(meta.get("sha256") or ""),
                source_kind=SOURCE_KIND_ARTIFACT,
                source_ref=f"{int(job.submission_id)}:{kind}",
            )

    async def _finalize_study_pack(
        self,
        job: Job,
        *,
        kinds: set[str],
        status: str,
        error: str = "",
        error_kind: str | None = None,
    ) -> None:
        """Attach the outputs and record the pack's terminal outcome."""
        try:
            packs = self.db.study_packs
            uid = int(job.user_id)
            submission_id = int(job.submission_id)
            pack = await packs.study_pack_get_for_submission(uid, submission_id)
            if pack is None:
                await packs.study_pack_ensure(
                    uid,
                    submission_id=submission_id,
                    title=self._pack_title(job.filename),
                    source_type=self._pack_source_type(job.kind),
                    source_filename=job.filename or "",
                    status="processing",
                )
                pack = await packs.study_pack_get_for_submission(uid, submission_id)
            if pack is None:
                logger.warning(
                    "study pack missing at delivery submission=%s", submission_id
                )
                return
            pack_id = int(pack["pack_id"])
            source = await self.db.library_submission_source_item(uid, submission_id)
            if source is not None:
                await packs.study_pack_set_source_item(
                    uid, pack_id, int(source["item_id"])
                )
            await self._attach_study_assets(job, pack_id, kinds)
            await packs.study_pack_finalize(
                uid,
                pack_id,
                status=self._PACK_STATUS.get(status, "partial"),
                error=error,
                error_kind=error_kind,
            )
        except Exception:
            logger.warning(
                "could not finalize study pack submission=%s",
                job.submission_id,
                exc_info=True,
            )

    async def _close_pack_after_job(self, job: Job) -> None:
        """A pack still ``processing`` when its job ends never completed."""
        error = ""
        if job.state in {"failed", "cancelled"}:
            try:
                submission = await self.db.submission(int(job.submission_id))
            except Exception:
                submission = None
                logger.warning(
                    "could not read failed submission=%s", job.submission_id,
                    exc_info=True,
                )
            if submission is not None and submission.error:
                error = str(submission.error)
        await self._close_study_pack(
            job.user_id, job.submission_id, error=error, error_kind="processing"
        )

    async def _queue_admitted_submission(
        self,
        event: Any,
        user_id: int,
        submission_id: int,
        *,
        kind: str,
        filename: str | None,
        duration: float | None,
        token: str | None,
        presentation_kind: str | None = None,
        raw_text: str | None = None,
    ) -> None:
        progress = None
        enqueued = False
        try:
            progress = await self.deps.create_job_progress(
                event, submission_id=submission_id
            )
            # The Study Pack is the source object of this upload: it exists
            # before processing starts, so a failure can still be recorded
            # against it, and a retried delivery cannot create a second one.
            pack_id = await self._open_study_pack(
                user_id, submission_id, kind=kind, filename=filename
            )
            meta: dict[str, Any] = {"progress": progress}
            if pack_id is not None:
                meta["pack_id"] = pack_id
            if presentation_kind is not None:
                meta["presentation_kind"] = presentation_kind
            if raw_text is not None:
                meta["raw_text"] = raw_text
            job = Job(
                submission_id=submission_id,
                user_id=user_id,
                kind=kind,
                filename=filename,
                message=event.message,
                is_admin=self._is_admin(user_id),  # type: ignore[attr-defined]
                duration_hint=duration,
                meta=meta,
            )
            try:
                self.queue.submit(job)
                enqueued = True
                self._track_queued_upload(job, token)
            except QueueFullError as exc:
                await self.db.set_submission_status(
                    submission_id, "rejected", error=str(exc), error_kind="capacity"
                )
                await self._close_study_pack(
                    user_id, submission_id, error=str(exc), error_kind="capacity"
                )
                await progress.fail(str(submission_id))
                await event.reply(f"⏸ {exc}")
                return
            logger.info(
                "accepted %s submission=%s", _sanitize_log_value(kind), submission_id
            )
        except BaseException:
            if not enqueued:
                await self._abandon_admission(submission_id)
                if progress is not None:
                    await progress.aclose()
            raise

    async def _accept_media(
        self,
        event: Any,
        user_id: int,
        kind: str,
        filename: str | None,
        duration: float | None,
    ) -> None:
        if not await self._require_membership(event, user_id, kind="media"):
            return
        await self._guard_upload_admission(
            event,
            user_id,
            lambda token: self._accept_media_claimed(
                event, user_id, kind, filename, duration, token
            ),
        )

    async def _accept_media_claimed(
        self,
        event: Any,
        user_id: int,
        kind: str,
        filename: str | None,
        duration: float | None,
        token: str | None,
    ) -> None:
        reported_size = getattr(getattr(event.message, "file", None), "size", None)
        if (
            isinstance(reported_size, int)
            and reported_size > self.settings.max_file_size
        ):
            max_mb = to_persian_digits(self.settings.max_file_size // (1024 * 1024))
            await event.reply(
                f"❌ حجم فایل ارسالی از سقف مجاز ربات بیشتر است. حد مجاز: {max_mb} مگابایت"
            )
            return
        if (
            duration is not None
            and duration > self.settings.max_media_duration_seconds
        ):
            limit_minutes = int(self.settings.max_media_duration_seconds // 60)
            await event.reply(
                "❌ مدت فایل صوتی یا ویدیویی از سقف مجاز ربات بیشتر است "
                f"(حداکثر {to_persian_digits(limit_minutes)} دقیقه)."
            )
            return
        available = await self.db.available_seconds(user_id)
        needed = self._reserve_estimate(duration)
        unlimited = await self.db.is_unlimited(user_id)
        if not unlimited and available < needed:
            await event.reply(
                texts.INSUFFICIENT_CREDIT,
                buttons=[[Button.inline(texts.BTN_WALLET, b"wallet")]],
            )
            return
        try:
            submission_id = await self._create_admission_submission(
                user_id, kind, filename
            )
        except TooManyActiveJobsError as exc:
            await event.reply(
                ACTIVE_LIMIT_MESSAGE.format(limit=to_persian_digits(exc.limit))
            )
            return
        await self._queue_admitted_submission(
            event,
            user_id,
            submission_id,
            kind=kind,
            filename=filename,
            duration=duration,
            token=token,
        )

    async def _accept_presentation(
        self, event: Any, user_id: int, kind: str, filename: str | None
    ) -> None:
        if not await self._require_membership(
            event, user_id, kind="presentation"
        ):
            return
        await self._guard_upload_admission(
            event,
            user_id,
            lambda token: self._accept_presentation_claimed(
                event, user_id, kind, filename, token
            ),
        )

    async def _accept_presentation_claimed(
        self,
        event: Any,
        user_id: int,
        kind: str,
        filename: str | None,
        token: str | None,
    ) -> None:
        if kind == "unsupported":
            await event.reply(
                "⚠️ فرمت ODP/OTP پشتیبانی نمی‌شود؛ لطفاً ارائه را با PowerPoint "
                "به‌صورت pptx ذخیره و دوباره بفرستید."
            )
            return
        reported_size = getattr(getattr(event.message, "file", None), "size", None)
        if (
            isinstance(reported_size, int)
            and reported_size > self.settings.max_file_size
        ):
            max_mb = to_persian_digits(self.settings.max_file_size // (1024 * 1024))
            await event.reply(
                f"❌ حجم فایل ارسالی از سقف مجاز ربات بیشتر است. حد مجاز: {max_mb} مگابایت"
            )
            return
        if not await self.db.is_unlimited(user_id):
            available = await self.db.available_seconds(user_id)
            needed = self._reserve_estimate(None)
            if available < needed:
                await event.reply(
                    texts.INSUFFICIENT_CREDIT,
                    buttons=[[Button.inline(texts.BTN_WALLET, b"wallet")]],
                )
                return
        try:
            submission_id = await self._create_admission_submission(
                user_id, "presentation", filename
            )
        except TooManyActiveJobsError as exc:
            await event.reply(
                ACTIVE_LIMIT_MESSAGE.format(limit=to_persian_digits(exc.limit))
            )
            return
        await self._queue_admitted_submission(
            event,
            user_id,
            submission_id,
            kind="presentation",
            filename=filename,
            duration=None,
            token=token,
            presentation_kind=kind,
        )

    def _prune_dedup_maps(self, now: float) -> None:
        expired = [key for key, exp in self._seen_messages.items() if exp <= now]
        for key in expired:
            self._seen_messages.pop(key, None)
        while len(self._seen_messages) > 2048:
            oldest = next(iter(self._seen_messages))
            self._seen_messages.pop(oldest, None)

    @staticmethod
    def _upload_fingerprint(message: object) -> str | None:
        if message is None:
            return None
        doc = getattr(message, "document", None)
        doc_id = getattr(doc, "id", None) if doc is not None else None
        if isinstance(doc_id, int) and doc_id > 0:
            return f"doc:{doc_id}"
        photo = getattr(message, "photo", None)
        photo_id = getattr(photo, "id", None) if photo is not None else None
        if isinstance(photo_id, int) and photo_id > 0:
            return f"photo:{photo_id}"
        return None

    async def _is_duplicate_upload(self, event: Any, user_id: int) -> bool:
        window = float(self.settings.dedup_window_seconds)
        if window <= 0:
            return False
        now = self.deps.monotonic()
        self._prune_dedup_maps(now)
        msg = getattr(event, "message", None)
        msg_id = getattr(msg, "id", None)
        chat_id = getattr(event, "chat_id", None) or user_id
        if isinstance(msg_id, int) and msg_id > 0:
            msg_key = (int(chat_id), msg_id)
            if self._seen_messages.get(msg_key, 0.0) > now:
                METRICS.record_deduplicated()
                logger.info("deduplicated repeated telegram update")
                return True
            self._seen_messages[msg_key] = now + window

        fp = self._upload_fingerprint(msg)
        if fp is not None and (user_id, fp) in self._active_upload_keys:
            METRICS.record_deduplicated()
            logger.info(
                "deduplicated concurrent identical file existing_job=%s",
                self._active_upload_keys[(user_id, fp)],
            )
            await event.reply(
                "⏳ این فایل هم‌اکنون در صف پردازش شما قرار دارد؛ لطفاً تا پایان پردازش منتظر بمانید."
            )
            return True
        return False

    def runtime_metrics(self) -> dict[str, Any]:
        snap = METRICS.snapshot()
        snap["queue_pending"] = self.queue.pending
        snap["queue_active"] = self.queue.active_count
        snap["in_flight_jobs"] = self.queue.active_snapshot()
        return snap

    @staticmethod
    def _reserve_estimate(duration: float | None) -> int:
        if duration is None or duration <= 0:
            return BOOKLET_BUILD_CREDIT_SECONDS
        return int(math.ceil(duration))

    async def _reserve_non_audio_booklet(self, job: Job) -> None:
        """Reserve the flat booklet tariff; failures are refunded by job cleanup."""
        await self.db.reserve(
            job.user_id, job.submission_id, BOOKLET_BUILD_CREDIT_SECONDS
        )
        job.meta["non_audio_booklet_hold"] = True

    async def _settle_non_audio_booklet(self, job: Job) -> None:
        if job.meta.get("delivery_failed"):
            return
        if job.meta.pop("non_audio_booklet_hold", False):
            await self.db.settle_hold(
                job.submission_id, BOOKLET_BUILD_CREDIT_SECONDS
            )

    async def _close_cancelled_progress(self, job: Job) -> None:
        progress = job.meta.get("progress")
        if progress is None:
            return
        try:
            await asyncio.wait_for(progress.fail(str(job.submission_id)), timeout=2.0)
        except Exception:
            logger.warning(
                "could not close cancelled progress submission=%s", job.submission_id
            )
        finally:
            await progress.aclose()

    async def _accept_raw_text(
        self, event: Any, user_id: int, raw_text: str
    ) -> None:
        """Accept pasted/sent raw study text directly and queue scientific booklet generation."""
        if self._shutting_down:
            await event.reply("ربات در حال راه‌اندازی مجدد است؛ لحظه‌ای دیگر دوباره ارسال کنید.")
            return
        if await self.db.is_banned(user_id):
            await event.reply("⛔ حساب شما مسدود است.")
            return
        cleaned = raw_text or ""
        if len(cleaned.strip()) < 20:
            await event.reply(
                "متن ارسالی برای تولید جزوه بسیار کوتاه است؛ لطفاً متن کامل‌تر درس یا یادداشت را بفرستید."
            )
            return
        max_chars = max(int(getattr(self.settings, "office_max_chars", 120_000)), 200_000)
        if len(cleaned) > max_chars:
            await event.reply(
                f"❌ حجم متن از سقف مجاز ({to_persian_digits(max_chars)} نویسه) بیشتر است؛ "
                "لطفاً آن را در دو بخش ارسال کنید."
            )
            return
        try:
            submission_id = await self._create_admission_submission(
                user_id, "text", "raw-text.txt"
            )
        except TooManyActiveJobsError:
            await event.reply(ACTIVE_LIMIT_MESSAGE)
            return
        await self._queue_admitted_submission(
            event,
            user_id,
            submission_id,
            kind="text",
            filename="raw-text.txt",
            duration=0.0,
            token=None,
            raw_text=cleaned,
        )

    async def _process_raw_text(
        self, job: Job, workdir: Path, progress: Any
    ) -> None:
        """Convert raw user-supplied study text into PDF + Word + interactive HTML booklet."""
        assert progress is not None
        raw_text = str(job.meta.get("raw_text") or "")
        if not raw_text.strip():
            raise ValueError("متن ورودی خالی است.")
        await progress.update(15, "آماده‌سازی متن درس")
        raw = RawTranscript.from_text(raw_text, engine="direct_text")
        document = build_document(raw)
        reference = f"GMS-{job.submission_id}"
        meta = DocumentMeta(
            reference=reference,
            source_name="متن ارسالی",
            created_at=datetime.now(),
        )
        normalized = NormalizedDocument.from_source_text(raw_text, source_type="txt", title=meta.source_name or "")
        await self.db.save_transcription(job.submission_id, engine="direct_text", text=normalized.text, notes_json="")
        await self._reserve_non_audio_booklet(job)
        job.transition_to("generating_notes")
        await progress.update(40, "تولید جزوهٔ علمی ساختاریافته")
        notes = await self._generate_notes(
            normalized,
            job,
            progress,
            workdir=workdir,
            reference=reference,
            meta=meta,
        )
        await self.db.save_transcription(
            job.submission_id,
            engine="direct_text",
            text=normalized.text,
            notes_json=notes.to_json() if notes else "",
            speaker_turns_json=None,
            diarization_attempted=False,
            overlap_count=0,
        )
        job.transition_to("uploading")
        await self._deliver_booklet(
            job,
            workdir,
            notes,
            document,
            reference,
            meta,
            progress,
            plain_text=normalized.text,
        )
        await self._settle_non_audio_booklet(job)

    async def _run_job(self, job: Job) -> None:
        progress: JobProgress | None = job.meta.get("progress")
        log_token = log_job_id.set(job.job_id)
        fp = self._upload_fingerprint(job.message)
        key = (job.user_id, fp) if fp is not None else None
        if key is not None:
            self._active_upload_keys.setdefault(key, job.job_id)
        workdir: Path | None = None
        try:
            if await self.db.is_banned(job.user_id):
                job.transition_to("cancelled")
                await self._release(job, "user banned before processing")
                await self.db.set_submission_status(
                    job.submission_id,
                    "rejected",
                    error="user banned",
                    error_kind="banned",
                )
                if progress:
                    await progress.fail(str(job.submission_id))
                await self._reply(job, "⛔ درخواست صف‌شده به دلیل مسدودی حساب لغو شد.")
                return
            await self.db.set_submission_status(job.submission_id, "processing")
            await run_file_io(self.settings.temp_dir.mkdir, parents=True, exist_ok=True)
            workdir = Path(
                await run_file_io_resource(
                    tempfile.mkdtemp,
                    lambda path: shutil.rmtree(path, ignore_errors=True),
                    prefix=f"submission-{job.submission_id}-",
                    dir=self.settings.temp_dir,
                )
            )
            if job.kind == "presentation":
                await self._process_presentation(job, workdir, progress)
            elif job.kind == "text":
                await self._process_raw_text(job, workdir, progress)
            else:
                await self._process_media(job, workdir, progress)
            if job.meta.get("delivery_failed"):
                job.transition_to("failed")
            else:
                job.transition_to("completed")
        except InsufficientBalanceError as exc:
            job.transition_to("failed")
            await self.db.set_submission_status(
                job.submission_id,
                "failed",
                error=f"insufficient balance: {exc}",
                error_kind="billing",
            )
            if progress:
                await progress.fail(str(job.submission_id))
            await self._reply(
                job, texts.INSUFFICIENT_CREDIT,
                buttons=[[Button.inline(texts.BTN_WALLET, b"wallet")]],
            )
        except USER_VISIBLE_ERRORS as exc:
            kind = classify_failure(job.state, exc)
            job.transition_to("failed")
            await self._release(job, "user-visible failure")
            await self.db.set_submission_status(
                job.submission_id, "failed", error=str(exc)[:500], error_kind=kind
            )
            if progress:
                await progress.fail(str(job.submission_id))
            safe_msg = _safe_user_error_text(
                exc,
                "درخواست قابل پردازش نبود؛ لطفاً فایل را بررسی و دوباره ارسال کنید.",
            )
            await self._reply(job, f"❌ {safe_msg}")
        except STTError as exc:
            job.transition_to("failed")
            await self._release(job, "stt failure")
            await self.db.set_submission_status(
                job.submission_id, "failed", error=str(exc)[:500], error_kind="stt"
            )
            if progress:
                await progress.fail(str(job.submission_id))
            safe_msg = _safe_user_error_text(
                exc, "خطای موقت در سرویس تبدیل گفتار رخ داد؛ لطفاً دوباره تلاش کنید."
            )
            await self._reply(job, f"❌ تبدیل گفتار به متن انجام نشد: {safe_msg}")
        except asyncio.CancelledError:
            job.transition_to("cancelled")
            await self._release(job, "cancelled")
            await self.db.set_submission_status(
                job.submission_id, "failed", error="cancelled", error_kind="cancelled"
            )
            await self._close_cancelled_progress(job)
            raise
        except Exception as exc:
            kind = classify_failure(job.state, exc)
            job.transition_to("failed")
            await self._release(job, f"unexpected: {type(exc).__name__}")
            await self.db.set_submission_status(
                job.submission_id,
                "failed",
                error=f"{type(exc).__name__}: {exc}"[:500],
                error_kind=kind,
            )
            logger.exception(
                "job failed job_id=%s submission=%s", job.job_id, job.submission_id
            )
            if progress:
                await progress.fail(str(job.submission_id))
            await self._reply(
                job, "❌ خطای داخلی رخ داد و پردازش تکمیل نشد. لطفاً دوباره تلاش کنید."
            )
        finally:
            if key is not None and self._active_upload_keys.get(key) == job.job_id:
                self._active_upload_keys.pop(key, None)
            try:
                if progress:
                    await progress.aclose()
            finally:
                try:
                    if workdir is not None:
                        await run_file_io(shutil.rmtree, workdir, True)
                except OSError:
                    logger.warning("could not remove job work directory")
                finally:
                    if job.meta.get("non_audio_booklet_hold"):
                        try:
                            await self._release(
                                job, "non-audio booklet did not complete"
                            )
                            job.meta.pop("non_audio_booklet_hold", None)
                        except Exception:
                            logger.warning(
                                "could not release booklet hold submission=%s",
                                job.submission_id,
                                exc_info=True,
                            )
                    # A pack still ``processing`` here means the job did not
                    # reach its delivery, so it must never look ready.
                    try:
                        await self._close_pack_after_job(job)
                    finally:
                        log_job_id.reset(log_token)

    async def _release(self, job: Job, reason: str) -> bool:
        return await self.db.release_hold(job.submission_id, reason)

    async def _reply(self, job: Job, text: str, *, buttons: Any = None) -> bool:
        """Send a user-facing message and report whether it actually succeeded."""
        if job.message is None:
            return False
        try:
            await job.message.reply(text, buttons=buttons)
            return True
        except Exception:
            logger.warning("could not reply to user submission=%s", job.submission_id)
            return False

    async def _process_media(
        self, job: Job, workdir: Path, progress: Any
    ) -> None:
        assert progress is not None
        await progress.update(10, "آماده‌سازی پردازش")
        suffix = (
            Path(job.filename).suffix.lower()
            if job.filename
            else (".mp4" if job.kind == "video" else ".ogg")
        )
        if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
            suffix = ".media"
        source_path = workdir / f"source{suffix}"
        job.transition_to("downloading")
        await progress.update(20, "دریافت فایل از تلگرام")
        download_started = self.deps.monotonic()
        try:
            await self._download_telegram_media(
                job.message, source_path, self.settings.max_file_size
            )
        except asyncio.TimeoutError as exc:
            raise ValueError(
                "مهلت دریافت فایل از تلگرام به پایان رسید؛ لطفاً دوباره تلاش کنید."
            ) from exc
        except UploadTooLargeError as exc:
            raise ValueError("این فایل از سقف حجم ربات بزرگ‌تر است.") from exc
        source_size = (await run_file_io(source_path.stat)).st_size
        if source_size > self.settings.max_file_size:
            raise ValueError("این فایل از سقف حجم ربات بزرگ‌تر است.")
        download_seconds = max(0.001, self.deps.monotonic() - download_started)
        egress_bytes_per_second = source_size / download_seconds

        job.transition_to("extracting")
        await progress.update(35, "بررسی و آماده‌سازی صدا")
        source_info = await self._run_media_operation(
            self.deps.probe_media, source_path, self.settings
        )
        if (
            source_info.duration is not None
            and source_info.duration > self.settings.max_media_duration_seconds
        ):
            limit_minutes = int(self.settings.max_media_duration_seconds // 60)
            raise ValueError(
                "مدت فایل صوتی یا ویدیویی از سقف مجاز ربات بیشتر است "
                f"(حداکثر {to_persian_digits(limit_minutes)} دقیقه)."
            )
        audio_path = await self._run_media_operation(
            self._prepare_audio,
            source_path,
            workdir,
            job.filename,
            job.kind,
            info=source_info,
            egress_bytes_per_second=egress_bytes_per_second,
        )
        audio_size = (await run_file_io(audio_path.stat)).st_size
        if audio_size > self.settings.max_file_size:
            raise ValueError("صدای آماده‌شده از سقف حجم ربات بزرگ‌تر است.")

        if source_info.duration is not None or audio_path == source_path:
            info = source_info
        else:
            info = await self._run_media_operation(
                self.deps.probe_media, audio_path, self.settings
            )
        duration = info.duration or job.duration_hint
        if not duration or duration <= 0:
            raise ValueError("مدت فایل مشخص نشد؛ امکان پردازش آن وجود ندارد.")
        if duration > self.settings.max_media_duration_seconds:
            limit_minutes = int(self.settings.max_media_duration_seconds // 60)
            raise ValueError(
                "مدت فایل صوتی یا ویدیویی از سقف مجاز ربات بیشتر است "
                f"(حداکثر {to_persian_digits(limit_minutes)} دقیقه)."
            )
        needed = self._reserve_estimate(duration)
        await self.db.reserve(job.user_id, job.submission_id, needed)

        job.transition_to("transcribing")
        await progress.update(50, "تبدیل گفتار به متن")
        try:
            raw = await self.deps.transcribe(
                audio_path, self.settings, session=self._http_session()  # type: ignore[attr-defined]
            )
        except BaseException:
            await self._release(job, "transcription failed")
            raise
        document = build_document(raw)

        job.transition_to("uploading")
        await progress.update(75, "ارسال متن گفتار")
        await self.db.set_submission_status(
            job.submission_id, "processing", duration_seconds=duration
        )
        reference = f"GMS-{job.submission_id}"
        meta = DocumentMeta(
            reference=reference,
            source_name=job.filename,
            created_at=datetime.now(),
        )
        # The transcript is persisted, not written to the scratch directory and
        # pushed: the results button rebuilds it from this row on demand (see
        # ``artifacts.transcript_artifact``, which re-applies the profile).
        turns_json, attempted, overlaps = self._speaker_metadata(document)
        await self.db.save_transcription(
            job.submission_id,
            engine=raw.engine,
            text=document.plain(),
            notes_json="",
            speaker_turns_json=turns_json,
            diarization_attempted=attempted,
            overlap_count=overlaps,
        )
        await self._settle(job, duration)
        if not self.settings.note_configured:
            await self._deliver_results(
                job,
                document,
                reference,
                has_booklet=False,
                has_keypoints=False,
                progress=progress,
            )
            return
        job.transition_to("generating_notes")
        await progress.update(85, "تولید جزوهٔ ساختارمند")
        notes = await self._generate_notes(
            NormalizedDocument.from_transcript(document, source_type=job.kind, title=job.filename or ""),
            job,
            progress,
            workdir=workdir,
            reference=reference,
            meta=meta,
        )
        await self.db.save_transcription(
            job.submission_id,
            engine=raw.engine,
            text=document.plain(),
            notes_json=notes.to_json() if notes else "",
            speaker_turns_json=turns_json,
            diarization_attempted=attempted,
            overlap_count=overlaps,
        )
        job.transition_to("uploading")
        await self._deliver_booklet(
            job, workdir, notes, document, reference, meta, progress
        )

    async def _prepare_audio(
        self,
        source_path: Path,
        workdir: Path,
        filename: str | None,
        kind: str,
        *,
        info: MediaInfo | None = None,
        egress_bytes_per_second: float | None = None,
    ) -> Path:
        deps = deps_for(self)
        if info is None:
            info = await deps.probe_media(source_path, self.settings)
        if not info.has_audio:
            raise ValueError("این فایل شاخهٔ صوتی ندارد؛ چیزی برای پیاده‌سازی نیست.")
        ceiling = largest_configured_upload(self.settings)
        budget = (
            self.settings.max_file_size
            if ceiling is None
            else min(self.settings.max_file_size, ceiling)
        )
        try:
            oversized = (await run_file_io(source_path.stat)).st_size > budget
        except OSError:
            oversized = False
        # Preprocessing is mandatory in Gamas 2.0: even a perfectly valid MP3
        # goes through the bounded PyAV chain, so the engine always hears the
        # same cleaned signal. ``STT_PREPROCESS=0`` restores the old fast path
        # for A/B comparisons. A stereo source is preserved only when that is
        # explicitly enabled for diarization.
        must_prepare = bool(
            kind == "video"
            or deps.needs_transcode(filename, info)
            or oversized
            or self.settings.stt_preprocess
        )
        if must_prepare:
            return await deps.extract_audio_track(
                source_path,
                workdir,
                self.settings,
                total_duration=info.duration,
                max_output_bytes=budget,
                egress_bytes_per_second=egress_bytes_per_second,
                channels=getattr(info, "channels", None),
            )
        return source_path

    async def _run_media_operation(
        self, operation: Any, *args: Any, **kwargs: Any
    ) -> Any:
        async with self._media_semaphore:
            return await operation(*args, **kwargs)

    async def _download_telegram_media(
        self, message: Any, target: Path, limit_bytes: int
    ) -> Path:
        target = Path(target)
        await run_file_io(target.parent.mkdir, parents=True, exist_ok=True)
        async with self._download_semaphore:
            reported_bytes = _reported_upload_bytes(message, limit_bytes)
            if reported_bytes > limit_bytes:
                raise UploadTooLargeError(f"file exceeds limit ({limit_bytes} bytes)")
            reservation = await run_file_io(
                self._download_reservations.reserve,
                target.parent,
                reported_bytes * 2,
                reserve_bytes=self.settings.temp_min_free_bytes,
                ensure_headroom=self.deps.ensure_disk_headroom,
            )
            try:
                return await asyncio.wait_for(
                    self.deps.download_media_limited(
                        message,
                        target,
                        limit_bytes,
                        stall_seconds=self.settings.download_stall_seconds,
                        client=self.client,
                        connections=self.settings.telegram_download_connections,
                    ),
                    timeout=self.settings.download_timeout,
                )
            finally:
                reservation.release()

    async def _settle(self, job: Job, duration: float | None) -> None:
        measured = int(math.ceil(duration)) if duration else 0
        await self.db.settle_hold(job.submission_id, measured)

    async def _process_presentation(
        self, job: Job, workdir: Path, progress: Any
    ) -> None:
        assert progress is not None
        await progress.update(10, "آماده‌سازی پردازش")
        suffix = Path(job.filename).suffix.lower() if job.filename else ".pptx"
        source_path = workdir / f"source{suffix}"
        job.transition_to("downloading")
        await progress.update(20, "دریافت فایل از تلگرام")
        try:
            await self._download_telegram_media(
                job.message, source_path, self.settings.max_file_size
            )
        except asyncio.TimeoutError as exc:
            raise ValueError(
                "مهلت دریافت فایل از تلگرام به پایان رسید؛ لطفاً دوباره تلاش کنید."
            ) from exc
        except UploadTooLargeError as exc:
            raise ValueError("این فایل از سقف حجم ربات بزرگ‌تر است.") from exc
        deck_size = (await run_file_io(source_path.stat)).st_size
        if deck_size > self.settings.max_file_size:
            raise ValueError("این فایل از سقف حجم ربات بزرگ‌تر است.")
        if deck_size > self.settings.presentation_max_temp_bytes:
            raise PresentationError("حجم فایل موقت ارائه از سقف تعیین‌شده بیشتر است.")

        job.transition_to("extracting")
        conversion_warnings: list[str] = []
        original_source_path = source_path
        if job.meta.get("presentation_kind") == "legacy":
            await progress.update(30, "تبدیل قالب قدیمی ارائه")
            source_path = await self._run_media_operation(
                convert_to_pptx,
                source_path,
                workdir,
                self.settings,
                warnings_out=conversion_warnings,
            )
            if (
                await run_file_io(source_path.stat)
            ).st_size > self.settings.max_file_size:
                raise PresentationError("ارائهٔ تبدیل‌شده از سقف حجم فایل بزرگ‌تر است.")

        await progress.update(40, "بررسی اسلایدها")
        content = await self._run_media_operation(
            self.deps.load_presentation, source_path, workdir, self.settings
        )
        outline = slides_outline(content.slides)
        await self._store_presentation_document(  # type: ignore[attr-defined]
            job, original_source_path, content
        )
        logger.info(
            "presentation read submission=%s slides=%d outline_chars=%d clips=%d",
            job.submission_id,
            len(content.slides),
            len(outline),
            len(content.clips),
        )
        skipped: list[str] = []
        if conversion_warnings:
            skipped.append(
                "در تبدیل قالب قدیمی این موارد از ارائه حذف شدند: "
                + "، ".join(dict.fromkeys(conversion_warnings))
            )
        prepared = await self._run_media_operation(
            self.deps.prepare_audio,
            content,
            workdir,
            self.settings,
            skipped_out=skipped,
        )
        if prepared is not None:
            logger.info(
                "presentation audio prepared submission=%s source_seconds=%.3f "
                "output_seconds=%.3f clips=%d merged=%s skipped=%d",
                job.submission_id,
                prepared.source_duration,
                prepared.output_duration,
                len(prepared.clips),
                prepared.merged,
                len(prepared.skipped),
            )
        if (
            job.meta.get("presentation_kind") == "legacy"
            and not content.clips
            and outline.strip()
            and not skipped
        ):
            skipped.append(
                "برخی رسانه‌های قالب قدیمی در تبدیل به pptx حذف شدند (MEDIA_ACTION_OMITTED)؛ "
                "برای حفظ صدا، فایل را با PowerPoint جدید به‌صورت pptx ذخیره و دوباره بفرستید."
            )

        raw_text_parts: list[str] = []
        if outline.strip():
            raw_text_parts.append("متن اسلایدها:\n\n" + outline.strip())
        document = None
        raw_engine: str | None = None
        duration: float | None = None
        narration_text = ""
        if prepared is not None:
            if (
                await run_file_io(prepared.path.stat)
            ).st_size > self.settings.max_file_size:
                raise ValueError("صدای آماده‌شده از سقف حجم ربات بزرگ‌تر است.")
            duration = prepared.source_duration
            needed = self._reserve_estimate(duration)
            await self.db.reserve(job.user_id, job.submission_id, needed)
            job.transition_to("transcribing")
            await progress.update(55, "تبدیل صدای ارائه به متن")
            try:
                raw = await self.deps.transcribe(
                    prepared.path, self.settings, session=self._http_session()  # type: ignore[attr-defined]
                )
            except BaseException:
                await self._release(job, "transcription failed")
                raise
            raw_engine = raw.engine
            alignment = align_narration_to_slides(raw, prepared, content.slides)
            narration_text = alignment.as_text()
            logger.info(
                "presentation narration aligned submission=%s aligned=%s slides=%d "
                "unassigned=%s",
                job.submission_id,
                alignment.aligned,
                len(alignment.slide_text),
                bool(alignment.unassigned_text),
            )
            raw_text_parts.append(
                "متن پیاده‌سازی‌شدهٔ صدای ارائه:\n\n" + narration_text
            )
            await self.db.set_submission_status(
                job.submission_id, "processing", duration_seconds=duration
            )
        elif not outline.strip():
            raise ValueError("در این ارائه نه متن اسلایدی پیدا شد و نه صدای ضبط‌شده.")

        reference = f"GMS-{job.submission_id}"
        meta = DocumentMeta(
            reference=reference, source_name=job.filename, created_at=datetime.now()
        )

        job.transition_to("uploading")
        await progress.update(
            75,
            "آماده‌سازی متن منبع",
            "متن اسلایدها و صدای ارائه برای ساخت جزوه آماده شد.",
        )
        raw_text = "\n\n\n".join(part for part in raw_text_parts if part.strip())
        if skipped:
            raw_text += (
                "\n\n---\nنکته: این موارد در پردازش نادیده گرفته شدند:\n"
                + "\n".join(f"• {reason}" for reason in skipped)
            )
        engine_label = raw_engine or ("slides" if prepared is None else "stt")
        await self.db.save_transcription(
            job.submission_id,
            engine=engine_label,
            text=raw_text,
            notes_json="",
        )

        if prepared is not None:
            await self._settle(job, prepared.source_duration)
        elif not self.settings.note_configured:
            await self._settle(job, 0)
        if not self.settings.note_configured:
            await self._deliver_results(
                job,
                document,
                reference,
                has_booklet=False,
                has_keypoints=False,
                progress=progress,
            )
            return
        if prepared is None:
            await self._reserve_non_audio_booklet(job)
        job.transition_to("generating_notes")
        await progress.update(85, "تولید جزوهٔ ساختارمند")
        transcript_text = narration_text
        presentation_text = build_presentation_document(outline, transcript_text)
        notes = await self._generate_presentation_notes(
            outline, transcript_text, job, progress, document=presentation_text
        )
        await self.db.save_transcription(
            job.submission_id,
            engine=engine_label,
            text=raw_text,
            notes_json=notes.to_json() if notes else "",
        )
        job.transition_to("uploading")
        await self._deliver_booklet(
            job,
            workdir,
            notes,
            document,
            reference,
            meta,
            progress,
            plain_title="جزوهٔ ارائه",
            plain_text=presentation_text,
        )
        if prepared is None:
            await self._settle_non_audio_booklet(job)

    def _note_stage_callback(self, job: Job, progress: Any) -> Any:
        """Map the note pipeline's own stages onto real job states.

        The note pipeline calls this when it enters the deterministic evidence
        gate and the editorial compile, so the reported state is produced by the
        work that is actually running instead of one opaque generating window.
        """

        async def stage(name: str) -> None:
            if name == "validating":
                job.transition_to("validating_notes")
                if progress is not None:
                    await progress.update(88, "اعتبارسنجی جزوه با متن درس")
            elif name == "compiling":
                job.transition_to("compiling_notes")
                if progress is not None:
                    await progress.update(91, "ویرایش نهایی جزوه")

        return stage

    def _note_incomplete_callback(self, job: Job) -> Any:
        """Record that an accepted booklet still omits source facts."""

        async def incomplete(reason: str) -> None:
            job.meta["note_incomplete"] = reason

        return incomplete

    async def _generate_notes(
        self,
        document_text: str | NormalizedDocument,
        job: Job,
        progress: Any,
        *,
        workdir: Path | None = None,
        reference: str = "",
        meta: DocumentMeta | None = None,
    ) -> StructuredNotes | None:
        if not self.settings.note_configured:
            logger.info("note provider not configured; delivering raw only")
            return None
        # A single completion screen is the delivery contract.  In particular,
        # do not push an intermediate Word draft while a later editorial pass
        # may still change the same StructuredNotes model.
        del workdir, reference, meta
        # Unit-level consumers sometimes supply a lightweight mock job without
        # the real Job's mutable metadata dict. Quality metadata is operational
        # observability, never a prerequisite for generating the booklet.
        job_meta = getattr(job, "meta", None)
        if not isinstance(job_meta, dict):
            job_meta = None
        job_scope = enter_job_scope(job.submission_id)
        try:
            try:
                # The booklet pipeline owns generation; the job layer only
                # coordinates input acquisition, processing and delivery.
                notes = await self.deps.booklet_generate(
                    document_text,
                    self.settings,
                    self._http_session(),  # type: ignore[attr-defined]
                    mode=self.settings.note_mode,
                    on_merged=None,
                    on_stage=self._note_stage_callback(job, progress),
                    on_incomplete=self._note_incomplete_callback(job),
                    structure_transcript_fn=self.deps.structure_transcript,
                )
            finally:
                exit_job_scope(job_scope)
            source = document_text.text if isinstance(document_text, NormalizedDocument) else document_text
            finalized = finalize_booklet(
                notes,
                source,
                settings=self.settings,
                mode=self.settings.note_mode,
                stage="generation_boundary",
                verify=False,
            )
            if finalized.notes is None:
                # Normalization failed, which is a generation failure at this
                # stage; the render boundary is the only place that classifies
                # an unusable booklet as ``note_failure="structure"``.
                raise StructuringError("booklet structure is invalid")
            notes = finalized.notes
            quality_state = finalized.quality_state or "VERIFIED"
            if job_meta is not None:
                job_meta["note_quality"] = quality_state
            logger.info(
                "note final job=%s quality=%s outcome=generated",
                job.submission_id, quality_state,
            )
            return notes
        except NoteQualityError as exc:
            if job_meta is not None:
                job_meta["note_failure"] = "quality"
            logger.warning(
                "note quality gate rejected the booklet submission=%s reason=%s fabricated=%d",
                job.submission_id,
                getattr(exc, "reason", "unsupported_facts"),
                getattr(exc, "fabricated", 0),
            )
            await self._reply(
                job,
                "ℹ️ جزوهٔ ساختارمند به‌دلیل نبود پشتوانهٔ کافی در متن درس تأیید نشد؛ "
                "متن خام از دکمهٔ خروجی‌ها در دسترس است.",
            )
            return None
        except Exception as exc:
            if job_meta is not None:
                job_meta["note_failure"] = "provider"
            logger.warning(
                "note generation failed; raw transcript remains available: %s",
                type(exc).__name__,
            )
            await self._reply(
                job,
                "ℹ️ تولید جزوهٔ ساختارمند انجام نشد؛ متن خام از دکمهٔ خروجی‌ها در دسترس است.",
            )
            return None

    async def _generate_presentation_notes(
        self,
        outline: str,
        transcript_text: str,
        job: Job,
        progress: Any,
        *,
        document: str | None = None,
    ) -> StructuredNotes | None:
        if not self.settings.note_configured:
            return None
        if not outline.strip() and not transcript_text.strip():
            return None
        job_scope = enter_job_scope(job.submission_id)
        try:
            try:
                # Same boundary as the transcript path: the job layer calls the
                # booklet pipeline and never implements generation itself.
                # ``structure_presentation`` stays a module-level seam so
                # existing overrides keep working.
                notes = await self.deps.booklet_generate(
                    transcript_text,
                    self.settings,
                    self._http_session(),  # type: ignore[attr-defined]
                    mode=self.settings.note_mode,
                    presentation=True,
                    outline=outline,
                    document=document,
                    on_stage=self._note_stage_callback(job, progress),
                    on_incomplete=self._note_incomplete_callback(job),
                    structure_presentation_fn=(
                        self.deps.structure_presentation_fn or structure_presentation
                    ),
                )
            finally:
                exit_job_scope(job_scope)
            source_document = document or build_presentation_document(outline, transcript_text)
            finalized = finalize_booklet(
                notes,
                source_document,
                settings=self.settings,
                mode=self.settings.note_mode,
                stage="generation_boundary",
                verify=False,
            )
            if finalized.notes is None:
                raise StructuringError("booklet structure is invalid")
            notes = finalized.notes
            job.meta["note_quality"] = finalized.quality_state or "VERIFIED"
            logger.info(
                "note final job=%s quality=%s outcome=generated",
                job.submission_id, job.meta["note_quality"],
            )
            return notes
        except NoteQualityError as exc:
            job.meta["note_failure"] = "quality"
            logger.warning(
                "presentation note quality gate rejected the booklet submission=%s "
                "reason=%s fabricated=%d",
                job.submission_id,
                getattr(exc, "reason", "unsupported_facts"),
                getattr(exc, "fabricated", 0),
            )
            await self._reply(
                job,
                "ℹ️ جزوهٔ ارائه به‌دلیل نبود پشتوانهٔ کافی در متن، تأیید نشد؛ "
                "متن خام ارائه در دسترس است.",
            )
            return None
        except Exception as exc:
            job.meta["note_failure"] = "provider"
            logger.warning(
                "presentation note generation failed: %s", type(exc).__name__
            )
            await self._reply(
                job,
                "ℹ️ تولید جزوهٔ ساختارمند انجام نشد؛ متن خام ارائه در دسترس است.",
            )
            return None

    async def _deliver_booklet(
        self,
        job: Job,
        workdir: Path,
        notes: StructuredNotes | None,
        document: Any,
        reference: str,
        meta: DocumentMeta,
        progress: Any,
        *,
        plain_title: str = "جزوهٔ کلاس",
        plain_text: str | None = None,
    ) -> None:
        """Persist the final booklet files, then show one results message.

        PDF and DOCX are rendered exactly once from the same validated
        ``StructuredNotes`` object.  Their bytes are kept in the database before
        the job work directory is removed, so every later button press merely
        sends a stored file and can never spend credits or invoke a renderer.
        ``plain_*`` remains in this signature for source compatibility with the
        presentation pipeline; an unstructured fallback is deliberately not
        advertised as a polished booklet.
        """
        del workdir, plain_title  # legacy call compatibility only
        if notes is not None:
            source_text = str(plain_text or "")
            if not source_text.strip():
                document_text = getattr(document, "llm_document", None)
                if callable(document_text):
                    try:
                        source_text = str(document_text() or "")
                    except Exception:
                        logger.warning("booklet source could not be read for structural check")
            # The pipeline owns the render-boundary normalization and final
            # acceptance; the job layer only maps the outcome to job metadata
            # and user-facing delivery notices.
            finalized = finalize_booklet(
                notes,
                source_text,
                settings=self.settings,
                mode="full",
                stage="render_boundary",
            )
            if finalized.notes is None:
                logger.warning(
                    "booklet rejected at render boundary: no usable structure submission=%s",
                    job.submission_id,
                )
                notes = None
                job.meta["note_failure"] = "structure"
                job.meta["booklet_render_incomplete"] = True
                job.meta["delivery_failed"] = True
            else:
                notes = finalized.notes
                if isinstance(getattr(job, "meta", None), dict):
                    job.meta["note_quality"] = finalized.quality_state or "VERIFIED"
                    if (
                        not source_text.strip()
                        and getattr(self.settings, "note_strict_grounding", False)
                        and notes.verification_report is None
                    ):
                        job.meta.setdefault("note_quality", "DEGRADED")
        booklet_title = short_title(
            getattr(notes, "title", "") if notes is not None else "",
            fallback=FALLBACK_BOOKLET,
        )
        pdf_ready = False
        docx_ready = False
        review_ready = False
        review_file = None
        notice_parts: list[tuple[str, str]] = []

        def add_notice(kind: str, text: str) -> None:
            if text and all(existing != text for _code, existing in notice_parts):
                notice_parts.append((kind, text))

        if notes is None or not notes.has_content:
            if job.meta.get("note_failure") == "quality":
                add_notice(
                    "notes_quality",
                    "\n\nنکته: جزوهٔ ساختارمند به‌دلیل نبود پشتوانهٔ کافی در متن درس "
                    "تأیید نشد؛ متن خام در دسترس است.",
                )
            elif job.meta.get("note_failure") == "structure":
                add_notice(
                    "notes_structure",
                    "\n\nنکته: متن خام ذخیره شد، اما ساختار جزوه برای رندر معتبر نبود.",
                )
            else:
                add_notice(
                    "notes",
                    "\n\nنکته: جزوهٔ ساختارمند برای این فایل ساخته نشد؛ "
                    "متن خام در دسترس است.",
                )
        else:
            # Accepted, but still missing source facts the bounded repair could
            # not restore: deliver it and say so, instead of calling it verified.
            quality = str(job.meta.get("note_quality") or getattr(notes, "quality_state", "VERIFIED"))
            if quality == "RECOVERED":
                add_notice(
                    "notes_recovered",
                    "\n\nنکته: بخشی از جزوه با بازیابی محافظه‌کارانه و فقط از متن منبع "
                    "ساخته شد؛ متن خام را نیز بررسی کنید.",
                )
            elif quality == "DEGRADED" and (not job.meta.get("note_incomplete") or any(
                issue.code == "removed_unverified_content" for issue in
                (notes.verification_report.issues if notes.verification_report else ())
            )):
                add_notice(
                    "notes_degraded",
                    "\n\nنکته: بخشی از جزوه راستی‌آزمایی نشد؛ برای جزئیات جاافتاده، "
                    "متن خام را نیز بررسی کنید.",
                )
            incomplete_reason = job.meta.get("note_incomplete")
            verification = notes.verification_report
            if verification is not None and not verification.passed and quality not in {"DEGRADED", "RECOVERED"}:
                incomplete_reason = incomplete_reason or "verification_incomplete"
            if incomplete_reason == "missing_numbers":
                add_notice(
                    "notes_incomplete",
                    "\n\nنکته: بخشی از داده‌های عددی متن درس در جزوه نیامده است؛ "
                    "برای اطمینان، متن خام را هم بررسی کنید.",
                )
            elif incomplete_reason == "missing_terms":
                add_notice(
                    "notes_incomplete",
                    "\n\nنکته: بخشی از اصطلاحات متن درس در جزوه نیامده است؛ "
                    "برای اطمینان، متن خام را هم بررسی کنید.",
                )
            elif incomplete_reason and incomplete_reason != "source_recovery":
                add_notice(
                    "notes_incomplete",
                    "\n\nنکته: پوشش جزوه نسبت به متن درس کامل نیست؛ "
                    "برای جزئیات جاافتاده، متن خام را هم بررسی کنید.",
                )
            duration_seconds = (
                int(job.duration_hint)
                if job.duration_hint is not None and job.duration_hint > 0
                else None
            )
            pdf_bytes: bytes | None = None
            docx_bytes: bytes | None = None
            try:
                await progress.update(93, "آماده‌سازی جزوه PDF")
                pdf_bytes = await run_cpu_bound(
                    build_notes_pdf,
                    notes,
                    meta=meta,
                    duration_seconds=duration_seconds,
                    engine=getattr(self.settings, "note_pdf_engine", "typst"),
                )
                await asyncio.to_thread(validate_pdf_artifact, pdf_bytes)
            except Exception:
                pdf_bytes = None
                logger.exception("structured PDF generation failed submission=%s", job.submission_id)
                add_notice(
                    "pdf",
                    "\n\nنکته: فایل PDF جزوه آماده نشد.",
                )
            try:
                await progress.update(94, "آماده‌سازی فایل Word")
                docx_bytes = await asyncio.to_thread(
                    build_notes_docx,
                    notes,
                    fonts=resolve_fonts(),
                    design=resolve_design(),
                    meta=meta,
                )
                await asyncio.to_thread(validate_docx_artifact, docx_bytes)
            except Exception:
                docx_bytes = None
                logger.exception("structured DOCX generation failed submission=%s", job.submission_id)
                add_notice(
                    "docx",
                    "\n\nنکته: فایل Word جزوه آماده نشد.",
                )

            if pdf_bytes is not None:
                try:
                    await self.db.binary_artifact_upsert(
                        job.submission_id,
                        job.user_id,
                        "booklet",
                        filename=notes_pdf_filename(notes, reference),
                        content_type="application/pdf",
                        content=pdf_bytes,
                    )
                    pdf_ready = True
                except Exception:
                    logger.exception("could not persist PDF booklet submission=%s", job.submission_id)
                    add_notice(
                        "pdf_storage",
                        "\n\nنکته: ذخیرهٔ فایل PDF جزوه انجام نشد.",
                    )
            if docx_bytes is not None:
                try:
                    await self.db.binary_artifact_upsert(
                        job.submission_id,
                        job.user_id,
                        "docx",
                        filename=notes_docx_filename(notes, reference),
                        content_type=(
                            "application/vnd.openxmlformats-officedocument."
                            "wordprocessingml.document"
                        ),
                        content=docx_bytes,
                    )
                    docx_ready = True
                except Exception:
                    logger.exception("could not persist DOCX booklet submission=%s", job.submission_id)
                    add_notice(
                        "docx_storage",
                        "\n\nنکته: ذخیرهٔ فایل Word جزوه انجام نشد.",
                    )

            # The interactive review sheet is planned from the same validated
            # notes after the PDF and DOCX are final. Any failure here adds a
            # notice only: the PDF and DOCX bytes above are already stored.
            if pdf_ready or docx_ready:
                from .artifacts import KIND_REVIEW_HTML

                try:
                    review_file = await render_booklet_review(
                        notes,
                        reference=reference,
                        announce=lambda label: progress.update(95, label),
                    )
                except Exception:
                    logger.exception(
                        "review HTML generation failed submission=%s", job.submission_id
                    )
                    add_notice("review_html", texts.NOTICE_REVIEW_HTML)
                if review_file is not None:
                    try:
                        await self.db.binary_artifact_upsert(
                            job.submission_id,
                            job.user_id,
                            KIND_REVIEW_HTML,
                            filename=review_file.filename,
                            content_type="text/html",
                            content=review_file.content,
                        )
                        review_ready = True
                    except Exception:
                        logger.exception(
                            "could not persist review HTML submission=%s", job.submission_id
                        )
                        add_notice("review_html_storage", texts.NOTICE_REVIEW_HTML_STORAGE)

                # The Library retains the editable source text and learning entry
                # points.  It is a virtual record (no automatic Telegram upload);
                # re-download routes use the persisted PDF rather than message ids.
                learning_text = normalize_content_text(source_text)
                try:
                    match = await self.db.library_submission_source_item(
                        job.user_id, job.submission_id
                    )
                    if match is None:
                        item_id = await self.db.library_add(
                            job.user_id,
                            "booklet",
                            0,
                            0,
                            job.submission_id,
                            title=booklet_title,
                            delivered=False,
                            artifact_kind="submission_source",
                        )
                        if learning_text:
                            await self.db.library_set_content(item_id, learning_text)
                    else:
                        item_id = int(match["item_id"])
                        if learning_text:
                            await self.db.library_set_content(item_id, learning_text)
                    # The structured model the renderers used, stored next to
                    # the text cache so it matches the persisted booklet
                    # structure (the submission's notes_json stays the
                    # immutable original). Refreshed on every delivery so a
                    # re-processed submission never serves a stale structure.
                    await self.db.library_set_structured(item_id, notes.to_json())
                except Exception:
                    logger.warning(
                        "could not create virtual booklet library record submission=%s",
                        job.submission_id,
                        exc_info=True,
                    )
            if not (pdf_ready and docx_ready):
                job.meta["delivery_failed"] = True
                job.meta["booklet_render_incomplete"] = True
            if not pdf_ready and not docx_ready:
                add_notice(
                    "booklet_unavailable",
                    "\n\nنکته: فایل‌های جزوه ذخیره نشدند؛ متن خام درس در دسترس است.",
                )

        # Deliver quality notices alongside the artifacts and preserve the
        # partial status and error_kind for operational reporting.
        user_notice_parts = [
            (kind, text)
            for kind, text in notice_parts
            if kind not in _HIDDEN_BOOKLET_NOTICE_KINDS
        ]
        internal_notice_parts = [
            (kind, text)
            for kind, text in notice_parts
            if kind in _HIDDEN_BOOKLET_NOTICE_KINDS
        ]
        if internal_notice_parts:
            logger.info(
                "booklet delivered with hidden quality notice submission=%s kinds=%s",
                job.submission_id,
                ",".join(dict.fromkeys(kind for kind, _text in internal_notice_parts)),
            )
        notice = "".join(text for _kind, text in user_notice_parts)
        notice_kinds = tuple(dict.fromkeys(kind for kind, _text in user_notice_parts))
        notice_kind = notice_kinds[0] if len(notice_kinds) == 1 else (
            "booklet_partial" if notice_kinds else ""
        )
        internal_notice = "".join(text for _kind, text in internal_notice_parts)
        internal_kinds = tuple(
            dict.fromkeys(kind for kind, _text in internal_notice_parts)
        )
        internal_notice_kind = internal_kinds[0] if len(internal_kinds) == 1 else (
            "booklet_partial" if internal_kinds else ""
        )
        await self._deliver_results(
            job,
            document,
            reference,
            has_booklet=pdf_ready,
            has_docx=docx_ready,
            has_review_html=review_ready,
            has_keypoints=bool(getattr(notes, "key_points", ()) or ()),
            progress=progress,
            notice=notice,
            notice_kind=notice_kind,
            internal_notice=internal_notice,
            internal_notice_kind=internal_notice_kind,
        )

    async def _send_telegram_file(
        self, entity: Any, path: Path, **kwargs: Any
    ) -> Message | None:
        path = Path(path)
        file_size = (await run_file_io(path.stat)).st_size
        async with self._upload_semaphore:
            stream = await AsyncFileReader.open(path)
            try:
                return await asyncio.wait_for(
                    self.client.send_file(
                        entity, stream, file_size=file_size, **kwargs
                    ),
                    timeout=self.settings.upload_timeout,
                )
            finally:
                await stream.aclose()

    @staticmethod
    def _speaker_metadata(document: Any) -> tuple[str | None, bool, int]:
        """Durable, anonymous speaker turns for a submission, when available.

        Only facts the engine actually produced are stored: a turn with unknown
        attribution keeps ``speaker_label=None``, and a recording without
        diarization yields no turns at all. No name or count is inferred here.
        """
        if not hasattr(document, "turns_to_json"):
            return None, False, 0
        try:
            turns = document.turns_to_json()
        except Exception:  # pragma: no cover - a malformed document is not fatal
            logger.warning("speaker turns could not be serialized", exc_info=True)
            return None, False, 0
        return (
            turns,
            bool(getattr(document, "diarization_attempted", False)),
            max(0, int(getattr(document, "overlap_count", 0) or 0)),
        )


    # ----------------------------------------------------- button-driven delivery
    async def _deliver_results(
        self,
        job: Job,
        document: Any,
        reference: str,
        *,
        has_booklet: bool,
        has_keypoints: bool,
        has_docx: bool = False,
        has_review_html: bool = False,
        progress: Any | None = None,
        notice: str = "",
        notice_kind: str = "",
        internal_notice: str = "",
        internal_notice_kind: str = "",
    ) -> bool:
        """End the job with one message and a button per artifact.

        This replaces the old two-push ending (transcript file, a chat preview,
        then the booklet). Settlement already happened by the time this runs, so
        every button below is free and may be pressed any number of times.

        ``notice`` is user-visible; ``internal_notice`` is recorded in the
        database (status/error_kind for admin reporting) but never appended
        to the message shown to the user.
        """
        from .artifacts import (
            KIND_BOOKLET,
            KIND_DOCX,
            KIND_KEYPOINTS,
            KIND_QUIZ,
            KIND_REVIEW_HTML,
            KIND_TRANSCRIPT,
            KIND_TXT,
            delivery_markup,
            reference_for,
        )

        speakers = int(getattr(document, "speakers", 0) or 0)
        kinds = {KIND_TRANSCRIPT, KIND_TXT}
        if has_keypoints:
            kinds.add(KIND_KEYPOINTS)
        if has_booklet:
            kinds.update({KIND_BOOKLET, KIND_QUIZ})
        if has_docx:
            kinds.add(KIND_DOCX)
        if has_review_html:
            kinds.add(KIND_REVIEW_HTML)

        # The library is one central submission with independent artifacts:
        # register exactly what exists, so the buttons and the results hub can
        # never advertise a download that was not produced.
        ref = reference_for(job.submission_id)
        # Migration 026's compact registry predates DOCX and has a CHECK
        # constraint for its original kinds. PDF/DOCX availability is recorded
        # in the additive binary-artifact table instead, so never attempt to
        # insert ``docx`` or ``review_html`` into the legacy registry.
        for kind in kinds - {KIND_DOCX, KIND_REVIEW_HTML}:
            try:
                await self.db.artifact_upsert(
                    job.submission_id, job.user_id, kind, reference=ref
                )
            except Exception:
                logger.warning(
                    "artifact registry write failed submission=%s kind=%s",
                    job.submission_id, kind, exc_info=True,
                )
        item_id: int | None = None
        if has_booklet:
            try:
                books = await self.db.library_list_kind(
                    job.user_id, "booklet", limit=50
                )
                match = next(
                    (
                        row
                        for row in books
                        if int(row.get("submission_id") or 0) == job.submission_id
                        and not row.get("unavailable")
                    ),
                    None,
                )
                if match is not None:
                    item_id = int(match["item_id"])
            except Exception:
                logger.warning("booklet lookup failed for delivery buttons", exc_info=True)
        buttons = delivery_markup(
            reference=ref,
            speakers=speakers,
            has_booklet=has_booklet,
            kinds=kinds,
            item_id=item_id,
            learning_available=self.settings.note_configured,
        )
        body = texts.delivery_screen(
            reference=reference,
            speakers=speakers,
            has_booklet=has_booklet,
            has_keypoints=has_keypoints,
            learning_available=self.settings.note_configured,
            has_transcript=KIND_TRANSCRIPT in kinds,
            has_txt=KIND_TXT in kinds,
            has_docx=KIND_DOCX in kinds,
            has_review_html=KIND_REVIEW_HTML in kinds,
            has_learning_item=item_id is not None,
        )
        render_incomplete = bool(job.meta.get("booklet_render_incomplete"))
        if has_booklet or has_docx:
            if job.meta.get("note_incomplete") or job.meta.get("note_quality") in {"DEGRADED", "RECOVERED"}:
                body = "⚠️ فایل جزوه آماده است، اما کامل بودن یا راستی‌آزمایی آن تأیید نشده است."
            else:
                body = texts.BOOKLET_SUCCESS
        elif render_incomplete:
            header = texts.DELIVERY_READY_HEADER.format(reference=reference)
            body = body.replace(header, f"خروجی‌های در دسترس — {reference}", 1)
        # Quality notices are a suffix to the single results message: do not
        # create a competing Telegram interaction or expose any source text.
        # Internal-only notices (hidden booklet-quality warnings) never reach
        # ``body``; they only keep the submission ``partial`` for admin.
        body += notice
        notified = await self._reply(job, body, buttons=buttons)
        if not notified:
            logger.warning(
                "results message could not be delivered submission=%s",
                job.submission_id,
            )
            job.meta["delivery_failed"] = True
        status = (
            "done"
            if notified and not notice and not internal_notice and not render_incomplete
            else "partial"
        )
        status_error = (notice + internal_notice).strip() or None
        # The kind is absent for a fully successful job; the branches below
        # assign a concrete string on every failure path.
        status_kind: str | None
        if notice_kind and internal_notice_kind:
            status_kind = (
                notice_kind
                if notice_kind == internal_notice_kind
                else "booklet_partial"
            )
        else:
            status_kind = (
                internal_notice_kind
                or notice_kind
                or ("booklet_render" if render_incomplete else None)
            )
        if not notified:
            status_error = "\n".join(
                part for part in ("results notification failed", status_error) if part
            )
            status_kind = "notification"
        try:
            await self.db.set_submission_status(
                job.submission_id,
                status,
                error=status_error,
                error_kind=status_kind,
            )
        except Exception:
            job.meta["delivery_failed"] = True
            job.meta["delivery_status_failed"] = True
            logger.exception(
                "could not persist final submission outcome submission=%s",
                job.submission_id,
            )
        # The pack owns exactly what this submission produced. Attaching the
        # assets here (after every artifact already exists) is idempotent, so a
        # re-delivered submission updates the same pack instead of duplicating.
        await self._finalize_study_pack(
            job,
            kinds=kinds,
            status=status,
            error=status_error or "",
            error_kind=status_kind,
        )
        job.meta["outcome"] = status
        if progress is not None:
            if notified and not render_incomplete:
                await progress.complete(
                    texts.BOOKLET_READY if has_booklet or has_docx
                    else texts.DELIVERY_READY_HEADER.format(reference=reference)
                )
            else:
                fail = getattr(progress, "fail", None)
                if callable(fail):
                    await fail(str(job.submission_id))
        return notified

    async def _fetch_artifact(self, event: Any, user_id: int, data: str) -> None:
        """Send one owner-scoped artifact without regenerating a booklet.

        Transcript/key-point views are deterministic projections of their stored
        source rows. PDF and DOCX final bytes were saved at completion, so this
        method only retrieves and sends them.
        """
        from .artifacts import (
            KIND_BOOKLET,
            KIND_DOCX,
            KIND_REVIEW_HTML,
            KIND_TRANSCRIPT,
            KIND_TXT,
            keypoints_artifact,
            parse_callback,
            submission_from_callback,
            transcript_artifact,
        )

        parsed = parse_callback(data)
        submission_id = submission_from_callback(data)
        if parsed is None or submission_id is None:
            await self._ack(event)
            return
        submission = await self.db.submission(submission_id)
        if submission is None or int(submission.user_id) != int(user_id):
            await self._ack(event, texts.DELIVERY_ARTIFACT_GONE, alert=True)
            return
        reference, kind = parsed
        if kind in {KIND_BOOKLET, KIND_DOCX, KIND_REVIEW_HTML}:
            if await self._fetch_persisted_booklet(
                event, user_id, submission_id, kind, reference
            ):
                return
            # Existing installations may contain pre-persistence Word library
            # rows. They remain readable as a legacy booklet, but no new file
            # is generated or mislabelled as a PDF.
            if kind == KIND_BOOKLET:
                await self._fetch_booklet(event, user_id, submission_id)
                return
            await self._ack(event, texts.DELIVERY_ARTIFACT_GONE, alert=True)
            return

        chat = await event.get_input_chat()
        if kind == KIND_TXT:
            import io

            from telethon.tl.types import DocumentAttributeFilename

            body = await transcript_artifact(
                self.db, submission_id, self.settings.raw_text_profile
            )
            if not body:
                await self._ack(event, texts.DELIVERY_ARTIFACT_GONE, alert=True)
                return
            filename = f"{reference}-transcript.txt"
            txt_bytes = body.encode("utf-8")
            try:
                sent = await self.client.send_file(
                    chat,
                    io.BytesIO(txt_bytes),
                    caption=texts.DELIVERY_TRANSCRIPT_READY.format(reference=reference),
                    force_document=True,
                    attributes=[DocumentAttributeFilename(filename)],
                )
            except Exception:
                logger.warning(
                    "txt artifact delivery failed submission=%s", submission_id,
                    exc_info=True,
                )
                await self._ack(event, texts.DELIVERY_ARTIFACT_GONE, alert=True)
                return
            try:
                sent_chat_id = int(
                    getattr(sent, "chat_id", None)
                    or getattr(event, "chat_id", None)
                    or user_id
                )
                sent_msg_id = int(getattr(sent, "id", None) or 0)
                base_title = short_title(
                    Path(str(submission.filename or "")).stem or reference,
                    fallback=reference,
                )
                await self.db.library_record_delivered_file(
                    user_id,
                    "transcript",
                    title=f"{base_title} (متن خام TXT)",
                    chat_id=sent_chat_id,
                    message_id=sent_msg_id,
                    submission_id=submission_id,
                    artifact_kind=KIND_TXT,
                    filename=filename,
                    content_type="text/plain; charset=utf-8",
                    content=txt_bytes,
                )
                await self.db.library_prune(user_id, self.settings.library_max_items)
            except Exception:
                logger.warning(
                    "could not record delivered txt in library submission=%s",
                    submission_id,
                    exc_info=True,
                )
            await self._ack(event)
            return
        if kind == KIND_TRANSCRIPT:
            body = await transcript_artifact(
                self.db, submission_id, self.settings.raw_text_profile
            )
            heading = texts.DELIVERY_TRANSCRIPT_READY.format(reference=reference)
        else:
            body = await keypoints_artifact(self.db, submission_id)
            heading = texts.DELIVERY_KEYPOINTS_READY.format(reference=reference)
        if not body:
            await self._ack(event, texts.DELIVERY_ARTIFACT_GONE, alert=True)
            return
        body = f"{heading}\n\n{body}"
        try:
            for page in render_pages(body):
                if not page.strip():
                    continue
                await self.client.send_message(chat, page, parse_mode="html")
        except Exception:
            logger.warning(
                "could not deliver %s artifact submission=%s",
                kind,
                submission_id,
                exc_info=True,
            )
            await self._ack(event, texts.DELIVERY_ARTIFACT_GONE, alert=True)
            return
        await self._ack(event)

    async def _fetch_persisted_booklet(
        self,
        event: Any,
        user_id: int,
        submission_id: int,
        kind: str,
        reference: str,
    ) -> bool:
        """Send one exact stored blob (PDF, DOCX or HTML); return whether it existed."""
        from .artifacts import KIND_REVIEW_HTML

        artifact = await self.db.binary_artifact(submission_id, user_id, kind)
        if artifact is None:
            return False
        import io

        from telethon.tl.types import DocumentAttributeFilename

        tracking_started = False
        try:
            tracking_started = await self.db.binary_artifact_delivery_started(
                submission_id, user_id, kind
            )
        except Exception:
            logger.warning(
                "could not start artifact delivery tracking submission=%s kind=%s",
                submission_id, kind, exc_info=True,
            )

        async def finish_tracking(*, succeeded: bool, error_kind: str | None = None) -> None:
            if not tracking_started:
                return
            try:
                await self.db.binary_artifact_delivery_finished(
                    submission_id,
                    user_id,
                    kind,
                    succeeded=succeeded,
                    error_kind=error_kind,
                )
            except Exception:
                logger.warning(
                    "could not finish artifact delivery tracking submission=%s kind=%s",
                    submission_id, kind, exc_info=True,
                )

        raw_content = artifact.get("content")
        content = bytes(raw_content) if raw_content is not None else b""
        filename = Path(str(artifact.get("filename") or "")).name
        if not content or not filename:
            logger.warning(
                "stored %s artifact is malformed submission=%s", kind, submission_id
            )
            await finish_tracking(succeeded=False, error_kind="artifact_malformed")
            await self._ack(event, texts.DELIVERY_ARTIFACT_GONE, alert=True)
            return True
        labels = {
            "booklet": "📘 جزوه PDF",
            "docx": "📄 نسخه Word",
            "review_html": "🌐 جزوه مرور تعاملی HTML",
        }
        label = labels.get(kind, "📘 جزوه")
        # The HTML sheet is sent as an explicit text/html document so Telegram
        # never previews or re-encodes it; the bytes are the stored file.
        extra: dict[str, Any] = (
            {"mime_type": "text/html"} if kind == KIND_REVIEW_HTML else {}
        )
        try:
            sent = await self.client.send_file(
                await event.get_input_chat(),
                io.BytesIO(content),
                caption=f"{label} — {reference}",
                force_document=True,
                attributes=[DocumentAttributeFilename(filename)],
                **extra,
            )
        except Exception:
            logger.warning(
                "stored %s delivery failed submission=%s", kind, submission_id,
                exc_info=True,
            )
            await finish_tracking(succeeded=False, error_kind="telegram_send")
            await self._ack(event, texts.DELIVERY_ARTIFACT_RETRY, alert=True)
            return True
        await finish_tracking(succeeded=True)
        try:
            raw_chat_id = getattr(sent, "chat_id", None)
            if not isinstance(raw_chat_id, int) or isinstance(raw_chat_id, bool):
                raw_chat_id = getattr(event, "chat_id", None)
            sent_chat_id = (
                raw_chat_id
                if isinstance(raw_chat_id, int) and not isinstance(raw_chat_id, bool)
                else int(user_id)
            )
            raw_msg_id = getattr(sent, "id", None)
            sent_msg_id = (
                raw_msg_id
                if isinstance(raw_msg_id, int) and not isinstance(raw_msg_id, bool)
                else 0
            )
            source_row = await self.db.library_submission_source_item(
                user_id, submission_id
            )
            source_title = (
                str(source_row.get("title") or "").strip()
                if source_row is not None
                else ""
            )
            source_text = (
                str(source_row.get("content_text") or "")
                if source_row is not None and source_row.get("content_text")
                else await self.db.library_submission_source_text(
                    user_id, submission_id
                )
            )
            suffix_map = {
                "booklet": "PDF",
                "docx": "Word",
                "review_html": "مرور HTML",
            }
            display_base = short_title(
                source_title or Path(filename).stem,
                fallback=FALLBACK_BOOKLET,
            )
            display_title = f"{display_base} ({suffix_map.get(kind, kind)})"
            await self.db.library_record_delivered_file(
                user_id,
                "booklet",
                title=display_title,
                chat_id=sent_chat_id,
                message_id=sent_msg_id,
                submission_id=submission_id,
                artifact_kind=kind,
                content_text=source_text,
            )
            await self.db.library_prune(user_id, self.settings.library_max_items)
        except Exception:
            logger.warning(
                "could not record delivered booklet in library submission=%s kind=%s",
                submission_id,
                kind,
                exc_info=True,
            )
        await self._ack(event)
        return True

    async def _fetch_booklet(self, event: Any, user_id: int, submission_id: int) -> None:
        """Forward a legacy pre-persistence Word booklet for its owner only."""
        submission = await self.db.submission(submission_id)
        if submission is None or int(submission.user_id) != int(user_id):
            await self._ack(event, texts.DELIVERY_ARTIFACT_GONE, alert=True)
            return
        rows = await self.db.library_list_kind(user_id, "booklet", limit=50)
        match = next(
            (
                row
                for row in rows
                if int(row.get("submission_id") or 0) == submission_id
                and int(row.get("chat_id") or 0)
                and int(row.get("message_id") or 0)
                and not row.get("unavailable")
            ),
            None,
        )
        if match is None:
            await self._ack(event, texts.DELIVERY_ARTIFACT_GONE, alert=True)
            return
        try:
            await self.client.forward_messages(
                await event.get_input_chat(),
                [int(match["message_id"])],
                from_peer=int(match["chat_id"]),
            )
        except Exception:
            logger.warning(
                "could not forward legacy booklet submission=%s", submission_id,
                exc_info=True,
            )
            await self.db.library_mark_unavailable(int(match["item_id"]))
            await self._ack(event, texts.DELIVERY_ARTIFACT_GONE, alert=True)
            return
        await self._ack(event)

