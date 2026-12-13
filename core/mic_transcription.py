"""분리 녹음의 마이크 전사 상태와 기존 발화를 보존하는 재시도 계약."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sys
import unicodedata
import uuid
from bisect import bisect_left, bisect_right
from dataclasses import replace
from difflib import SequenceMatcher
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from core.io_utils import atomic_write_json_pinned, ensure_directory_no_follow, read_text_no_follow
from core.recording_channels import (
    MIC_CHANNEL,
    SELF_SPEAKER,
    extract_recording_tracks,
    has_separate_mic_track,
    prepare_recording_track,
)
from core.search_revision import checkpoint_dir, meeting_date, read_source

logger = logging.getLogger(__name__)
MIC_RETRY_ACTION = "retry_mic"
_GAP_EVIDENCE_VERSION = 4
_MAX_EDGE_SECONDS = 4.0
_SETTLED_GAP_STATUSES = {"complete", "partial", "no_speech", "empty"}
_DECODE_PADDING_SECONDS = 0.45
_ISSUES = {"empty", "low_volume", "partial", "retry_failed"}
PARTIAL_MESSAGE = "마이크 음성 구간 중 전사문이 없는 부분이 있습니다. 음성을 확인하거나 마이크만 다시 시도해 주세요."


def write_mic_status(
    path: Path,
    status: str,
    speech_detected: bool,
    *,
    model: str = "",
    message: str = "",
    version: int = _GAP_EVIDENCE_VERSION,
    **details: Any,
) -> None:
    """관측된 마이크 처리 결과를 원자적으로 저장한다."""
    try:
        previous = _read_json(path)
    except FileNotFoundError:
        previous = {}
    atomic_write_json_pinned(
        path,
        {
            "version": version,
            "status": status,
            "speech_detected": speech_detected,
            "model": model,
            "message": message,
            "request_id": previous.get("request_id", ""),
            "separate_mic_transcribed": previous.get("separate_mic_transcribed"),
            **details,
        },
        backup=False,
    )


def _read_json(path: Path) -> dict[str, Any]:
    """심볼릭 링크를 따르지 않고 저장된 객체만 읽는다."""
    value = json.loads(read_text_no_follow(path))
    if not isinstance(value, dict):
        raise ValueError("마이크 전사 상태가 올바르지 않습니다.")
    return value


def _interval_union(intervals: Any, max_gap: float = 0.0) -> list[tuple[float, float]]:
    """같은 증거를 겹쳐 더하지 않도록 정렬하고 합친다."""
    merged: list[tuple[float, float]] = []
    for start, end in sorted((float(left), float(right)) for left, right in intervals):
        if end <= start:
            continue
        if merged and start <= merged[-1][1] + max_gap:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _has_speech(
    spans: list[tuple[float, float]], ends: list[float], left: float, right: float
) -> bool:
    """시간순으로 합친 음성 중 구간 안에 실제로 들어오는 조각이 있는지 확인한다."""
    index = bisect_right(ends, left)
    return index < len(spans) and spans[index][0] < right


def uncovered_mic_speech(
    speech: Any,
    rows: Any,
    settings: Any,
    *,
    include_boundary_audio: bool = False,
    decode_intervals: Any = None,
) -> list[list[float]]:
    """기록된 발화 사이에서 확인된 음성의 길이만 더해 누락 후보를 만든다."""
    evidence = _interval_union(speech)
    if not evidence:
        return []
    tolerance = settings.transcript_time_tolerance_seconds
    rows = list(rows)
    # 원음 재인식과 양옆 본문 대조가 가능한 공백만 별도 검토할 수 있다.
    can_compare = settings.speech_verification and tolerance > 0 and decode_intervals is not None
    named = [row for row in rows if can_compare and str(row.get("text") or "").strip()]
    named_ends = {float(row["end"]) + tolerance: float(row["end"]) for row in named}
    named_starts = {float(row["start"]) - tolerance: float(row["start"]) for row in named}
    covered = _interval_union(
        (float(row["start"]) - tolerance, float(row["end"]) + tolerance) for row in rows
    )
    # 기존 발화 사이의 공백별로 처리해, 서로 다른 쪽의 근거를 합해 누락으로 세지 않는다.
    holes = zip(
        [float("-inf"), *(right for _, right in covered)],
        [*(left for left, _ in covered), float("inf")],
        strict=True,
    )
    evidence_ends = [end for _, end in evidence]
    # 원음 전처리와 같은 140ms 음절 연결은 자막과 실제 발화의 연속성 확인에만 쓴다.
    # 아래의 음성 길이는 여전히 연결 전 원래 근거에서 계산한다.
    turns = _interval_union(evidence, max_gap=0.14)
    turn_ends = [end for _, end in turns]
    decode = _interval_union(decode_intervals) if decode_intervals is not None else evidence
    decode_starts = [start for start, _ in decode]
    decode_ends = [end for _, end in decode]
    missing: list[list[float]] = []
    for lower, upper in holes:
        # 양쪽 자막의 실제 경계에 별개의 음성 덩어리가 있으면 그 사이에 홀로
        # 놓인 덩어리는 자막의 시각 오차에 포함시키지 않는다.
        raw_lower = named_ends.get(lower, lower - tolerance)
        raw_upper = named_starts.get(upper, upper + tolerance)
        left_anchor = bisect_left(turn_ends, raw_lower)
        right_anchor = bisect_left(turn_ends, raw_upper)
        separate_captions = (
            left_anchor < right_anchor < len(turns)
            and turns[left_anchor][0] <= raw_lower
            and turns[right_anchor][0] <= raw_upper
        )
        # 짧은 어절 간격은 같은 후보로 듣되 무음은 최소 길이에 포함하지 않는다.
        groups: list[list[float]] = []
        left_caption_turn = None
        interior_voiced = 0.0
        touches_caption = False
        index = bisect_right(evidence_ends, raw_lower if separate_captions else lower)
        stop = raw_upper if separate_captions else upper
        while index < len(evidence) and evidence[index][0] < stop:
            start, end = evidence[index]
            turn = bisect_right(turn_ends, start)
            independent = separate_captions and left_anchor < turn < right_anchor
            left = max(start, raw_lower if independent else lower)
            right = min(end, raw_upper if independent else upper)
            index += 1
            if right <= left:
                continue
            if turns[turn][0] < raw_lower or turns[turn][1] > raw_upper:
                touches_caption = True
            else:
                interior_voiced += right - left
            gap_limit = 0.30
            if groups and decode_intervals is not None:
                # 전사 VAD 하나가 모든 근거를 연결하고 그 전체에 내 자막이 없을 때만
                # 조용한 어절 사이의 휴지를 허용한다. 인접한 두 자막의 여백은 제외한다.
                clip = bisect_right(decode_starts, left) - 1
                if (
                    clip >= 0
                    and lower <= decode_starts[clip] <= groups[-1][0]
                    and right <= decode_ends[clip] <= upper
                ):
                    gap_limit = 2 * _DECODE_PADDING_SECONDS
            # 서로 다른 두 음성 조각이 앞/뒤 자막의 허용 범위에서 잘린 경우,
            # 두 자막의 짧은 가장자리를 합해 별도의 누락 발화로 만들지 않는다.
            opposite_caption_edges = (
                left_caption_turn is not None
                and left_caption_turn != turn
                and turn_ends[turn] > upper + tolerance
            )
            if groups and left - groups[-1][1] <= gap_limit and not opposite_caption_edges:
                groups[-1][1] = right
                groups[-1][2] += right - left
                if left_caption_turn != turn:
                    left_caption_turn = None
            else:
                groups.append([left, right, right - left])
                left_caption_turn = turn if turns[turn][0] < raw_lower else None
        # 자막과 이어진 꼬리·첫음절을 합쳐서만 기준을 채우면, 양옆 본문에 이미
        # 포함됐을 수 있다. 같은 공백을 재인식한 뒤 새 문구가 확인될 때만 표시한다.
        if (
            touches_caption
            and interior_voiced + 1e-9 < settings.missing_speech_min_seconds
            and raw_upper - raw_lower <= _MAX_EDGE_SECONDS
            and lower in named_ends
            and upper in named_starts
            and _has_speech(decode, decode_ends, raw_lower, raw_upper)
            # 시각 허용치가 140ms보다 짧으면 같은 음절 묶음도 자막 여백에서
            # 끊길 수 있다. 재인식 대상에 들지 않는 독립 음성은 그대로 남긴다.
            and (
                _has_speech(evidence, evidence_ends, raw_lower, lower)
                or _has_speech(evidence, evidence_ends, upper, raw_upper)
            )
        ):
            continue
        for left, right, voiced in groups:
            if voiced + 1e-9 < settings.missing_speech_min_seconds:
                continue
            if include_boundary_audio:
                # 전사용 VAD 문맥은 누락의 근거가 확정된 뒤에만 사용한다.
                first = bisect_right(decode_ends, left)
                last = bisect_left(decode_starts, right) - 1
                if first <= last:
                    padding = (
                        max(_DECODE_PADDING_SECONDS, tolerance)
                        if decode_intervals is not None
                        else tolerance
                    )
                    left = max(left - padding, lower - tolerance, decode[first][0])
                    right = min(right + padding, upper + tolerance, decode[last][1])
            if include_boundary_audio and missing and left < missing[-1][1]:
                missing[-1][1] = max(missing[-1][1], right)
            else:
                missing.append([left, right])
    return missing


def _mic_caption_edge_spans(
    review_speech_intervals: Any, rows: Any, settings: Any, decode_intervals: Any
) -> list[list[float]]:
    """두 자막 사이의 실제 유성 근거로 짧은 재인식 대상을 고른다."""
    rows = list(rows)
    captions = _interval_union((row["start"], row["end"]) for row in rows)
    strong = _interval_union(review_speech_intervals)
    decoded = _interval_union(decode_intervals)
    if len(captions) < 2 or not strong or not decoded:
        return []
    ordinary = uncovered_mic_speech(strong, rows, settings, decode_intervals=decoded)
    ordinary_ends = [end for _, end in ordinary]
    ends = [end for _, end in strong]
    decode_ends = [end for _, end in decoded]
    candidates: list[list[float]] = []
    for (_, left), (right, _) in zip(captions, captions[1:], strict=False):
        # 자막 내부는 다시 읽지 않는다. 길이는 실제 반복 청취할 짧은 구간으로 제한한다.
        if not settings.missing_speech_min_seconds <= right - left <= _MAX_EDGE_SECONDS:
            continue
        ordinary_index = bisect_right(ordinary_ends, left)
        if ordinary_index < len(ordinary) and ordinary[ordinary_index][0] < right:
            continue
        # 원음으로 확인된 부분만 센다. 자막 허용치와 겹치는 소리가 없으면
        # 기존 누락 판정이 이미 분석한 별개 발화이므로 재인식하지 않는다.
        pieces = []
        first_piece = bisect_right(ends, left)
        index = first_piece
        while index < len(strong) and strong[index][0] < right:
            start, end = strong[index]
            pieces.append((max(start, left), min(end, right)))
            index += 1
        if not pieces or (
            pieces[0][0] >= left + settings.transcript_time_tolerance_seconds
            and pieces[-1][1] <= right - settings.transcript_time_tolerance_seconds
        ):
            continue
        first = bisect_right(decode_ends, left)
        contexts = []
        while first < len(decoded) and decoded[first][0] < right:
            contexts.append(decoded[first])
            first += 1
        if contexts:
            # 경계에 잘린 음절은 한쪽에서만 시각 허용치까지 센다. 필요한 음성의
            # 2/3 이상은 자막 사이에 있어야 하며, 인식과 발행은 공백 안으로 제한한다.
            edge = min(
                settings.transcript_time_tolerance_seconds, settings.missing_speech_min_seconds / 3
            )
            first_start = strong[first_piece][0]
            last_end = strong[index - 1][1]
            if left - first_start >= last_end - right:
                pieces[0] = (max(first_start, left - edge), pieces[0][1])
            else:
                pieces[-1] = (pieces[-1][0], min(last_end, right + edge))
            for start, end in uncovered_mic_speech(
                pieces, [], settings, decode_intervals=contexts
            ):
                candidates.append([max(left, start), min(right, end)])
    return candidates


def mic_caption_edge_candidates(track: Any, rows: Any, settings: Any) -> list[list[float]]:
    """두 자막 경계에 걸려 빠졌을 수 있는 음성을 로컬 재인식용으로만 반환한다."""
    return _mic_caption_edge_spans(
        track.review_speech_intervals, rows, settings, track.speech_intervals
    )


def _new_caption_words(text: str, captions: list[str]) -> bool:
    """옆 자막에 이미 있는 표현, 일부만 다른 표현, 한 단어 응답은 보류한다."""
    words = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold())
    phrase = "".join(words)
    if not 6 <= len(phrase) <= 128:
        return False
    nearby = [
        "".join(ch for ch in unicodedata.normalize("NFKC", value).casefold() if ch.isalnum())
        for value in captions
    ]
    if len({word for word in words if len(word) >= 2 and not any(word in s for s in nearby)}) < 2:
        return False
    for value in nearby:
        # 한국어 조사, 숫자·이름 한 글자, 띄어쓰기 등 작은 차이를 신규 발화로 세지 않는다.
        if not value or len(value) > 1024 or phrase in value:
            return False
        blocks = SequenceMatcher(None, phrase, value, autojunk=False).get_matching_blocks()
        if sum(block.size for block in blocks) >= 0.65 * len(phrase):
            return False
    return True


def verified_mic_caption_edges(candidates: Any, rows: Any, segments: Any) -> list[list[float]]:
    """지정한 구간 안에서 신뢰도 있는 별개 문구를 인식한 경우만 확정한다."""
    rows = list(rows)
    before = sorted(rows, key=lambda row: row["end"])
    after = sorted(rows, key=lambda row: row["start"])
    ends = [row["end"] for row in before]
    starts = [row["start"] for row in after]
    segments = sorted(segments, key=lambda seg: seg.start)
    confirmed: list[list[float]] = []
    for left, right in candidates:
        a = bisect_right(ends, left) - 1
        b = bisect_left(starts, right)
        if a < 0 or b >= len(after):
            continue
        cues = (before[a], after[b])
        if not all(str(row.get("text") or "").strip() for row in cues):
            continue
        nearby = [str(row[k]) for row in cues for k in ("text", "original_text") if row.get(k)]
        matches = [seg for seg in segments if seg.start < right and seg.end > left]
        if not matches or any(
            round(seg.start, 4) < round(left, 4)
            or round(seg.end, 4) > round(right, 4)
            or seg.end <= seg.start
            or not isfinite(seg.avg_logprob)
            or not (seg.avg_logprob >= -0.7 and 0 <= seg.no_speech_prob <= 0.35)
            for seg in matches
        ):
            continue
        if _new_caption_words(" ".join(seg.text for seg in matches), nearby):
            confirmed.append([left, right])
    return confirmed


def _mic_rows(source: dict[str, Any]) -> list[dict[str, Any]]:
    """마이크로 인식된 기존 발화만 골라낸다."""
    rows = [
        row
        for row in source.get("utterances", [])
        if row.get("speaker") in {SELF_SPEAKER, "화자 확인 필요"}
    ]
    # 중복으로 접은 시간도 처리된 마이크 구간에 속한다. 재시도 시 다시 넣지 않는다.
    return sorted(rows + source.get("echo_folds", []), key=lambda row: row["start"])


def _review_full_retry_segments(
    candidates: list[list[float]], own: list[dict[str, Any]], segments: list[Any]
) -> list[Any]:
    """전체 재시도가 짧은 후보에 배치한 결과만 양쪽 원문·편집 자막과 다시 대조한다."""
    confirmed = {tuple(span) for span in verified_mic_caption_edges(candidates, own, segments)}
    ends = [right for _, right in candidates]
    accepted = []
    for segment in segments:
        i = bisect_right(ends, segment.start)
        if (
            i == len(candidates)
            or candidates[i][0] >= segment.end
            or tuple(candidates[i]) in confirmed
        ):
            accepted.append(segment)
    return accepted


def _clip_mic_gap_segments(
    segments: list[Any], clips: list[list[float]], review_gaps: list[list[float]]
) -> list[Any]:
    """지정한 공백 안의 인식만 채택하고 Whisper의 4자리 반올림을 실제 경계에 맞춘다."""
    ends = [round(right, 4) for _, right in clips]
    accepted = []
    for segment in segments:
        index = bisect_left(ends, segment.end)
        if index == len(clips):
            continue
        left, right = clips[index]
        if not round(left, 4) <= segment.start < segment.end <= round(right, 4):
            continue
        start, end = max(segment.start, left), min(segment.end, right)
        if start < end and any(start < stop and end > begin for begin, stop in review_gaps):
            accepted.append(replace(segment, start=start, end=end))
    return accepted


def _new_mic_rows(
    source: dict[str, Any], candidates: list[dict[str, Any]], tolerance: float
) -> list[dict[str, Any]]:
    """기존 내 발화와 시간이 겹치는 결과는 바꾸지 않고 새 시간대만 더한다."""
    own = _mic_rows(source)
    added: list[dict[str, Any]] = []
    for row in sorted(candidates, key=lambda item: (item["start"], item["end"])):
        if not str(row.get("text", "")).strip() or row["end"] <= row["start"]:
            continue
        if any(
            row["start"] < old["end"] + tolerance and row["end"] > old["start"] - tolerance
            for old in own
        ) or any(row["start"] < old["end"] and row["end"] > old["start"] for old in added):
            continue
        added.append(row)
    return added


def _source_or_empty(
    config: Any, meeting_id: str, audio_path: Path
) -> tuple[Path, dict[str, Any]]:
    """두 트랙 모두 전사에 실패한 경우만 비어 있는 복구 원문을 만든다."""
    try:
        return read_source(config, meeting_id)
    except FileNotFoundError:
        cp = checkpoint_dir(config, meeting_id)
        try:
            read_text_no_follow(cp / "transcribe.json")
        except FileNotFoundError:
            return cp / "correct.json", {
                "utterances": [],
                "audio_path": str(audio_path),
                "mic_retry_bootstrap": True,
            }
        raise ValueError("기존 전사 초안의 병합을 먼저 완료해 주세요.") from None


def _with_mic_rows(
    config: Any,
    meeting_id: str,
    source: dict[str, Any],
    mic_rows: list[dict[str, Any]],
    attempt: str,
) -> dict[str, Any]:
    """원래 발화·편집·실패 추적을 보존하며 마이크 발화를 시간순으로 삽입한다."""
    if not mic_rows:
        return dict(source)
    original = list(source["utterances"])
    tagged = [(row, index) for index, row in enumerate(original)] + [
        (row, None) for row in mic_rows
    ]
    tagged.sort(key=lambda pair: (pair[0]["start"], pair[0]["end"]))
    rows = [row for row, _ in tagged]
    remap = {old: new for new, (_, old) in enumerate(tagged) if old is not None}
    replacement = dict(source)
    if "correction_failures" in replacement:
        replacement["correction_failures"] = [
            dict(item, index=remap[item["index"]]) for item in source["correction_failures"]
        ]
    if "failed_indices" in replacement:
        replacement["failed_indices"] = [remap[index] for index in source["failed_indices"]]
    replacement.update(
        utterances=rows,
        num_speakers=len(
            {u["speaker"] for u in rows if u["speaker"] not in {"UNKNOWN", "화자 확인 필요"}}
        ),
        meeting_date=meeting_date(config, meeting_id, source),
        search_revision=attempt,
        mic_retry_id=attempt,
    )
    return replacement


def _valid_review_span(value: Any) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and all(type(t) in (float, int) and 0 <= t <= sys.float_info.max for t in value)
        and value[0] < value[1]
    )


def _legacy_gap_candidates(intervals: Any, source: dict[str, Any]) -> list[list[float]]:
    """구판에서 기록한 후보 중 현재 마이크 전사가 전체를 덮는 구간만 제외한다."""

    candidates = (
        [span for span in intervals if _valid_review_span(span)]
        if isinstance(intervals, list)
        else []
    )
    if not candidates:
        return []
    rows = source.get("utterances")
    if not isinstance(rows, list):
        return candidates
    coverage = _interval_union(
        (row["start"], row["end"])
        for row in rows
        if isinstance(row, dict)
        and row.get("speaker") == SELF_SPEAKER
        and isinstance(row.get("text"), str)
        and row["text"].strip()
        and _valid_review_span((row.get("start"), row.get("end")))
    )
    ends = [end for _, end in coverage]
    remaining = []
    for left, right in candidates:
        pos = bisect_left(ends, right)
        if pos == len(coverage) or coverage[pos][0] > left:
            remaining.append([left, right])
    return remaining


def _can_upgrade_gap_report(version: Any, status: str) -> bool:
    """구형 누락 후보와 v2에서 누락을 놓쳤을 수 있는 완료 기록을 식별한다."""
    return type(version) is int and (
        (version == 1 and status == "partial")
        or (version == 2 and status in {"partial", "complete"})
    )


def _needs_short_gap_check(saved: dict[str, Any], status: str) -> bool:
    version = saved.get("version", 1)
    if type(version) is not int or status not in {"partial", "complete"}:
        return False
    if version == _GAP_EVIDENCE_VERSION:
        return saved.get("short_speech_checked") is not True
    # v3에서 이미 대조한 회의에도 자막 경계에 걸친 음성을 다시 검사할 수 있다.
    return version == 3 or _can_upgrade_gap_report(version, status)


def mic_transcription_status(
    config: Any, meeting_id: str, job: Any, *, check_audio: bool = True
) -> dict[str, Any]:
    """DB 실행 상태와 영속 결과를 합쳐 재진입 가능한 화면 상태를 반환한다."""
    from steps.transcriber import AudioAdmissionError

    path = checkpoint_dir(config, meeting_id) / "mic_transcription.json"
    try:
        saved = _read_json(path)
    except FileNotFoundError:
        saved = {}
    status = saved.get("status", "not_applicable")
    if not isinstance(status, str):
        raise ValueError("마이크 전사 상태 값이 올바르지 않습니다.")
    # 최초 분리 전사의 결과와, 혼합 전사에도 요청할 수 있는 마이크 재시도를 구분한다.
    original_split_status = not saved.get("request_id") and status in {
        "complete",
        "partial",
        "empty",
        "low_volume",
        "no_speech",
        "processing",
    }
    separate_mic_transcribed: bool | None = saved.get("separate_mic_transcribed")
    if original_split_status:
        separate_mic_transcribed = True
    elif not isinstance(separate_mic_transcribed, bool):
        try:
            prior = _read_json(path.with_name("transcribe.json"))
        except FileNotFoundError:
            separate_mic_transcribed = False
        except (OSError, ValueError):
            if not saved:
                raise
            # 보조 근거가 없어도 보존된 마이크 재시도 진행 상태는 제공한다.
            separate_mic_transcribed = None
        else:
            separate_mic_transcribed = prior.get("separate_mic_track") is True
    expiry = getattr(job, "audio_expired_at", "")
    expired = isinstance(expiry, str) and bool(expiry)
    if not saved:
        if separate_mic_transcribed:
            status = "unknown"
        elif (
            check_audio
            and not expired
            and str(getattr(job, "status", ""))
            in {
                "completed",
                "failed",
                "recorded",
            }
        ):
            try:
                if has_separate_mic_track(Path(job.audio_path)):
                    status = "unknown"
            except (OSError, ValueError, AudioAdmissionError):
                pass
    detected = saved.get("speech_detected") is True
    action = str(getattr(job, "requested_action", ""))
    job_status = str(getattr(job, "status", ""))
    if action == MIC_RETRY_ACTION and job_status == "queued":
        status = "retry_queued"
    elif action == MIC_RETRY_ACTION and job_status in {
        "recording",
        "transcribing",
        "diarizing",
        "embedding",
        "merging",
    }:
        status = "retrying"
    elif (action == MIC_RETRY_ACTION and job_status == "failed") or (
        status == "retrying" and job_status in {"completed", "failed", "recorded"}
    ):
        status = "retry_failed"
    messages = {
        "empty": "마이크에서 처리할 음성 구간을 찾았지만 내 발화의 전사 결과가 비어 있습니다.",
        "low_volume": "마이크에서 처리할 음성 구간을 찾았지만 음량 문제로 내 발화를 전사하지 못했습니다.",
        "partial": PARTIAL_MESSAGE,
        "retry_failed": "마이크 재전사를 완료하지 못했습니다. 기존 전사문은 보존했습니다.",
        "retry_queued": "내 마이크 트랙 재전사를 기다리고 있습니다.",
        "retrying": "내 마이크 트랙을 다시 처리하고 있습니다.",
        "complete": "마이크 트랙 전사를 완료했습니다.",
        "no_speech": "마이크에서 전사할 음성 구간을 찾지 못했습니다.",
        "processing": "마이크 트랙을 전사하고 있습니다.",
        "unknown": "이 회의에는 마이크 처리 기록이 없어 발화 누락 여부를 확인할 수 없습니다.",
    }
    available = status in (_ISSUES | {"complete", "unknown"}) and job_status in {
        "completed",
        "failed",
        "recorded",
    }
    source: dict[str, Any] = {}
    if available:
        try:
            _, source = _source_or_empty(config, meeting_id, Path(job.audio_path))
            available = (
                check_audio and not expired and has_separate_mic_track(Path(job.audio_path))
            )
        except (OSError, ValueError, TypeError, AttributeError, AudioAdmissionError):
            available = False
    intervals = saved.get("uncovered_intervals", [])
    version = saved.get("version", 1)
    can_upgrade = _can_upgrade_gap_report(version, status)
    can_check_short = (
        _needs_short_gap_check(saved, status)
        and available
        and job_status == "completed"
        and config.recording.split_track_processing.speech_verification
        and isinstance(source.get("utterances"), list)
        and (not source.get("mic_retry_bootstrap") or bool(source["utterances"]))
    )
    evidence_version = (
        version if type(version) is int and status in {"complete", "partial"} else None
    )
    legacy_message = ""
    if status == "partial":
        if evidence_version == 1:
            intervals = _legacy_gap_candidates(intervals, source)
            if intervals:
                legacy_message = (
                    "이전 버전이 표시한 구간입니다. 원음에서 마이크 발화를 확인할 수 있습니다."
                )
            else:
                status = "unknown"
                legacy_message = "이전 마이크 처리 기록에 현재 확인할 구간이 없습니다."
    else:
        intervals = []
    return {
        "meeting_id": meeting_id,
        "status": status,
        "separate_mic_transcribed": separate_mic_transcribed,
        "speech_detected": detected,
        "retry_available": available,
        "recheck_available": can_check_short and can_upgrade,
        "short_recheck_available": can_check_short,
        "message": legacy_message
        or (saved.get("message") if status == saved.get("status") else "")
        or messages.get(status, ""),
        "added_utterances": saved.get("added_utterances"),
        "no_new_speech": saved.get("no_new_speech") is True,
        "uncovered_intervals": intervals,
        "gap_evidence_version": evidence_version,
    }


async def recheck_legacy_mic_gaps(
    pipeline: Any, audio_path: Path, meeting_id: str, *, verify_short_speech: bool = False
) -> None:
    """회의 잠금 안에서 구형 후보를 원음으로 재평가하고 마이크 보고서만 갱신한다."""
    from core.nightly_window import finish_started_write

    config = pipeline._config
    cp = checkpoint_dir(config, meeting_id)
    path = cp / "mic_transcription.json"
    saved = await asyncio.to_thread(_read_json, path)
    version = saved.get("version", 1)
    status = saved.get("status")
    if not isinstance(status, str) or type(version) is not int:
        raise ValueError("마이크 보고서의 상태나 버전을 확인할 수 없습니다.")
    check_short = verify_short_speech and _needs_short_gap_check(saved, status)
    if (
        version in (3, _GAP_EVIDENCE_VERSION)
        and status in _SETTLED_GAP_STATUSES
        and not check_short
    ):
        return
    if version == 2 and status in {"no_speech", "empty"}:
        return
    if not check_short and not _can_upgrade_gap_report(version, status):
        raise ValueError("다시 확인할 이전 마이크 구간 기록이 없습니다.")
    settings = config.recording.split_track_processing
    if not settings.speech_verification:
        raise ValueError("음성 검증을 켜야 기존 구간을 다시 확인할 수 있습니다.")
    identity = await asyncio.to_thread(pipeline._validate_input, audio_path)
    await pipeline._validate_audio_duration(audio_path, identity)

    _, source = await asyncio.to_thread(read_source, config, meeting_id)
    rows = source.get("utterances")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("기존 전사문을 읽을 수 없습니다.")
    own = [row for row in _mic_rows(source) if str(row.get("text") or "").strip()]
    if any(not _valid_review_span((row.get("start"), row.get("end"))) for row in own):
        raise ValueError("기존 마이크 발화의 시간 범위를 확인할 수 없습니다.")
    minimum = (
        config.audio_quality.min_mean_volume_db
        if config.audio_quality.enabled
        else settings.speech_floor_dbfs
    )
    with TemporaryDirectory(prefix=".recap-mic-retry-", dir=cp) as folder:
        gain_guard: list[tuple[float, float]] = []
        tracks = await finish_started_write(
            asyncio.to_thread(
                extract_recording_tracks,
                audio_path,
                Path(folder),
                (MIC_CHANNEL,),
                identity,
                echo_settings=settings,
                gain_guard=gain_guard,
            )
        )
        track = (
            await finish_started_write(
                asyncio.to_thread(
                    prepare_recording_track,
                    tracks[MIC_CHANNEL],
                    settings,
                    minimum,
                    **({"gain_guard": gain_guard} if gain_guard else {}),
                )
            )
            if MIC_CHANNEL in tracks
            else None
        )
        verified = (
            await pipeline._verify_short_mic_gaps(
                track, own, settings, saved.get("model") or config.stt.model_name
            )
            if check_short and track and own
            else []
        )
    missing = (
        uncovered_mic_speech(
            track.review_speech_intervals,
            own,
            settings,
            decode_intervals=track.speech_intervals,
        )
        if track
        else []
    )
    if verified:
        verified = [list(span) for span in _interval_union(verified)]
        missing = [list(span) for span in _interval_union([*missing, *verified])]
    if track is None:
        status, message = "no_speech", "현재 기준으로 마이크에서 확인할 음성 구간이 없습니다."
    elif not own:
        if not missing:
            raise ValueError("기존 후보를 다시 판정할 음성 근거가 부족합니다.")
        status, message = (
            "empty",
            "마이크에서 음성을 확인했지만 기존 전사문에 내 발화가 없습니다.",
        )
    elif missing:
        status, message = "partial", PARTIAL_MESSAGE
    else:
        status, message = "complete", "현재 기준으로 마이크에서 확인할 전사 공백이 없습니다."
    updated = dict(
        saved,
        version=_GAP_EVIDENCE_VERSION,
        status=status,
        speech_detected=bool(track),
        message=message,
        uncovered_intervals=missing,
        short_speech_checked=check_short,
        verified_caption_edges=verified,
    )

    def publish() -> None:
        pipeline._assert_input_identity(audio_path, identity)
        atomic_write_json_pinned(path, updated, backup=False)

    await finish_started_write(asyncio.to_thread(publish))


async def retry_mic_track(
    pipeline: Any,
    audio_path: Path,
    meeting_id: str,
    *,
    model: str,
    on_step_start: Any = None,
    should_cancel: Any = None,
) -> None:
    """회의 lease를 가진 호출자가 마이크만 전사하고 원문 게시·재색인을 재개한다."""
    from core.reindex_recovery import _reindex_meeting_artifacts_locked
    from steps.transcriber import EmptyTranscriptError

    config = pipeline._config
    cp = checkpoint_dir(config, meeting_id)
    status_path = cp / "mic_transcription.json"
    journal_path = cp / "mic_retry.json"
    settings = config.recording.split_track_processing

    def finish(journal: dict[str, Any], source: dict[str, Any]) -> None:
        """추가 수와 남아 있는 음성 공백을 저장해 성공과 누락을 별도로 알린다."""
        own = _mic_rows(source)
        missing = uncovered_mic_speech(
            journal.get("review_speech_intervals", journal.get("speech_intervals", [])),
            own,
            settings,
            decode_intervals=journal.get("decode_intervals"),
        )
        checked = (
            journal.get("version") in (3, _GAP_EVIDENCE_VERSION)
            and journal.get("short_speech_checked") is True
        )
        verified = []
        if checked:
            # 복구 자막이 들어간 구간은 후보에서 제외하고, 새 자막 사이에 생긴 후보는
            # 아직 단문 인식으로 확인하지 않았으므로 다음 명시적 검사를 열어 둔다.
            current = {
                tuple(span)
                for span in _mic_caption_edge_spans(
                    journal["review_speech_intervals"], own, settings, journal["decode_intervals"]
                )
            }
            verified = [
                span for span in journal["verified_caption_edges"] if tuple(span) in current
            ]
            checked = current.issubset(tuple(span) for span in journal["short_review_candidates"])
            missing = [list(span) for span in _interval_union([*missing, *verified])]
        count = len(journal.get("mic_rows", []))
        message = PARTIAL_MESSAGE if missing else "마이크 트랙 전사를 완료했습니다."
        if not count:
            message = "새로 추가할 마이크 발화가 없습니다. 기존 발화와 편집을 그대로 보존했습니다."
            if missing:
                message = "이번 재전사에서 추가할 문장을 인식하지 못했습니다. 확인할 마이크 구간이 남아 있습니다."
        write_mic_status(
            status_path,
            "partial" if missing else "complete",
            True,
            model=model,
            message=message,
            added_utterances=count,
            no_new_speech=count == 0,
            version=journal.get("version", 2) if "review_speech_intervals" in journal else 1,
            uncovered_intervals=missing,
            short_speech_checked=checked,
            verified_caption_edges=verified,
        )

    def check_cancel() -> None:
        """마이크 추론과 게시 사이에서 취소 요청을 확인한다."""
        if should_cancel is not None and should_cancel():
            raise asyncio.CancelledError("마이크 재전사를 취소했습니다.")

    async def step(name: str) -> None:
        """기존 처리 이벤트와 취소 경계를 재사용한다."""
        check_cancel()
        if on_step_start is not None:
            await on_step_start(name)

    try:
        try:
            previous = _read_json(status_path)
        except FileNotFoundError:
            previous = {}
        source_path, source = await asyncio.to_thread(
            _source_or_empty, config, meeting_id, audio_path
        )
        try:
            journal = await asyncio.to_thread(_read_json, journal_path)
        except FileNotFoundError:
            journal = {}
        if journal.get("phase") == "complete":
            if journal.get("request_id", "") == previous.get("request_id", ""):
                if not journal.get("no_change") and source.get("mic_retry_id") != journal.get(
                    "attempt"
                ):
                    raise ValueError("마이크 재시도 결과와 현재 원문이 일치하지 않습니다.")
                # 명시적으로 재검사한 최신 결과를 이전 완료 저널의 음성 근거로 되돌리지 않는다.
                if (
                    previous.get("version") not in (3, _GAP_EVIDENCE_VERSION)
                    or previous.get("status") not in _SETTLED_GAP_STATUSES
                ):
                    finish(journal, source)
                return
            journal = {}
        write_mic_status(status_path, "retrying", True, model=model)
        if journal:
            # 실패 뒤 명시 재요청으로 색인을 재개한 작업도 완료 직후 종료되면
            # 같은 요청으로 인식해야 불필요한 두 번째 STT를 실행하지 않는다.
            journal["request_id"] = previous.get("request_id", "")
        if journal.get("phase") == "prepared" and previous.get("status") == "retry_failed":
            # 이전 시도에서 게시 전 원문이 바뀌었다면 새 요청 시점의 편집본을 기준으로
            # 이미 얻은 마이크 발화만 다시 결합하며 기존 '나' 편집도 그대로 둔다.
            current = read_text_no_follow(source_path) if source_path.exists() else None
            attempt = uuid.uuid4().hex
            mic_rows = _new_mic_rows(
                source, journal["mic_rows"], settings.transcript_time_tolerance_seconds
            )
            replacement = _with_mic_rows(config, meeting_id, source, mic_rows, attempt)
            if _mic_rows(replacement) != _mic_rows(journal["replacement"]):
                # 복구 대기 중 직접 편집한 자막에는 이전 단문 대조 결과를 적용하지 않는다.
                journal["short_speech_checked"] = False
            journal.update(
                attempt=attempt,
                source_path=str(source_path),
                source_sha256=hashlib.sha256(current.encode()).hexdigest()
                if current is not None
                else None,
                replacement=replacement,
                mic_rows=mic_rows,
                no_change=not mic_rows,
            )
            atomic_write_json_pinned(journal_path, journal, backup=True)
        if not journal:
            if not await asyncio.to_thread(has_separate_mic_track, audio_path):
                raise ValueError("마이크 트랙이 확인된 앱 녹음만 다시 처리할 수 있습니다.")
            identity = pipeline._validate_input(audio_path)
            await pipeline._validate_audio_duration(audio_path, identity)
            await step("transcribe")
            try:
                original = await asyncio.to_thread(read_text_no_follow, source_path)
            except FileNotFoundError:
                original = None
            # 강제 종료로 임시 채널이 남더라도 회의 소유와 45일 보관 기한을 판별할 수 있다.
            ensure_directory_no_follow(cp)
            with TemporaryDirectory(prefix=".recap-mic-retry-", dir=cp) as directory:
                gain_guard: list[tuple[float, float]] = []
                tracks = await asyncio.to_thread(
                    extract_recording_tracks,
                    audio_path,
                    Path(directory),
                    (MIC_CHANNEL,),
                    identity,
                    echo_settings=settings,
                    gain_guard=gain_guard,
                )
                if MIC_CHANNEL not in tracks:
                    raise EmptyTranscriptError("마이크 트랙에서 전사할 음성을 찾지 못했습니다.")
                minimum = (
                    config.audio_quality.min_mean_volume_db
                    if config.audio_quality.enabled
                    else settings.speech_floor_dbfs
                )
                track = await asyncio.to_thread(
                    prepare_recording_track,
                    tracks[MIC_CHANNEL],
                    settings,
                    minimum,
                    **({"gain_guard": gain_guard} if gain_guard else {}),
                )
                if track is None:
                    raise EmptyTranscriptError(
                        "마이크 트랙에서 전사할 음성 구간을 찾지 못했습니다."
                    )
                own = _mic_rows(source)
                checked = bool(settings.speech_verification)
                short_candidates = (
                    mic_caption_edge_candidates(track, own, settings) if checked else []
                )
                verified, short_segments = await pipeline._recognize_short_mic_gaps(
                    track, own, model, short_candidates
                )
                check_cancel()
                review_gaps = uncovered_mic_speech(
                    track.review_speech_intervals,
                    own,
                    settings,
                    decode_intervals=track.speech_intervals,
                )
                missing = (
                    uncovered_mic_speech(
                        track.review_speech_intervals,
                        own,
                        settings,
                        include_boundary_audio=True,
                        decode_intervals=track.speech_intervals,
                    )
                    if own and review_gaps
                    else []
                )
                # 짧은 공백은 본문과 대조한 바로 그 결과를 사용한다. 일반 누락만 따로
                # 읽고, 확인된 공백이 전혀 없을 때는 기존의 전체 마이크 재시도를 유지한다.
                segments = list(short_segments)
                if missing or not verified:
                    decode_track = (
                        replace(
                            track,
                            clip_timestamps=tuple(time for span in missing for time in span),
                            speech_intervals=tuple((left, right) for left, right in missing),
                        )
                        if missing
                        else track
                    )
                    try:
                        result = await pipeline._transcribe_wav(
                            decode_track.path,
                            selected_provider="local",
                            selected_model=model,
                            prepared_track=decode_track,
                        )
                        decoded = result.segments
                    except EmptyTranscriptError:
                        if not missing:
                            raise
                        decoded = []
                    if missing:
                        segments.extend(_clip_mic_gap_segments(decoded, missing, review_gaps))
                    else:
                        if not decoded:
                            raise EmptyTranscriptError("마이크 재전사 결과가 비어 있습니다.")
                        segments.extend(
                            _review_full_retry_segments(short_candidates, own, decoded)
                        )
            check_cancel()
            pipeline._assert_input_identity(audio_path, identity)
            mic_rows = [
                {
                    "text": segment.text,
                    "original_text": segment.text,
                    "speaker": SELF_SPEAKER,
                    "start": segment.start,
                    "end": segment.end,
                    "was_corrected": False,
                }
                for segment in segments
            ]
            tolerance = 0.0 if missing or verified else settings.transcript_time_tolerance_seconds
            mic_rows = _new_mic_rows(source, mic_rows, tolerance)
            attempt = uuid.uuid4().hex
            replacement = _with_mic_rows(config, meeting_id, source, mic_rows, attempt)
            journal = {
                "version": _GAP_EVIDENCE_VERSION,
                "attempt": attempt,
                "phase": "prepared",
                "source_path": str(source_path),
                "source_sha256": hashlib.sha256(original.encode()).hexdigest()
                if original is not None
                else None,
                "replacement": replacement,
                "request_id": previous.get("request_id", ""),
                "review_speech_intervals": track.review_speech_intervals,
                "decode_intervals": track.speech_intervals,
                "short_speech_checked": checked,
                "short_review_candidates": short_candidates,
                "verified_caption_edges": verified,
                "mic_rows": mic_rows,
                "no_change": not mic_rows,
            }
            atomic_write_json_pinned(journal_path, journal, backup=True)
        check_cancel()
        # 재개할 때도 현재 정규 원문만 대상으로 하며 journal의 임의 경로에는 쓰지 않는다.
        source_path, source = await asyncio.to_thread(
            _source_or_empty, config, meeting_id, audio_path
        )
        if str(source_path) != journal.get("source_path"):
            raise ValueError("마이크 재시도 중 원문의 저장 위치가 변경되었습니다.")
        if source.get("mic_retry_id") != journal.get("attempt"):
            try:
                current = await asyncio.to_thread(read_text_no_follow, source_path)
            except FileNotFoundError:
                current = None
            digest = hashlib.sha256(current.encode()).hexdigest() if current is not None else None
            if digest != journal.get("source_sha256"):
                raise ValueError("마이크 재시도 중 원문이 변경되어 덮어쓰지 않았습니다.")
            if journal.get("no_change"):
                journal["phase"] = "complete"
                atomic_write_json_pinned(journal_path, journal, backup=False)
                finish(journal, source)
                return
            atomic_write_json_pinned(source_path, journal["replacement"], backup=True)
        journal["phase"] = "published"
        atomic_write_json_pinned(journal_path, journal, backup=False)
        await step("embed")
        await _reindex_meeting_artifacts_locked(config, pipeline._model_manager, meeting_id)
        journal["phase"] = "complete"
        atomic_write_json_pinned(journal_path, journal, backup=False)
        _, final_source = await asyncio.to_thread(read_source, config, meeting_id)
        finish(journal, final_source)
    except (Exception, asyncio.CancelledError):
        message = "마이크 재전사를 완료하지 못했습니다. 기존 발화와 편집은 보존했습니다."
        try:
            journal = _read_json(journal_path)
            if journal.get("phase") == "published":
                message = "내 마이크 발화는 저장했지만 검색 반영이 끝나지 않았습니다. 다시 시도하면 검색 반영만 재개합니다."
            write_mic_status(status_path, "retry_failed", True, model=model, message=message)
        except FileNotFoundError:
            write_mic_status(status_path, "retry_failed", True, model=model, message=message)
        raise
