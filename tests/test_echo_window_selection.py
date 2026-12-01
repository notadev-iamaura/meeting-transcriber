"""겹말이 차분 파형과 원파형의 일치도에 서로 다르게 나타나는 경우를 검증한다."""

import numpy as np
import pytest

from core.echo_suppression import suppress_recording_echo


@pytest.mark.parametrize("polarity", [1, -1])
def test_low_frequency_double_talk_cannot_disqualify_clean_echo_windows(polarity: int) -> None:
    rate = 16000
    rng = np.random.default_rng(2822)
    far = np.convolve(rng.normal(0, 0.05, 8 * rate), [0.2, 0.6, 0.2], "same").astype(np.float32)
    delay = round(0.374 * rate)
    echo = polarity * 0.55 * np.pad(far, (delay, 0))[: len(far)]
    overlap = slice(2 * rate, 5 * rate)
    near = np.zeros_like(echo)
    low = np.convolve(rng.normal(size=3 * rate), np.hanning(101), "same")
    near[overlap] = 0.035 * low / np.sqrt(np.mean(low**2))
    # 겹말의 저음은 마이크 에너지를 지배하면서 차분 상관은 거의 바꾸지 않는다.
    # 환경 잡음이 있는 상대 단독 발화는 이 겹말보다 차분 상관이 낮게 측정된다.
    ambient = rng.normal(0, 0.002, len(far)).astype(np.float32)
    ambient[overlap] = 0
    mic = near + echo + ambient
    cleaned, applied = suppress_recording_echo(mic, np.pad(far, (rate // 2, 0)), rate)

    assert applied
    solo = slice(5 * rate, len(far))
    assert np.linalg.norm(cleaned[solo] - ambient[solo]) < 0.02 * np.linalg.norm(echo[solo])
    recovered = np.dot(cleaned[overlap], near[overlap]) / np.dot(near[overlap], near[overlap])
    assert recovered == pytest.approx(1.0, abs=0.02)


def test_three_direct_windows_are_insufficient_with_otherwise_independent_low_voice() -> None:
    rate = 16000
    rng = np.random.default_rng(2822)
    far = np.convolve(rng.normal(0, 0.05, 8 * rate), [0.2, 0.6, 0.2], "same").astype(np.float32)
    echo = 0.55 * np.pad(far, (round(0.374 * rate), 0))[: len(far)]
    near = np.convolve(rng.normal(size=len(far)), np.hanning(101), "same")
    near *= 0.045 / np.sqrt(np.mean(near**2))
    near[rate // 2 : 2 * rate] = 0
    mic = echo + near.astype(np.float32)
    cleaned, applied = suppress_recording_echo(mic, np.pad(far, (rate // 2, 0)), rate)

    assert not applied
    np.testing.assert_array_equal(cleaned, mic)
