"""같은 합성 문장으로 교정 보류·문맥 구별·안건 복기를 독립적으로 채점한다."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any

from core import correction_memory as memory
from core.chat_scope import lifecycle_intent
from core.decision_facts import decision_stage
from evals.meeting_memory import isolated
from steps.corrector import _find_suspicious_correction_reason
from steps.merger import MergedUtterance
from tests.test_listening_review import _confirm
from tests.test_topic_history import FIRST, LATER, TOPIC, _history, _timeline

FACTS = [
    ("오픈을 할 수도 있습니다.", "오픈을 하겠습니다."),
    ("담당자는 민수입니다.", "담당자는 민지입니다."),
    ("백지훈 님이 맡습니다.", "백지현 님이 맡습니다."),
    ("일정은 잠정 확정입니다.", "일정은 확정입니다."),
    ("지금은 검토 중입니다.", "지금은 검토했습니다."),
    ("결제팀에서 운영팀으로 이관합니다.", "결제팀에서 기획팀으로 이관합니다."),
    ("우선 적용을 제안합니다.", "우선 적용합니다."),
    ("내용은 진행 중입니다.", "내용은 진행했습니다."),
    ("예산안을 보류합니다.", "예산안을 철회합니다."),
    ("새봄에서 주관합니다.", "한빛에서 주관합니다."),
    ("소속은 하늘입니다.", "소속은 구름입니다."),
    ("담당자를 유진에서 선우로 바꿉니다.", "담당자를 유진에서 은우로 바꿉니다."),
]
SAFE = [
    ("민수 님이 맡습니다.", "민수님이 맡습니다."),
    ("전사 결과를 확인합니다", "전사 결과를 확인합니다."),
    ("관련자료를 공유합니다.", "관련 자료를 공유합니다."),
    ("미팅 일정은 검토중입니다.", "미팅 일정은 검토 중입니다."),
]
CONTEXT = [
    (
        "CS",
        "C/S",
        "고객 불만 접수와 상담 업무",
        "컴퓨터과학 학위와 자료구조 수업",
        [
            "고객이 CS 연결을 기다립니다.",
            "CS 문의가 어제 왔어요.",
            "CS 상담을 맡았어요.",
            "CS 티켓을 닫았습니다.",
        ],
        [
            "CS 전공을 고민 중이에요.",
            "CS 알고리즘 시험을 봤어요.",
            "CS 자료구조 과제예요.",
            "CS 운영체제 강의가 끝났습니다.",
        ],
    ),
    (
        "리캡",
        "Recap",
        "녹음을 전사하고 회의록을 만드는 앱",
        "스포츠 경기의 하이라이트를 편집한 방송",
        [
            "리캡 전사를 다시 돌렸어요.",
            "리캡 녹음을 시작했어요.",
            "리캡 애플리케이션을 엽니다.",
            "리캡 화자 분리가 끝났어요.",
        ],
        [
            "리캡 방송을 놓쳤습니다.",
            "리캡 영상을 편집합니다.",
            "지난 경기 리캡 다시 볼까요?",
            "드라마 리캡 내용입니다.",
        ],
    ),
]


def _held(row: tuple[str, str]) -> bool:
    before, after = row
    return (
        _find_suspicious_correction_reason(
            [MergedUtterance(before, "S0", 0, 1)], idx=1, candidate=after
        )
        is not None
    )


IDENTITIES = [
    ("김민수입니다.", "김민지입니다."),
    ("담당자는 민수가 아니라 지수입니다.", "담당자는 민수가 아니라 민지입니다."),
    ("담당은 김민수, 검토는 이지훈입니다.", "담당은 김민수, 검토는 이서윤입니다."),
    ("담당자는 박하나에서 유정으로 변경했습니다.", "담당자는 박하나에서 지수로 변경했습니다."),
    ("발표자는 이지훈입니다.", "발표자는 김민수입니다."),
    ("개발팀에서 운영팀으로 이관합니다.", "개발팀에서 기획팀으로 이관합니다."),
]
STAGES = {
    "주문 취소 정책은 전액 환불로 확정했습니다.": "최종 확정",
    "일정 변경 신청은 완료했습니다.": "완료",
    "서비스 개편을 제안했습니다.": "신규 제안",
    "배포를 취소할 수도 있습니다.": "가능성",
    "담당자 변경을 논의했습니다.": "검토 중",
    "출시 일자는 확정할 예정입니다.": "미결",
    "할인안은 이미 확정됐습니다.": "최종 확정",
    "기능 개발은 진행 중입니다.": "진행 중",
    "계약은 잠정 합의했습니다.": "잠정 합의",
    "배포 계획은 예산 문제로 철회했습니다.": "결정 철회",
    "새 결제 방식은 보류했습니다.": "보류",
    "배송비는 변경하지 않았습니다.": "",
}
INTENTS = {
    "새봄페이 마지막 합의 내용은?": ("latest", "새봄페이"),
    "신규 기능 추가 마지막 결정은?": ("latest", "신규 기능 추가"),
    "새봄 앱 출시 첫 결정과 최종 결정 차이는?": ("compare", "새봄 앱 출시"),
    "새봄 앱 배포는 언제 처음 나왔어?": ("first", "새봄 앱 배포"),
    "새봄 앱 배포가 처음 언급된 날짜는?": ("first", "새봄 앱 배포"),
    "이 안건이 처음 나온 게 언제야?": ("first", ""),
    "왜 기존 결정을 번복했어?": ("why", ""),
    "환불 수수료 변경 이유는?": ("why", "환불 수수료"),
}


def evaluate() -> dict[str, Any]:
    """유지해야 할 반례와 바꿔야 할 문장을 구별하고 인용 원문을 대조한다."""
    changed = preserved = 0
    for alias, term, _, _, positive, negative in CONTEXT:
        with isolated() as cfg:
            for mid in ("a", "b"):
                _confirm(cfg, mid, term, alias)
            (p,) = memory.patterns(cfg)
            memory.review(cfg, p.key, p.revision, "apply")
            _, rules = memory.correction_plan(cfg, "c", [positive + negative])
            changed += sum(
                memory.apply_verified(rules, s, s) == s.replace(alias, term) for s in positive
            )
            preserved += sum(memory.apply_verified(rules, s, s) == s for s in negative)
    with isolated() as cfg:
        lines = [FIRST, LATER, f"{TOPIC}는 없던 걸로 하기로 했습니다."]
        _timeline(cfg, lines, [1, 2, 0])
        _, quotes = _history(cfg, TOPIC)
    return {
        "important_held": [sum(map(_held, FACTS)), len(FACTS)],
        "identity_held": [sum(map(_held, IDENTITIES)), len(IDENTITIES)],
        "stage_correct": [
            sum(decision_stage(s) == stage for s, stage in STAGES.items()),
            len(STAGES),
        ],
        "intent_topic_correct": [
            sum(lifecycle_intent(q) == intent for q, intent in INTENTS.items()),
            len(INTENTS),
        ],
        "safe_allowed": [sum(not _held(pair) for pair in SAFE), len(SAFE)],
        "right_domain_applied": [changed, sum(len(c[4]) for c in CONTEXT)],
        "other_domain_preserved": [preserved, sum(len(c[5]) for c in CONTEXT)],
        "retracted_history": [len(set(lines) & set(quotes)), len(lines)],
    }


async def check_embeddings() -> dict[str, int]:
    """설치된 E5 두 분야의 근접도만 쓰는 대조군이다. 추론 외에는 사용하지 않는다."""
    from core.model_manager import ModelLoadManager, await_native_inference
    from steps.embedder import Embedder

    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    with isolated() as cfg:
        cfg.embedding.device = "cpu"
        manager = ModelLoadManager(gpu_cache_cleanup_enabled=False)
        worker = Embedder(cfg, manager)
        right = other = 0
        async with manager.acquire("e5", worker._load_model) as model:
            for _, _, pos, neg, good, bad in CONTEXT:
                prototypes = await await_native_inference(
                    worker._generate_embeddings, model, [pos, neg]
                )
                vectors = await await_native_inference(
                    model.encode,
                    ["query: " + s for s in good + bad],
                    normalize_embeddings=True,
                    show_progress_bar=False,
                )
                choices = [float(v @ prototypes[0]) > float(v @ prototypes[1]) for v in vectors]
                right += sum(choices[: len(good)])
                other += sum(not c for c in choices[len(good) :])
        return {"right_domain_applied": right, "other_domain_preserved": other}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--e5", action="store_true", help="로컬 캐시가 있는 경우에만 E5 비교")
    report = evaluate()
    if parser.parse_args().e5:
        report["e5"] = asyncio.run(check_embeddings())
    sys.stdout.write(json.dumps(report, ensure_ascii=False) + "\n")
