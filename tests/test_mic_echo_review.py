"""마이크와 상대방 녹음에서 비슷하게 보이는 문장을 검토하는 기준을 확인한다."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

import pytest

from core.mic_echo_review import MicEchoReview, find_mic_echo_review


@dataclass
class Row:
    """테스트용 합성 발화."""

    speaker: str
    start: float
    text: str
    end: float = 0.0


_LINE = "월요일 오전 회의 자료를 공유하겠습니다"


def test_order_and_best_one_to_one_match() -> None:
    """목록 순서와 무관하게 완전 일치를 우선하고 한 상대 발화를 재사용하지 않는다."""
    rows = [
        Row("SPEAKER_0", 20, _LINE),
        Row("나", 21, _LINE + "요"),
        Row("나", 17, unicodedata.normalize("NFD", _LINE.replace(" ", "") + ".")),
        Row("나", 40, _LINE),
        Row("SPEAKER_0", 41, _LINE + "요"),
    ]
    assert find_mic_echo_review(rows) == MicEchoReview(candidates={2: 0, 3: 4})


@pytest.mark.parametrize(
    ("other", "at", "self_text", "remote_text"),
    [
        ("SPEAKER_0", 20, "네 맞습니다", "네 맞습니다"),
        ("SPEAKER_0", 23.1, _LINE, _LINE),
        ("SPEAKER_0", 20, _LINE, "저는 화요일 오후에 다른 안건을 논의하고 싶습니다"),
        ("UNKNOWN", 20, _LINE, _LINE),
        ("참석자 ?", 20, _LINE, _LINE),
        ("", 20, _LINE, _LINE),
        ("나", 20, _LINE, _LINE),
        ("SPEAKER_0", float("nan"), _LINE, _LINE),
        ("SPEAKER_0", 20, "가" * 513, "가" * 513),
    ],
)
def test_rejects_unreliable_matches(
    other: str, at: float, self_text: str, remote_text: str
) -> None:
    """불명 화자·짧은 맞장구·다른 동시 발화·장문은 숨김 후보에 포함하지 않는다."""
    assert find_mic_echo_review([Row("나", 20, self_text), Row(other, at, remote_text)]) == (
        MicEchoReview()
    )


def test_dense_timestamp_is_unreviewable_but_later_turn_still_matches() -> None:
    """시간이 몰린 목록에서 임의 매칭을 피하고 다른 시간대는 독립적으로 비교한다."""
    rows = [Row("나", 0, _LINE), *[Row("SPEAKER_0", 0, _LINE) for _ in range(30)]]
    rows.extend([Row("나", 10, _LINE), Row("SPEAKER_1", 10, _LINE)])
    assert find_mic_echo_review(rows) == MicEchoReview(candidates={31: 32})


def test_different_transcribed_counts_remain_visible_alongside_genuine_responses() -> None:
    rows = [
        Row(
            "참석자 1",
            238,
            "서가에 벌써 한 권인데 적어도 1권 정도는 그 옆에 넉넉하게 더 채우는 것이 좋을 것 같아요.",
            244,
        ),
        Row("나", 239, "서가에 1권이 적어도 3권 정도면 채우는 것이 좋을 것 같아요.", 244),
        Row(
            "나",
            244,
            "반납이 밀린 도서까지 세어 보면 다른 서가에도 2권 정도 놓을 수 있을까요?",
            250,
        ),
        Row("참석자 1", 250, "합계 3권입니다.", 252),
        Row("나", 251, "네, 세 권이군요. 확인했어요.", 254),
    ]
    assert find_mic_echo_review(rows) == MicEchoReview(number_disagreements={1: 0})


@pytest.mark.parametrize(
    ("mic_value", "remote_value"),
    [
        ("5월 15일", "5월 16일"),
        ("1.23", "12.3"),
        ("−10%", "+10%"),
        ("1천만 원", "1백만 원"),
        ("두 배", "세 배"),
        ("한 명", "두 명"),
        ("3시간", "3분"),
    ],
)
def test_nearly_identical_number_or_date_is_never_foldable(
    mic_value: str, remote_value: str
) -> None:
    def phrase(value: str) -> str:
        return f"다음 회의 자료에 포함할 숫자는 {value} 기준으로 작성해 주세요."

    rows = [Row("나", 20, phrase(mic_value), 24), Row("참석자 1", 21, phrase(remote_value), 24)]
    assert find_mic_echo_review(rows) == MicEchoReview(number_disagreements={0: 1})
    rows[0].end = 21  # 상대가 같은 말을 되물어도 발화가 끝난 뒤라면 겹침으로 보지 않는다.
    assert find_mic_echo_review(rows) == MicEchoReview()


def test_equivalent_spacing_and_minus_glyph_allow_duplicate_review() -> None:
    rows = [
        Row("나", 20, "변경할 도서 수량 두 권과 예산 −10%를 확인해 주세요.", 24),
        Row("참석자 1", 21, "변경할 도서 수량 두권과 예산 -10 %를 확인해 주세요.", 24),
    ]
    assert find_mic_echo_review(rows) == MicEchoReview(candidates={0: 1})
