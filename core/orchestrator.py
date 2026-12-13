"""
오케스트레이터 모듈 (Orchestrator Module)

목적: 작업 큐를 폴링하여 파이프라인을 순차 실행하는 조율 레이어.
주요 기능:
    - 작업 큐에서 대기 중인 작업을 주기적으로 폴링
    - 파이프라인 실행 및 작업 상태 업데이트
    - 서멀 매니저와 연동한 쿨다운 관리
    - WebSocket을 통한 실시간 이벤트 브로드캐스트
의존성: core.job_queue, core.pipeline, core.thermal_manager, api.websocket
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import stat
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from config import AppConfig, AutoProcessingConfig
from core.io_utils import atomic_write_json
from core.job_queue import (
    InvalidTransitionError,
    JobNotFoundError,
    JobStatus,
    RetranscribeClaim,
    cleanup_retranscribe_staging,
    parse_audio_rejection_claim,
    parse_cancellation_claim,
    parse_delete_claim,
    parse_retranscribe_claim,
    parse_stt_ab_source_claim,
    rollback_retranscribe_staging,
)
from core.meeting_mutation import MeetingMutationCoordinator
from core.nightly_window import (
    NIGHTLY_ACTIONS,
    NightlyWindowClosed,
    current_window,
    run_during_window,
)
from core.perf_stats import PerfStats
from core.pipeline import InvalidInputError, PipelineManager, PipelineStep
from core.quarantine import restore_from_quarantine
from core.stage_work_queue import StageWorkQueue, StageWorkSpec
from core.stt_model_registry import local_stt_engine

logger = logging.getLogger(__name__)

_NIGHTLY_MEMORY_DEFERRED = "메모리가 부족해 다음 예약 시간에 이어서 처리합니다."


class JobProcessor:
    """작업 큐를 폴링하여 파이프라인을 실행하는 프로세서.

    일정 간격으로 작업 큐를 확인하고, 대기 중인 작업이 있으면
    파이프라인을 실행하여 처리한다. 서멀 매니저로 과열을 방지하고,
    WebSocket으로 상태 변화를 실시간 전달한다.

    Args:
        job_queue: 비동기 작업 큐
        pipeline: 파이프라인 매니저
        thermal_manager: 서멀 매니저
        ws_manager: WebSocket 연결 매니저 (선택)
        poll_interval: 폴링 주기 (초, 기본값: 5.0)
    """

    def __init__(
        self,
        job_queue: Any,
        pipeline: Any,
        thermal_manager: Any,
        ws_manager: Any | None = None,
        poll_interval: float = 5.0,
    ) -> None:
        """JobProcessor를 초기화한다.

        Args:
            job_queue: 비동기 작업 큐 (AsyncJobQueue)
            pipeline: 파이프라인 매니저 (PipelineManager)
            thermal_manager: 서멀 매니저 (ThermalManager)
            ws_manager: WebSocket 연결 매니저 (ConnectionManager, 선택)
            poll_interval: 폴링 주기 (초)
        """
        self._job_queue = job_queue
        self._pipeline = pipeline
        self._thermal_manager = thermal_manager
        self._ws_manager = ws_manager
        self._poll_interval = poll_interval
        self._nightly_config = getattr(getattr(pipeline, "_config", None), "auto_processing", None)
        self._running = False
        self._task: asyncio.Task[None] | None = None

        # 사용자 취소 요청 집합. API 가 meeting_id 를 추가하면
        # _process_job 의 on_step_start 콜백이 단계 경계에서 감지하여
        # asyncio.CancelledError 를 발생시키고 작업을 recorded 로 되돌린다.
        self._cancellation_requests: set[str] = set()
        self._bulk_session_id = str(uuid4())
        self._stage_work_queue: StageWorkQueue | None = None

        # 단계별 성능 통계 (EMA) — ETA 예측 및 이상 탐지용
        self._perf_stats: PerfStats | None
        try:
            self._perf_stats = PerfStats.load()
        except Exception as e:
            logger.warning(f"perf_stats 초기화 실패 (예측 비활성화): {e}")
            self._perf_stats = None

        logger.info(f"JobProcessor 초기화: poll_interval={poll_interval}초")

    def request_cancellation(self, meeting_id: str) -> None:
        """진행 중인 회의에 대해 취소 요청을 등록한다.

        다음 파이프라인 단계 경계(`on_step_start`)에서 감지되어
        `asyncio.CancelledError` 가 발생하고, `_process_job` 에서
        잡아 작업을 `recorded` 상태로 되돌린다.

        주의: 이 메서드는 즉시 작업을 중단시키지 않는다. 현재 실행 중인
        단계(예: 전사)가 끝난 뒤 다음 단계 시작 직전에 취소된다.

        Args:
            meeting_id: 취소할 회의 ID
        """
        self._cancellation_requests.add(meeting_id)
        logger.info(f"취소 요청 등록: meeting_id={meeting_id}")

    def is_cancellation_requested(self, meeting_id: str) -> bool:
        """해당 회의에 대해 취소 요청이 있는지 확인한다."""
        return meeting_id in self._cancellation_requests

    def _is_job_cancellation_requested(self, meeting_id: str, job_id: int) -> bool:
        """메모리 flag 또는 durable DB claim에 남은 취소 요청을 확인한다."""
        if meeting_id in self._cancellation_requests:
            return True
        try:
            job = self._job_queue.queue.get_job(job_id)
        except Exception as exc:
            logger.debug("durable 취소 claim 조회 실패: job_id=%s, error=%s", job_id, exc)
            return False
        return (
            job.status == JobStatus.RECORDING.value
            and parse_cancellation_claim(str(job.requested_action or "")) is not None
        )

    @property
    def is_running(self) -> bool:
        """프로세서 실행 중 여부를 반환한다."""
        return self._running

    async def start(self) -> None:
        """작업 루프를 시작한다.

        이미 실행 중이면 무시한다.
        시작 전에 진행 중 상태에 남아 있는 orphaned 작업들을 queued로 복구한다.
        백그라운드 태스크로 _run_loop를 실행한다.
        """
        if self._running:
            logger.warning("JobProcessor가 이미 실행 중입니다.")
            return

        await self._recover_orphaned_jobs()
        self._running = True
        self._task = asyncio.create_task(self._run_loop())
        logger.info("JobProcessor 시작")

    async def _recover_orphaned_jobs(self) -> None:
        """앱 비정상 종료로 진행 중 상태에 남은 작업을 queued로 복구한다.

        앱이 죽으면 transcribing/diarizing/merging/embedding 등 진행 상태 작업이
        rollback 되지 않아 영구 stuck 된다. 시작 시 이런 orphaned 작업을
        force_set_status로 queued로 되돌려 재처리를 가능하게 한다.
        개별 작업 복구가 실패해도 다른 작업의 복구는 계속 진행한다.
        """
        # 진행 중으로 간주되는 상태들 (JobStatus 가 str 을 상속하므로 값 비교 가능)
        in_progress_statuses = {
            JobStatus.TRANSCRIBING.value,
            JobStatus.DIARIZING.value,
            JobStatus.MERGING.value,
            JobStatus.EMBEDDING.value,
        }
        config = getattr(self._pipeline, "_config", None)
        if isinstance(config, AppConfig):
            try:
                from steps.openai_transcriber import cleanup_stale_openai_temp_dirs

                removed_temp_dirs = await asyncio.to_thread(
                    cleanup_stale_openai_temp_dirs,
                    config,
                )
                if removed_temp_dirs:
                    logger.warning(
                        "중단된 OpenAI 임시 오디오 정리: %s건",
                        removed_temp_dirs,
                    )
            except Exception as exc:
                logger.error("중단된 OpenAI 임시 오디오 정리 실패: %s", exc)
            try:
                from core.ab_test_runner import recover_orphaned_tests

                recovered_tests = await asyncio.to_thread(recover_orphaned_tests, config)
                if recovered_tests:
                    logger.warning("중단된 A/B 테스트 metadata 복구: %s건", recovered_tests)
            except Exception as exc:
                logger.error("중단된 A/B 테스트 metadata 복구 실패: %s", exc)
        try:
            all_jobs = await self._job_queue.get_all_jobs()
        except Exception as e:
            logger.error(f"orphaned 작업 조회 실패: {e}")
            return

        # 사용자 취소 요청은 process-local flag보다 먼저 DB claim으로 남는다.
        # 응답 직후 SIGKILL되어도 외부 업로드를 queued로 재개하지 않고 recorded로
        # 확정한 뒤 일반 orphan 복구를 진행한다.
        for job in all_jobs:
            if job.status != JobStatus.RECORDING.value:
                continue
            cancellation_claim = parse_cancellation_claim(
                str(getattr(job, "requested_action", ""))
            )
            if cancellation_claim is None:
                continue
            try:
                await asyncio.to_thread(
                    self._job_queue.queue.finalize_cancellation_claim,
                    job.id,
                )
                logger.warning("중단된 사용자 취소 claim 확정: meeting_id=%s", job.meeting_id)
            except Exception as exc:
                logger.error(
                    "중단된 사용자 취소 claim 확정 실패: job_id=%s, error=%s",
                    job.id,
                    exc,
                )

        # 삭제 claim은 quarantine/index purge/DB commit을 묶는 durable journal이다.
        # 중단된 source를 먼저 입력 폴더로 복구하고, purge 진입 후라면
        # reindex marker를 남긴 뒤에만 원래 terminal 상태로 되돌린다.
        for job in all_jobs:
            if job.status != JobStatus.RECORDING.value:
                continue
            delete_claim = parse_delete_claim(str(getattr(job, "requested_action", "")))
            if delete_claim is None:
                continue
            try:
                if delete_claim.phase == "committing":
                    from steps.openai_transcriber import (
                        cleanup_meeting_openai_resume_caches,
                    )

                    config = getattr(self._pipeline, "_config", None)
                    if not isinstance(config, AppConfig):
                        raise RuntimeError("파이프라인 설정을 찾을 수 없습니다")
                    await asyncio.to_thread(
                        cleanup_meeting_openai_resume_caches,
                        config,
                        job.meeting_id,
                    )
                    await asyncio.to_thread(
                        self._job_queue.queue.delete_claimed_job,
                        job.id,
                        delete_claim.token,
                    )
                    logger.warning(
                        "중단된 회의 삭제 roll-forward 완료: meeting_id=%s",
                        job.meeting_id,
                    )
                    continue
                if delete_claim.source_identity is not None:
                    await asyncio.to_thread(
                        restore_from_quarantine,
                        Path(delete_claim.source_path),
                        Path(delete_claim.quarantine_path),
                        expected_identity=delete_claim.source_identity,
                        reason=f"중단된 회의 삭제 rollback: {job.meeting_id}",
                    )
                if (
                    delete_claim.phase == "purging"
                    and delete_claim.original_status == JobStatus.COMPLETED.value
                ):
                    config = getattr(self._pipeline, "_config", None)
                    if config is None:
                        raise RuntimeError("파이프라인 설정을 찾을 수 없습니다")
                    checkpoints_root = self._configured_storage_root(
                        config,
                        "checkpoints_dir",
                        config.paths.resolved_checkpoints_dir,
                    )
                    await asyncio.to_thread(
                        self._write_retranscribe_recovery_marker,
                        checkpoints_root,
                        job.meeting_id,
                        delete_claim,
                        reason="회의 삭제 index purge 중 종료되어 재색인이 필요합니다.",
                    )
                    if isinstance(config, AppConfig):
                        from core.reindex_recovery import (
                            consume_reindex_required_marker,
                            reindex_meeting_artifacts,
                        )

                        model_manager = getattr(self._pipeline, "_model_manager", None)
                        if model_manager is None:
                            raise RuntimeError("재색인용 모델 관리자를 찾을 수 없습니다")
                        meeting_mutation_coordinator = getattr(
                            self._pipeline,
                            "meeting_mutation_coordinator",
                            None,
                        )
                        if not isinstance(
                            meeting_mutation_coordinator,
                            MeetingMutationCoordinator,
                        ):
                            raise RuntimeError("회의 mutation coordinator를 찾을 수 없습니다")
                        await reindex_meeting_artifacts(
                            config,
                            model_manager,
                            job.meeting_id,
                            meeting_mutation_coordinator=meeting_mutation_coordinator,
                        )
                        await asyncio.to_thread(
                            consume_reindex_required_marker,
                            config,
                            job.meeting_id,
                        )
                await asyncio.to_thread(
                    self._job_queue.queue.restore_delete_claim,
                    job.id,
                    delete_claim.token,
                )
                logger.warning(
                    "중단된 회의 삭제 claim 복구: meeting_id=%s, status=%s",
                    job.meeting_id,
                    delete_claim.original_status,
                )
            except Exception as exc:
                logger.error(
                    "중단된 회의 삭제 claim 복구 실패: job_id=%s, error=%s",
                    job.id,
                    exc,
                )

        for job in all_jobs:
            if job.status != JobStatus.RECORDING.value:
                continue
            stt_ab_claim = parse_stt_ab_source_claim(str(getattr(job, "requested_action", "")))
            if stt_ab_claim is None:
                continue
            try:
                await asyncio.to_thread(
                    self._job_queue.queue.restore_stt_ab_test_claim,
                    job.id,
                    stt_ab_claim.token,
                )
                logger.warning(
                    "중단된 STT A/B source lease 복구: meeting_id=%s",
                    job.meeting_id,
                )
            except Exception as exc:
                logger.error(
                    "중단된 STT A/B source lease 복구 실패: job_id=%s, error=%s",
                    job.id,
                    exc,
                )

        # watcher가 복구할 audio-rejection claim은 recording 상태를 durable
        # transaction lock으로 사용한다. watcher가 비활성/실패한 startup에서도
        # generic orphan 복구가 이 marker를 queued/recorded로 풀지 않도록 명시한다.
        audio_rejection_claim_ids: set[int] = set()
        for job in all_jobs:
            if job.status != JobStatus.RECORDING.value:
                continue
            audio_rejection_claim = parse_audio_rejection_claim(
                str(getattr(job, "requested_action", ""))
            )
            if audio_rejection_claim is None:
                continue
            audio_rejection_claim_ids.add(job.id)
            logger.warning(
                "중단된 audio rejection claim 보존: job_id=%s, meeting_id=%s, token=%s",
                job.id,
                job.meeting_id,
                audio_rejection_claim.token,
            )

        # 재전사 claim은 일반 recording과 달리 원래 completed/failed 상태와
        # staging 위치를 payload에 보존한다. 파일을 먼저 원복하고 token CAS로
        # DB를 되돌려야 crash 시 산출물/상태가 함께 유실되지 않는다.
        retranscribe_claims: list[tuple[Any, RetranscribeClaim]] = []
        for job in all_jobs:
            if job.status != JobStatus.RECORDING.value:
                continue
            retranscribe_claim = parse_retranscribe_claim(
                str(getattr(job, "requested_action", ""))
            )
            if retranscribe_claim is not None:
                retranscribe_claims.append((job, retranscribe_claim))

        for job, retranscribe_claim in retranscribe_claims:
            try:
                config = getattr(self._pipeline, "_config", None)
                if config is None:
                    raise RuntimeError("파이프라인 설정을 찾을 수 없습니다")
                checkpoints_root = self._configured_storage_root(
                    config,
                    "checkpoints_dir",
                    config.paths.resolved_checkpoints_dir,
                )
                outputs_root = self._configured_storage_root(
                    config,
                    "outputs_dir",
                    config.paths.resolved_outputs_dir,
                )
                if retranscribe_claim.phase == "committing":
                    await asyncio.to_thread(
                        cleanup_retranscribe_staging,
                        checkpoints_root,
                        outputs_root,
                        job.meeting_id,
                        retranscribe_claim.token,
                    )
                    await asyncio.to_thread(
                        self._job_queue.queue.reset_for_retranscribe,
                        job.id,
                        retranscribe_claim.token,
                    )
                    logger.warning(
                        "중단된 재전사 commit 완료: meeting_id=%s, token=%s",
                        job.meeting_id,
                        retranscribe_claim.token,
                    )
                    continue
                await asyncio.to_thread(
                    rollback_retranscribe_staging,
                    checkpoints_root,
                    outputs_root,
                    job.meeting_id,
                    retranscribe_claim.token,
                )
                if retranscribe_claim.phase == "purging":
                    await asyncio.to_thread(
                        self._write_retranscribe_recovery_marker,
                        checkpoints_root,
                        job.meeting_id,
                        retranscribe_claim,
                    )
                await asyncio.to_thread(
                    self._job_queue.queue.restore_retranscribe_claim,
                    job.id,
                    retranscribe_claim.token,
                )
                logger.warning(
                    "중단된 재전사 claim 복구: meeting_id=%s, phase=%s, status=%s",
                    job.meeting_id,
                    retranscribe_claim.phase,
                    retranscribe_claim.original_status,
                )
            except Exception as e:
                # 파일 원복/marker가 완결되지 않았다면 recording claim을 그대로
                # 두어 다음 startup에서 다시 복구한다. queued로 덮어쓰지 않는다.
                logger.error(
                    "중단된 재전사 claim 복구 실패: job_id=%s, meeting_id=%s, phase=%s, error=%s",
                    job.id,
                    job.meeting_id,
                    retranscribe_claim.phase,
                    e,
                )

        orphaned = [
            job
            for job in all_jobs
            if job.status in in_progress_statuses and job.id not in audio_rejection_claim_ids
        ]
        if not orphaned:
            return

        recovered = 0
        for job in orphaned:
            try:
                # VALID_TRANSITIONS 에 역방향 전이가 없으므로 force_set_status 사용
                await asyncio.to_thread(
                    self._job_queue.queue.force_set_status,
                    job.id,
                    JobStatus.QUEUED,
                    error_message="",
                )
                logger.warning(f"orphaned 작업 복구: {job.meeting_id} ({job.status} → queued)")
                recovered += 1
            except Exception as e:
                logger.error(
                    f"orphaned 작업 복구 실패: job_id={job.id}, "
                    f"meeting_id={job.meeting_id}, status={job.status}, error={e}"
                )
        logger.info(f"orphaned 작업 복구 완료: {recovered}/{len(orphaned)}건")

    @staticmethod
    def _configured_storage_root(config: Any, field_name: str, fallback: Path) -> Path:
        """resolve()가 숨긴 base symlink를 보존한 lexical storage root를 반환한다."""
        raw_base = getattr(config.paths, "base_dir", None)
        raw_child = getattr(config.paths, field_name, None)
        if isinstance(raw_base, (str, Path)) and isinstance(raw_child, (str, Path)):
            lexical_base = Path(raw_base).expanduser().absolute()
            child = Path(raw_child).expanduser()
            if child == Path(".") or ".." in child.parts or "\x00" in str(child):
                raise ValueError(
                    f"{field_name}은 base_dir 하위 상대경로여야 합니다: {raw_child!r}"
                )
            candidate = (
                child.absolute() if child.is_absolute() else (lexical_base / child).absolute()
            )
            try:
                relative = candidate.relative_to(lexical_base)
            except ValueError as exc:
                raise ValueError(f"{field_name}이 base_dir 밖을 가리킵니다: {candidate}") from exc
            if not relative.parts:
                raise ValueError(f"{field_name}은 base_dir 하위 경로여야 합니다")
            return candidate
        return Path(fallback).expanduser().absolute()

    def _write_retranscribe_recovery_marker(
        self,
        checkpoints_root: Path,
        meeting_id: str,
        claim: Any,
        *,
        reason: str = "재전사 index purge 도중 앱이 종료되어 재색인이 필요합니다.",
    ) -> None:
        """purge 진입 후 crash한 회의에 재색인 필요 marker를 원자 기록한다."""
        PipelineManager._validate_meeting_id(meeting_id)
        lexical_root = PipelineManager._validate_storage_directory(
            checkpoints_root,
            label="retranscribe recovery checkpoint root",
        )
        meeting_dir = lexical_root / meeting_id
        if meeting_dir.parent != lexical_root:
            raise InvalidInputError(f"유효하지 않은 회의 ID입니다: {meeting_id!r}")
        PipelineManager._validate_storage_directory(
            meeting_dir,
            label="retranscribe recovery meeting",
        )
        marker_path = PipelineManager._validate_storage_artifact(
            meeting_dir / "reindex_required.json",
            label="retranscribe recovery marker",
        )
        atomic_write_json(
            marker_path,
            {
                "meeting_id": meeting_id,
                "reason": reason,
                "claim_token": claim.token,
                "claim_phase": claim.phase,
                "created_at": datetime.now().isoformat(),
                "recommended_action": f"POST /api/meetings/{meeting_id}/reindex",
            },
            backup=False,
        )

    async def stop(self) -> None:
        """작업 루프를 중지한다.

        실행 중이 아니면 무시한다.
        백그라운드 태스크를 취소하고 완료를 대기한다.
        """
        if not self._running:
            return

        self._running = False
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        logger.info("JobProcessor 중지")

    async def _run_loop(self) -> None:
        """작업 큐를 주기적으로 폴링하는 메인 루프.

        _running이 False가 되거나 태스크가 취소되면 종료한다.
        각 사이클: 작업 조회 → 작업 처리 → 대기 반복.
        """
        logger.info("작업 루프 시작")
        try:
            while self._running:
                try:
                    if self._native_cleanup_pending():
                        await asyncio.sleep(self._poll_interval)
                        continue
                    job = await self._get_next_job()
                    if job is not None:
                        cohort = await self._select_bulk_cohort(job)
                        if len(cohort) > 1:
                            await self._process_bulk_cohort(cohort)
                        else:
                            await self._process_job(job)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(f"작업 루프 사이클 에러: {e}")

                await asyncio.sleep(self._poll_interval)
        except asyncio.CancelledError:
            logger.info("작업 루프 취소됨")
            raise

    def update_auto_processing_config(self, config: AutoProcessingConfig) -> None:
        """설정 변경 직후 대기 작업과 실행 중인 야간 작업 모두 새 시간대를 따른다."""
        self._nightly_config = config

    def _night_seconds_left(self) -> float:
        """예약 작업을 허용하는 남은 시간을 현재 로컬 벽시계로 계산한다."""
        now = datetime.now()
        window = current_window(self._nightly_config, now) if self._nightly_config else None
        return (window[1] - now).total_seconds() if window else 0.0

    def _job_ready_now(self, job: Any) -> bool:
        """야간 대기열만 시간대와 이번 창 메모리 보류 여부를 확인한다."""
        if getattr(job, "requested_action", "") not in NIGHTLY_ACTIONS:
            return True
        now = datetime.now()
        window = current_window(self._nightly_config, now) if self._nightly_config else None
        if not window:
            return False
        return (
            str(job.error_message) != _NIGHTLY_MEMORY_DEFERRED
            or str(job.updated_at) < window[0].isoformat()
        )

    async def _get_next_job(self) -> Any | None:
        """큐에서 다음 대기 작업을 가져온다.

        Returns:
            대기 중인 첫 번째 Job 또는 None
        """
        try:
            pending = await self._job_queue.get_pending_jobs()
            for job in pending:
                if self._job_ready_now(job):
                    return job
            return None
        except Exception as e:
            logger.error(f"작업 큐 조회 실패: {e}")
            return None

    async def _select_bulk_cohort(self, first_job: Any) -> list[Any]:
        """명시적 opt-in에서 같은 로컬 full 요청 두 건까지만 고정한다."""
        config = getattr(self._pipeline, "_config", None)
        pipeline_config = getattr(config, "pipeline", None)
        if (
            getattr(pipeline_config, "bulk_stage_batching", False) is not True
            or getattr(pipeline_config, "checkpoint_enabled", False) is not True
        ):
            return [first_job]
        max_items = getattr(pipeline_config, "bulk_max_items", 2)
        if not isinstance(max_items, int) or isinstance(max_items, bool):
            return [first_job]
        max_items = max(1, min(max_items, 2))
        batch_count = getattr(self._thermal_manager, "batch_count", 0)
        batch_limit = getattr(getattr(config, "thermal", None), "batch_size", 2)
        if isinstance(batch_count, int) and isinstance(batch_limit, int):
            max_items = min(max_items, max(1, batch_limit - batch_count))
        if (
            first_job.requested_action != "full"
            or first_job.stt_provider != "local"
            or not first_job.stt_model
            or max_items < 2
            or not self._has_bulk_source(first_job)
        ):
            return [first_job]
        pending = await self._job_queue.get_pending_jobs()
        cohort = [first_job]
        for job in pending:
            if job.id == first_job.id:
                continue
            if (
                job.requested_action == "full"
                and job.stt_provider == "local"
                and job.stt_model == first_job.stt_model
                and self._has_bulk_source(job)
            ):
                cohort.append(job)
                if len(cohort) >= max_items:
                    break
        return cohort

    @staticmethod
    def _has_bulk_source(job: Any) -> bool:
        """원본 없는 checkpoint 재개와 symlink 입력은 기존 단건 admission에 맡긴다."""
        try:
            return stat.S_ISREG(Path(job.audio_path).lstat().st_mode)
        except (OSError, TypeError, ValueError):
            return False

    @staticmethod
    def _bulk_input_fingerprint(job: Any) -> str:
        """경로를 저장하지 않고 원본의 no-follow metadata fingerprint를 만든다."""
        source: tuple[int, ...]
        try:
            identity = Path(job.audio_path).lstat()
            source = (identity.st_dev, identity.st_ino, identity.st_size, identity.st_mtime_ns)
        except OSError:
            # 실제 입력 admission은 PipelineManager가 기존 계약대로 처리한다.
            source = ()
        payload = json.dumps([job.meeting_id, job.id, source], separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _native_cleanup_pending(self) -> bool:
        """이전 native 실행이 실제로 종료되지 않았다면 새 작업 선점을 보류한다."""
        manager = getattr(self._pipeline, "_model_manager", None)
        get_status = getattr(manager, "get_status", None)
        if not callable(get_status) or asyncio.iscoroutinefunction(get_status):
            return False
        status = get_status()
        return isinstance(status, dict) and status.get("native_cleanup_pending") is True

    def _bulk_llm_snapshot(self) -> str:
        """비밀 필드가 없는 LLMConfig 전체를 고정하여 옵션 변경도 감지한다."""
        llm = self._pipeline._config.llm
        dump = getattr(llm, "model_dump", None)
        values = dump(mode="json") if callable(dump) else vars(llm)
        return json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    async def _process_bulk_cohort(self, jobs: list[Any]) -> None:
        """유한 묶음의 단계를 순차 실행하고 기존 jobs/checkpoint를 복구 기준으로 둔다.

        단계 큐는 이번 실행의 감사 기록이다. 과거 세션의 native 종료를 확인하지
        못한 running 기록은 자동 회수하지 않는다. pyannote와 e5 수명은 그대로 둔다.
        """
        if self._stage_work_queue is None:
            stage_queue = StageWorkQueue(self._job_queue.queue.db_path)
            await asyncio.to_thread(stage_queue.initialize)
            self._stage_work_queue = stage_queue
        stage_queue = self._stage_work_queue
        cohort_id = str(uuid4())
        config = self._pipeline._config
        llm_snapshot = self._bulk_llm_snapshot()
        llm_model = (
            config.llm.mlx_model_name if config.llm.backend == "mlx" else config.llm.model_name
        )
        phases = (
            ("transcribe", PipelineStep.TRANSCRIBE, local_stt_engine(jobs[0].stt_model)),
            ("merge", PipelineStep.MERGE, None),
            ("summarize", PipelineStep.SUMMARIZE, "exaone"),
            ("embed", None, None),
        )
        specs = []
        fingerprints = {job.meeting_id: self._bulk_input_fingerprint(job) for job in jobs}
        for job in jobs:
            previous: str | None = None
            for phase, _stop_after, model_name in phases:
                model_snapshot = {"model": job.stt_model, "provider": "local"}
                if model_name == "exaone":
                    model_snapshot = {
                        "model": llm_model,
                        "provider": config.llm.backend,
                        "options": json.loads(llm_snapshot),
                    }
                specs.append(
                    StageWorkSpec(
                        meeting_id=job.meeting_id,
                        generation=cohort_id,
                        stage=phase,
                        dependencies=() if previous is None else (previous,),
                        input_fingerprint=fingerprints[job.meeting_id],
                        model_snapshot=model_snapshot,
                    )
                )
                previous = phase
        await asyncio.to_thread(stage_queue.enqueue_cohort, cohort_id, specs)
        active = {job.meeting_id: job for job in jobs}
        started: set[str] = set()
        try:
            for phase_index, (phase, stop_after, model_name) in enumerate(phases):
                if self._bulk_llm_snapshot() != llm_snapshot or self._native_cleanup_pending():
                    return
                async with contextlib.AsyncExitStack() as stack:
                    if model_name is not None and active:
                        await stack.enter_async_context(
                            self._pipeline._model_manager.residency_scope(
                                model_name,
                                reuse_key=hashlib.sha256(
                                    f"{cohort_id}:{phase}:{jobs[0].stt_model}:{llm_snapshot}".encode()
                                ).hexdigest(),
                            )
                        )
                    for job in jobs:
                        if job.meeting_id not in active:
                            continue
                        if (
                            self._bulk_llm_snapshot() != llm_snapshot
                            or self._native_cleanup_pending()
                        ):
                            return
                        claims = await asyncio.to_thread(
                            stage_queue.claim_ready,
                            cohort_id,
                            self._bulk_session_id,
                            phase,
                            limit=1,
                        )
                        if not claims:
                            raise RuntimeError("벌크 단계의 준비된 실행 기록을 찾을 수 없습니다")
                        claim = claims[0]
                        if claim.meeting_id != job.meeting_id:
                            raise RuntimeError("벌크 단계 실행 순서가 접수 순서와 다릅니다")
                        async with self._pipeline.meeting_mutation_coordinator.lease(
                            job.meeting_id
                        ):
                            if self._is_job_cancellation_requested(job.meeting_id, job.id):
                                await self._finalize_user_cancellation(job.id, job.meeting_id)
                                successful = False
                            elif self._bulk_input_fingerprint(job) != fingerprints[job.meeting_id]:
                                await self._update_job_status_safe(
                                    job.id,
                                    "failed",
                                    "원본이 변경되어 저장된 단계의 이어가기를 중단했습니다.",
                                )
                                if job.meeting_id in started:
                                    await self._thermal_manager.notify_job_completed()
                                await self._broadcast_event(
                                    "job_failed",
                                    {
                                        "job_id": job.id,
                                        "meeting_id": job.meeting_id,
                                        "error": "원본이 변경되어 저장된 단계의 이어가기를 중단했습니다.",
                                    },
                                )
                                successful = False
                            else:
                                started.add(job.meeting_id)
                                successful = await self._process_job(
                                    job,
                                    stop_after=stop_after,
                                    already_claimed=phase_index > 0,
                                )
                        if successful:
                            await asyncio.to_thread(
                                stage_queue.complete,
                                claim.id,
                                self._bulk_session_id,
                                claim.claim_token,
                            )
                        else:
                            current = await asyncio.to_thread(
                                self._job_queue.queue.get_job, job.id
                            )
                            if current.error_message.startswith("사용자가 취소함"):
                                await asyncio.to_thread(
                                    stage_queue.request_cancel, job.meeting_id, cohort_id
                                )
                                if not self._native_cleanup_pending():
                                    await asyncio.to_thread(
                                        stage_queue.acknowledge_cancel,
                                        claim.id,
                                        self._bulk_session_id,
                                        claim.claim_token,
                                    )
                            else:
                                await asyncio.to_thread(
                                    stage_queue.fail,
                                    claim.id,
                                    self._bulk_session_id,
                                    claim.claim_token,
                                    "PIPELINE_STOPPED",
                                )
                            active.pop(job.meeting_id, None)
                            started.discard(job.meeting_id)
                        if self._native_cleanup_pending():
                            return
            started.clear()
        finally:
            # stop/cancel 또는 감사 저장 실패로 빠져나오더라도 중간 단계 작업을
            # 진행 상태에 버려두지 않는다. native 소유권은 ModelLoadManager가 유지한다.
            for meeting_id in sorted(started):
                job = active[meeting_id]
                try:
                    await self._restore_interrupted_bulk_job(job)
                except JobNotFoundError:
                    # 다른 mutation이 회의를 제거했다면 다른 회의의 복구를 계속한다.
                    logger.info("벌크 중단 정리 대상 없음: job_id=%s", job.id)
                except Exception as exc:
                    # 한 회의의 저장 실패나 경쟁이 나머지 회의를 진행 상태에 가두지 않는다.
                    logger.error(
                        "벌크 중단 정리 실패: job_id=%s, error_type=%s",
                        job.id,
                        type(exc).__name__,
                    )

    async def _restore_interrupted_bulk_job(self, job: Any) -> None:
        """한 회의를 재대기하고 검사 직후 들어온 durable 취소 claim을 우선한다."""
        meeting_id = job.meeting_id
        if self._is_job_cancellation_requested(meeting_id, job.id):
            await self._finalize_user_cancellation(job.id, meeting_id)
            return
        current = await asyncio.to_thread(self._job_queue.queue.get_job, job.id)
        if (
            current.status == JobStatus.RECORDING.value
            and parse_cancellation_claim(str(current.requested_action or "")) is not None
        ):
            # 최초 취소 검사와 이 상태 조회 사이에 접수된 claim도 확정한다.
            await self._finalize_user_cancellation(job.id, meeting_id)
            return
        if current.status not in {
            JobStatus.TRANSCRIBING.value,
            JobStatus.DIARIZING.value,
            JobStatus.MERGING.value,
            JobStatus.EMBEDDING.value,
        }:
            return
        try:
            await asyncio.to_thread(
                self._job_queue.queue.force_set_status,
                job.id,
                JobStatus.QUEUED,
                "벌크 처리가 중단되어 저장된 단계부터 재시도 대기 중입니다.",
            )
        except Exception:
            # force_set_status의 CAS가 검사 직후 생성된 취소 claim을 보존한다.
            # 현재 DB를 다시 읽어 사용자 취소로 확정하고 원래 복구 오류는 숨기지 않는다.
            if self._is_job_cancellation_requested(meeting_id, job.id):
                await self._finalize_user_cancellation(job.id, meeting_id)
                return
            raise
        await self._thermal_manager.notify_job_completed()
        await self._broadcast_event(
            "job_interrupted",
            {"job_id": job.id, "meeting_id": meeting_id, "status": "queued"},
        )

    async def _update_job_status_safe(
        self,
        job_id: int,
        status: str,
        error_message: str = "",
    ) -> None:
        """작업 상태를 안전하게 업데이트한다.

        업데이트 실패 시 예외를 전파하지 않고 로그만 남긴다.

        Args:
            job_id: 작업 ID
            status: 새 상태 문자열
            error_message: 에러 메시지 (기본값: "")
        """
        try:
            job_status = JobStatus(status) if isinstance(status, str) else status
            await self._job_queue.update_status(
                job_id,
                job_status,
                error_message=error_message,
            )
        except InvalidTransitionError as e:
            # convert/transcribe와 correct/summarize는 같은 DB 상태를 공유한다.
            # 이미 목표 상태인 정상 콜백을 처리 실패로 기록하지 않는다.
            if e.current_status != e.target_status:
                logger.error(
                    f"작업 상태 업데이트 실패: job_id={job_id}, status={status}, error={e}"
                )
        except Exception as e:
            logger.error(f"작업 상태 업데이트 실패: job_id={job_id}, status={status}, error={e}")

    async def _mark_job_completed_after_pipeline(
        self,
        job_id: int,
        meeting_id: str,
    ) -> bool:
        """파이프라인 완료 후 작업 큐 상태를 completed 로 확정한다.

        일반 상태 전이(update_status)가 실패하면 pipeline_state 와 DB 상태가 갈라질 수
        있으므로, 완료 처리에서는 복구 전용 강제 업데이트를 한 번 더 시도한다.
        """
        try:
            await self._job_queue.update_status(job_id, JobStatus.COMPLETED)
            return True
        except Exception as exc:
            logger.error(
                "작업 완료 상태 업데이트 실패: job_id=%s, meeting_id=%s, error=%s",
                job_id,
                meeting_id,
                exc,
            )

        raw_queue = getattr(self._job_queue, "queue", None)
        force_set_status = getattr(raw_queue, "force_set_status", None)
        if raw_queue is None or not callable(force_set_status):
            logger.error(
                "작업 완료 상태 복구 불가: force_set_status 없음 job_id=%s, meeting_id=%s",
                job_id,
                meeting_id,
            )
            return False

        try:
            await asyncio.to_thread(
                force_set_status,
                job_id,
                JobStatus.COMPLETED,
                "",
            )
            logger.warning(
                "작업 완료 상태 강제 복구: job_id=%s, meeting_id=%s",
                job_id,
                meeting_id,
            )
            return True
        except Exception as exc:
            logger.error(
                "작업 완료 상태 강제 복구 실패: job_id=%s, meeting_id=%s, error=%s",
                job_id,
                meeting_id,
                exc,
            )
            return False

    async def _finalize_user_cancellation(
        self,
        job_id: int,
        meeting_id: str,
        *,
        notify_thermal: bool = True,
    ) -> None:
        """durable claim 또는 legacy flag를 recorded 취소 상태로 확정한다."""
        self._cancellation_requests.discard(meeting_id)
        try:
            await asyncio.to_thread(
                self._job_queue.queue.finalize_cancellation_claim,
                job_id,
            )
        except (InvalidTransitionError, JobNotFoundError):
            # 레거시/직접 테스트처럼 durable claim 없이 process-local
            # cancellation만 등록된 경로를 하위 호환한다.
            try:
                await asyncio.to_thread(
                    self._job_queue.queue.force_set_status,
                    job_id,
                    JobStatus.RECORDED,
                    "사용자가 취소함",
                )
            except Exception as exc:
                logger.error("취소 후 상태 복귀 실패: job_id=%s, error=%s", job_id, exc)
        except Exception as exc:
            logger.error("취소 claim 확정 실패: job_id=%s, error=%s", job_id, exc)
        if notify_thermal:
            await self._thermal_manager.notify_job_completed()
        await self._broadcast_event(
            "job_cancelled",
            {"job_id": job_id, "meeting_id": meeting_id, "status": "recorded"},
        )
        logger.info("작업 취소 완료: job_id=%s, meeting_id=%s", job_id, meeting_id)

    def _resolve_step_model_id(
        self,
        step: str,
        *,
        stt_provider: str = "",
        stt_model: str = "",
    ) -> str:
        """단계에 해당하는 활성 모델 ID를 반환한다.

        - transcribe: STT 모델명 (HF repo ID 의 마지막 segment 또는 원본)
        - correct / summarize: LLM 모델명
        - 나머지 단계: "default"

        perf_stats 의 by_model 기본값 키와 일치하도록 단순화한다.
        """
        try:
            config = getattr(self._pipeline, "_config", None)
            if config is None:
                return "default"

            if step == "diarize":
                return str(config.diarization.engine)
            if step == "transcribe":
                if stt_provider in {"local", "openai"} and stt_model:
                    return stt_model.split("/")[-1]
                stt_cfg = getattr(config, "stt", None)
                if getattr(stt_cfg, "provider", "local") == "openai":
                    return getattr(stt_cfg, "openai_model", "default") or "default"
                stt_name = getattr(stt_cfg, "model_name", "") or ""
                # HF repo ID 에서 슬러그 추출: "youngouk/seastar-medium-ko-4bit-mlx" → 마지막 segment
                # 단, perf_baseline.json 의 by_model 키와 매칭되도록 간단한 변환 사용
                if "seastar" in stt_name:
                    return "seastar-medium-4bit"
                if "ghost613" in stt_name:
                    return "ghost613-turbo-4bit"
                if "komixv2" in stt_name or "komix" in stt_name:
                    return "komixv2"
                return stt_name.split("/")[-1] if stt_name else "default"

            if step in ("correct", "summarize"):
                llm_cfg = getattr(config, "llm", None)
                if llm_cfg is None:
                    return "default"
                backend = getattr(llm_cfg, "backend", "mlx")
                if backend == "mlx":
                    return getattr(llm_cfg, "mlx_model_name", "default") or "default"
                return getattr(llm_cfg, "model_name", "default") or "default"
        except Exception:
            pass
        return "default"

    async def _broadcast_event(self, event_type: str, data: dict[str, Any]) -> None:
        """WebSocket으로 이벤트를 브로드캐스트한다.

        ws_manager가 없거나 전송 실패 시 예외를 전파하지 않는다.

        Args:
            event_type: 이벤트 타입 문자열
            data: 이벤트 데이터 딕셔너리
        """
        if event_type in {
            "pipeline_status",
            "job_completed",
            "job_failed",
            "job_cancelled",
            "job_interrupted",
            "job_blocked",
        }:
            from dataclasses import asdict

            from core.job_queue import JobQueue
            from core.meeting_progress import meeting_progress
            from core.pipeline import PipelineState

            raw_queue = getattr(self._job_queue, "queue", None)
            mid = data.get("meeting_id", "")
            if isinstance(raw_queue, JobQueue) and mid:
                try:
                    state = await asyncio.to_thread(self._pipeline.get_status, mid)
                    state_dict = asdict(state) if isinstance(state, PipelineState) else {}
                    if data.get("step"):
                        state_dict["current_step"] = data["step"]
                    status = {
                        "job_completed": "completed",
                        "job_failed": "failed",
                        "job_cancelled": "cancelled",
                        "job_interrupted": "queued",
                        "job_blocked": "blocked",
                    }.get(event_type, "running")
                    await asyncio.to_thread(
                        raw_queue.record_batch_event,
                        mid,
                        dict(
                            status=status,
                            step=data.get("step", ""),
                            error_message=data.get("error", ""),
                            **meeting_progress(status, state_dict),
                        ),
                    )
                except Exception:
                    logger.exception("일괄 실행 이벤트 기록 실패")
        if self._ws_manager is None:
            return

        try:
            from api.websocket import WebSocketEvent

            event = WebSocketEvent(event_type=event_type, data=data)
            await self._ws_manager.broadcast_event(event)
        except Exception as e:
            logger.warning(f"이벤트 브로드캐스트 실패: {event_type}, error={e}")

    async def _process_job(
        self,
        job: Any,
        *,
        stop_after: PipelineStep | None = None,
        already_claimed: bool = False,
    ) -> bool:
        """단일 작업을 처리한다.

        서멀 대기 → 상태 업데이트 → 파이프라인 실행 → 결과 처리 순서로 진행한다.
        파이프라인 실행 중 on_step_start 콜백으로 단계별 상태를 업데이트한다.

        Args:
            job: 처리할 Job 객체
        """
        from pathlib import Path

        job_id = job.id
        meeting_id = job.meeting_id
        audio_path = job.audio_path
        requested_action = str(getattr(job, "requested_action", "") or "")
        logger.info(f"작업 처리 시작: job_id={job_id}, meeting_id={meeting_id}")

        # 서멀 대기 뒤 queued 상태를 원자적으로 선점한다. 폴링 snapshot을 얻은
        # 동안 사용자가 취소해 recorded가 된 작업은 여기서 반드시 중단한다.
        await self._thermal_manager.wait_if_needed()
        if not self._job_ready_now(job):
            return False
        try:
            if already_claimed:
                claimed_job = await asyncio.to_thread(self._job_queue.queue.get_job, job_id)
                if self._is_job_cancellation_requested(meeting_id, job_id):
                    await self._finalize_user_cancellation(job_id, meeting_id)
                    return False
                if claimed_job.status not in {
                    JobStatus.TRANSCRIBING.value,
                    JobStatus.DIARIZING.value,
                    JobStatus.MERGING.value,
                    JobStatus.EMBEDDING.value,
                }:
                    return False
            else:
                claimed_job = await self._job_queue.claim_queued_job_for_processing(job_id)
        except (InvalidTransitionError, JobNotFoundError) as exc:
            logger.info(
                "작업 처리 선점 실패로 파이프라인 생략: job_id=%s, meeting_id=%s, error=%s",
                job_id,
                meeting_id,
                exc,
            )
            return False

        queued_stt_provider = str(getattr(claimed_job, "stt_provider", "") or "")
        queued_stt_model = str(getattr(claimed_job, "stt_model", "") or "")
        if (stop_after is not None or already_claimed) and (
            requested_action != str(claimed_job.requested_action or "")
            or queued_stt_provider != job.stt_provider
            or queued_stt_model != job.stt_model
        ):
            await asyncio.to_thread(
                self._job_queue.queue.force_set_status,
                job_id,
                JobStatus.QUEUED,
                "접수한 처리 설정이 변경되어 새 설정으로 재시도 대기 중입니다.",
            )
            if already_claimed:
                await self._thermal_manager.notify_job_completed()
            return False
        claimed_action = str(claimed_job.requested_action or "")
        nightly = claimed_action in NIGHTLY_ACTIONS
        skip_llm_steps_override: bool | None = None
        if claimed_action in {"transcribe", "nightly_transcribe"}:
            skip_llm_steps_override = True
        elif claimed_action in {"full", "nightly_full"}:
            skip_llm_steps_override = False
        if nightly and queued_stt_provider != "local":
            await self._update_job_status_safe(
                job_id, "failed", error_message="야간 예약의 로컬 전사 선택을 확인할 수 없습니다."
            )
            return False
        if not queued_stt_provider and not queued_stt_model:
            # v3 마이그레이션 전 legacy queued job만 실행 직전 설정을
            # 1회 snapshot한다. 신규 큐는 모두 등록 시점에 저장된다.
            from core.transcription_models import selection_from_config

            legacy_selection = selection_from_config(getattr(self._pipeline, "_config", None))
            queued_stt_provider = legacy_selection.provider
            queued_stt_model = legacy_selection.model
        elif not queued_stt_provider or not queued_stt_model:
            logger.error(
                "불완전한 STT queue snapshot으로 파이프라인 중단: job_id=%s",
                job_id,
            )
            await self._update_job_status_safe(
                job_id,
                "failed",
                error_message="전사 모델 선택 snapshot이 손상되었습니다.",
            )
            return False
        if not already_claimed:
            await self._thermal_manager.notify_job_started()

        # 파이프라인 단계별 상태 업데이트 콜백
        async def on_step_start(step_name: str) -> None:
            """파이프라인 단계 시작 시 호출되는 콜백.

            사용자 취소 요청이 있으면 단계 경계에서 CancelledError 를 발생시켜
            파이프라인을 중단시킨다.

            Args:
                step_name: 단계 이름

            Raises:
                asyncio.CancelledError: 사용자가 이 회의에 대해 취소를 요청한 경우
            """
            if nightly and self._night_seconds_left() <= 0:
                raise NightlyWindowClosed
            if self._is_job_cancellation_requested(meeting_id, job_id):
                logger.info(
                    f"취소 감지: meeting_id={meeting_id}, step={step_name} → CancelledError 발생"
                )
                raise asyncio.CancelledError(f"사용자 취소: {meeting_id}")

            mapped_status = STEP_TO_STATUS.get(step_name)
            if mapped_status:
                await self._update_job_status_safe(job_id, mapped_status)
                # 첫 검사와 상태 CAS 사이에 등록된 durable claim도 실제 단계가
                # 시작되기 전에 다시 확인한다.
                if self._is_job_cancellation_requested(meeting_id, job_id):
                    raise asyncio.CancelledError(f"사용자 취소: {meeting_id}")
                await self._broadcast_event(
                    "pipeline_status",
                    {
                        "job_id": job_id,
                        "meeting_id": meeting_id,
                        "step": step_name,
                        "status": mapped_status,
                    },
                )

        async def on_step_progress(evt: dict[str, Any]) -> None:
            """단계 시작/완료 시 ETA 예측과 EMA 업데이트를 수행하고 브로드캐스트한다.

            `evt` 는 pipeline.run() 이 전달하는 dict:
              - phase: "start" | "complete"
              - step: 단계명
              - input_size: 입력 크기 (단계별 단위)
              - elapsed: (complete 시) 실제 소요 시간
            """
            if evt.get("event") == "mic_transcription_warning":
                await self._broadcast_event(
                    "mic_transcription_warning",
                    {**evt, "job_id": job_id, "meeting_id": meeting_id},
                )
                return
            phase = evt.get("phase", "")
            step = evt.get("step", "")
            model_id = self._resolve_step_model_id(
                step,
                stt_provider=queued_stt_provider,
                stt_model=queued_stt_model,
            )
            payload: dict[str, Any] = {
                "job_id": job_id,
                "meeting_id": meeting_id,
                "step": step,
                "phase": phase,
                "model_id": model_id,
            }
            if "input_size" in evt:
                payload["input_size"] = float(evt.get("input_size") or 0.0)
            if phase == "complete":
                payload["elapsed_seconds"] = float(evt.get("elapsed") or 0.0)
            if isinstance(evt.get("success"), bool):
                payload["success"] = evt["success"]

            # 단계 이벤트는 예측 통계의 유무·오류와 관계없이 전달한다.
            # Wiki는 근거 검수 호출 수가 달라 기존 단계 EMA로 ETA를 만들지 않는다.
            try:
                input_size = float(evt.get("input_size") or 0.0)
                if self._perf_stats is None or step == PipelineStep.WIKI_COMPILE.value:
                    pass
                elif phase == "start":
                    eta = self._perf_stats.predict(step, model_id=model_id, input_size=input_size)
                    payload["eta_seconds"] = eta
                    payload["anomaly"] = "normal"
                elif phase == "complete":
                    elapsed = float(evt.get("elapsed") or 0.0)
                    # EMA 업데이트
                    self._perf_stats.update(
                        step,
                        model_id=model_id,
                        input_size=input_size,
                        elapsed=elapsed,
                    )
                    self._perf_stats.save()
                    # 완료 시점의 이상 탐지 (사후 기록용)
                    eta = self._perf_stats.predict(step, model_id=model_id, input_size=input_size)
                    payload["eta_seconds"] = eta
                    payload["elapsed_seconds"] = elapsed
                    payload["anomaly"] = self._perf_stats.classify_anomaly(
                        elapsed=elapsed, eta=eta
                    )

            except Exception as e:
                logger.debug(f"단계 예측 통계 처리 실패 (진행 이벤트 유지): {e}")
            await self._broadcast_event("step_progress", payload)

        pipeline_completed = False
        completion_confirmed = False
        thermal_completion_started = False
        try:
            # 파이프라인 실행: batch 가 명시한 실행 의도는 우선하고,
            # 빈 값이면 pipeline.run 내부에서 config.pipeline.skip_llm_steps 를 사용한다.
            extra_options: dict[str, Any] = (
                {} if stop_after is None else {"stop_after": stop_after}
            )
            if claimed_action == "nightly_full":
                extra_options["require_full_processing"] = True
            if claimed_job.requested_action == "retry_mic":
                result = await self._pipeline.retry_mic(
                    Path(audio_path),
                    meeting_id=meeting_id,
                    stt_model=queued_stt_model,
                    on_step_start=on_step_start,
                    should_cancel=lambda: self._is_job_cancellation_requested(meeting_id, job_id),
                )
            else:

                async def run_pipeline() -> Any:
                    """선점한 작업의 모델과 실행 의도로 체크포인트에서 시작한다."""
                    return await self._pipeline.run(
                        Path(audio_path),
                        meeting_id=meeting_id,
                        on_step_start=on_step_start,
                        on_step_progress=on_step_progress,
                        skip_llm_steps=skip_llm_steps_override,
                        should_cancel=lambda: self._is_job_cancellation_requested(
                            meeting_id, job_id
                        ),
                        stt_provider=queued_stt_provider,
                        stt_model=queued_stt_model,
                        **extra_options,
                    )

                result = (
                    await run_during_window(run_pipeline, self._night_seconds_left)
                    if nightly
                    else await run_pipeline()
                )
            pipeline_completed = result.status == "completed"

            if self._is_job_cancellation_requested(meeting_id, job_id):
                raise asyncio.CancelledError(f"사용자 취소: {meeting_id}")

            if nightly and result.status == "paused":
                await self._defer_nightly_job(
                    job_id, meeting_id, "memory", _NIGHTLY_MEMORY_DEFERRED
                )
                return False
            if stop_after is not None:
                if result.status not in {"paused", "completed"}:
                    raise RuntimeError("벌크 중간 단계가 paused 상태를 반환하지 않았습니다")
                return True

            # 완료 상태 업데이트. 실패 시 복구 경로를 통해 pipeline_state 와 DB 상태를 맞춘다.
            status_recovered = await self._mark_job_completed_after_pipeline(job_id, meeting_id)
            completion_confirmed = status_recovered
            if not status_recovered and self._is_job_cancellation_requested(
                meeting_id,
                job_id,
            ):
                raise asyncio.CancelledError(f"사용자 취소: {meeting_id}")
            # 완료 카운터는 이 호출의 첫 await 전에 증가한다. 쿨다운 취소 시 재통지하지 않는다.
            thermal_completion_started = True
            await self._thermal_manager.notify_job_completed()
            if not status_recovered:
                await self._broadcast_event(
                    "job_state_inconsistent",
                    {
                        "job_id": job_id,
                        "meeting_id": meeting_id,
                        "pipeline_status": "completed",
                        "job_status": "unknown",
                    },
                )
            await self._broadcast_event(
                "job_completed",
                {"job_id": job_id, "meeting_id": meeting_id, "status": "completed"},
            )

            logger.info(f"작업 처리 완료: job_id={job_id}")
            return status_recovered

        except asyncio.CancelledError as exc:
            is_user_cancel = self._is_job_cancellation_requested(meeting_id, job_id)

            if is_user_cancel:
                await self._finalize_user_cancellation(
                    job_id,
                    meeting_id,
                    notify_thermal=not thermal_completion_started,
                )
                # 사용자 취소는 작업 루프를 계속 동작시켜야 하므로 재전파하지 않는다.
                return False

            if isinstance(exc, NightlyWindowClosed):
                await self._defer_nightly_job(
                    job_id,
                    meeting_id,
                    "nightly_window_closed",
                    "야간 처리 시간이 끝났습니다. 다음 예약 시간에 이어서 처리합니다.",
                )
                return False
            self._cancellation_requests.discard(meeting_id)
            if pipeline_completed and completion_confirmed:
                # 본체와 DB의 완료는 확정됐다. 종료 중 쿨다운/이벤트 대기 취소로 되돌리지 않는다.
                await self._broadcast_event(
                    "job_completed",
                    {"job_id": job_id, "meeting_id": meeting_id, "status": "completed"},
                )
                logger.info(
                    "앱 종료 중 완료 작업 보존: job_id=%s, meeting_id=%s",
                    job_id,
                    meeting_id,
                )
                raise
            try:
                await asyncio.to_thread(
                    self._job_queue.queue.force_set_status,
                    job_id,
                    JobStatus.QUEUED,
                    "앱 종료로 작업이 중단되어 재시도 대기 중입니다.",
                )
            except Exception as exc:
                logger.error(f"종료 중 작업 재대기 실패: job_id={job_id}, error={exc}")
            if not thermal_completion_started:
                thermal_completion_started = True
                await self._thermal_manager.notify_job_completed()
            await self._broadcast_event(
                "job_interrupted",
                {"job_id": job_id, "meeting_id": meeting_id, "status": "queued"},
            )
            logger.info(f"작업 종료 중단 처리: job_id={job_id}, meeting_id={meeting_id}")
            raise

        except InvalidInputError as e:
            if self._is_job_cancellation_requested(meeting_id, job_id):
                await self._finalize_user_cancellation(job_id, meeting_id)
                return False
            try:
                await asyncio.to_thread(
                    self._job_queue.queue.force_set_status,
                    job_id,
                    JobStatus.RECORDED,
                    "",
                )
            except Exception as status_exc:
                logger.error(
                    f"입력 품질 보류 후 상태 복귀 실패: job_id={job_id}, error={status_exc}"
                )
            if self._is_job_cancellation_requested(meeting_id, job_id):
                await self._finalize_user_cancellation(job_id, meeting_id)
                return False
            await self._thermal_manager.notify_job_completed()
            logger.info(
                f"입력 품질 검증 비수락으로 작업 보류: "
                f"job_id={job_id}, meeting_id={meeting_id}, reason={e}"
            )
            await self._broadcast_event(
                "job_blocked",
                {"job_id": job_id, "meeting_id": meeting_id, "error": str(e)},
            )

        except Exception as e:
            if self._is_job_cancellation_requested(meeting_id, job_id):
                await self._finalize_user_cancellation(job_id, meeting_id)
                return False
            # 실패 상태 업데이트
            error_msg = str(e)
            await self._update_job_status_safe(
                job_id,
                "failed",
                error_message=error_msg,
            )
            if self._is_job_cancellation_requested(meeting_id, job_id):
                await self._finalize_user_cancellation(job_id, meeting_id)
                return False
            await self._thermal_manager.notify_job_completed()
            await self._broadcast_event(
                "job_failed",
                {"job_id": job_id, "meeting_id": meeting_id, "error": error_msg},
            )

            logger.error(f"작업 처리 실패: job_id={job_id}, error={e}")
        return False

    async def _defer_nightly_job(
        self, job_id: int, meeting_id: str, reason: str, message: str
    ) -> None:
        """체크포인트와 재시도 횟수를 보존하며, 동시 수동 취소가 선점했으면 확정한다."""
        try:
            await asyncio.to_thread(
                self._job_queue.queue.force_set_status, job_id, JobStatus.QUEUED, message
            )
        except InvalidTransitionError:
            if self._is_job_cancellation_requested(meeting_id, job_id):
                await self._finalize_user_cancellation(job_id, meeting_id)
                return
            raise
        await self._broadcast_event(
            "job_interrupted",
            {"job_id": job_id, "meeting_id": meeting_id, "status": "queued", "reason": reason},
        )


# === 파이프라인 단계 → 작업 상태 매핑 ===


STEP_TO_STATUS: dict[str, str] = {
    "convert": "transcribing",
    "transcribe": "transcribing",
    "diarize": "diarizing",
    "merge": "merging",
    "correct": "embedding",
    "summarize": "embedding",
    "wiki_compile": "embedding",
}
