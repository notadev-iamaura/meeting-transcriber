"""승인 표기나 평가용 문장을 보지 않고 별도 주제 쌍에서 문맥 유사도 하한을 정한다."""

from __future__ import annotations

import asyncio
import json
import math
import sys
from typing import Any

from config import AppConfig
from core.model_manager import ModelLoadManager, await_native_inference
from core.spelling_semantics import BACKGROUND, centered_vectors

# 왼쪽은 반복된 단서, 오른쪽은 그 분야에서 다른 표현을 쓴 문맥이다.
# 서로 다른 행을 엇갈려 붙인 쌍을 음성 표본이나 정답과 독립적인 대조군으로 쓴다.
DEVELOPMENT = (
    ("철도", "기차 승차권"),
    ("택배", "배송 송장"),
    ("기온", "날씨 온도"),
    ("육아", "아이 돌봄"),
    ("식당", "점심 메뉴"),
    ("병원", "외래 진료"),
    ("비행기", "항공편 탑승"),
    ("선거", "유권자 투표"),
    ("건설", "현장 시공"),
    ("운동", "근력 훈련"),
    ("강의", "교수 수업"),
    ("수영", "물놀이 수중"),
    ("농사", "농작물 재배"),
    ("회화", "그림 물감"),
    ("자전거", "페달 안장"),
    ("조명", "전구 밝기"),
    ("임대", "월세 보증금"),
    ("옷감", "섬유 원단"),
    ("커피", "원두 로스팅"),
    ("지진", "진동 규모"),
    ("도서관", "책 대출"),
    ("교통", "도로 정체"),
    ("영화", "극장 상영"),
    ("등산", "산행 정상"),
    ("재판", "법정 판결"),
    ("미용실", "머리 손질"),
    ("축제", "지역 행사"),
    ("피아노", "건반 연주"),
    ("광산", "광물 채굴"),
    ("우주", "행성 궤도"),
    ("청소", "먼지 제거"),
    ("바다", "해변 파도"),
)


def calibrate(model: Any, config: AppConfig) -> dict[str, float | int]:
    """대조군 99.5백분위를 천분위에서 올린다. 평가 결과에 따라 조정하지 않는다."""
    n = len(DEVELOPMENT)
    texts = [
        config.embedding.query_prefix + s
        for column in zip(*DEVELOPMENT, strict=True)
        for s in column
    ]
    texts.extend(config.embedding.query_prefix + s for s in BACKGROUND)
    encoded = model.encode(texts, normalize_embeddings=True, show_progress_bar=False)
    vectors = encoded[: 2 * n]
    relative = centered_vectors(vectors, encoded[2 * n :])
    scores = vectors[:n] @ vectors[n:].T
    residual = relative[:n] @ relative[n:].T
    controls = sorted(float(scores[i, j]) for i in range(n) for j in range(n) if i != j)
    limit = math.ceil(controls[math.ceil(len(controls) * 0.995) - 1] * 1000) / 1000
    # 기존 방법이 거절한 음성 대조군에 추가 오탐이 없도록 최대값보다 크게 잡는다.
    highest = max(
        float(residual[i, j])
        for i in range(n)
        for j in range(n)
        if i != j and scores[i, j] < limit
    )
    cutoff = (math.floor(highest * 1000) + 1) / 1000
    combined = (scores >= limit) | (residual >= cutoff)
    return {
        "threshold": limit,
        "pairs": n,
        "hits": sum(int(scores[i, i] >= limit) for i in range(n)),
        "controls": len(controls),
        "false_hits": sum(v >= limit for v in controls),
        "centered_threshold": cutoff,
        "combined_hits": int(combined.trace()),
        "combined_false_hits": int(combined.sum() - combined.trace()),
    }


async def main() -> None:
    """운영 데이터를 사용하지 않고 로컬 캐시에서 실행한다."""
    from sentence_transformers import SentenceTransformer

    cfg = AppConfig()
    manager = ModelLoadManager(gpu_cache_cleanup_enabled=False)

    def load() -> Any:
        return SentenceTransformer(cfg.embedding.model_name, device="cpu", local_files_only=True)

    async with manager.acquire("e5", load) as model:
        result = await await_native_inference(calibrate, model, cfg)
    sys.stdout.write(json.dumps(result) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
