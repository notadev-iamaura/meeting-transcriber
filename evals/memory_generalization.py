"""동일한 문맥만 반복한 성적과 새 용어·안건으로 옮겼을 때의 성적을 분리한다."""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass
from unittest.mock import MagicMock

from config import AppConfig
from core import correction_memory as memory
from core.agenda_records import refresh_agenda_records
from core.decision_facts import decision_stage
from core.listening_review import mark_reviewed
from evals.meeting_memory import isolated
from evals.memory_safety import _held
from search.chat import ChatEngine
from tests.test_topic_history import _timeline


@dataclass(frozen=True)
class Usage:
    """앞선 검수 두 건, 같은 뜻과 다른 뜻, 반복 단서가 없는 같은 뜻의 새 발화."""

    alias: str
    term: str
    history: tuple[str, str]
    same: str
    different: str
    paraphrase: str


# 검수 입력에만 {}를 사용한다. 평가 입력과 정답은 후보 생성이나 승인을 위해 사용하지 않는다.
TRANSFER = (
    Usage(
        "라임",
        "Lime",
        ("정산 {} 잔액을 맞춰요.", "{} 정산 오류입니다."),
        "월말 정산에서 라임 내역을 봐요.",
        "레몬 대신 라임 껍질을 넣습니다.",
        "라임 입출금 원장을 엽니다.",
    ),
    Usage(
        "코드",
        "Chord",
        ("{} 화성 연습을 합니다.", "화성 수업에서 {} 자료를 봐요."),
        "코드 화성의 기초를 가르쳐요.",
        "소스 코드 리뷰를 끝냈어요.",
        "기타 코드 악보도 챙겼습니다.",
    ),
    Usage(
        "폴더",
        "Folder",
        ("{} 문서 보관함입니다.", "문서 권한을 {} 단위로 설정해요."),
        "문서마다 폴더 경로를 적어요.",
        "폴더 휴대폰을 접었어요.",
        "폴더 파일을 복사했습니다.",
    ),
    Usage(
        "파인",
        "Pine",
        ("수목 {} 분류표입니다.", "{} 수목 표본을 골라요."),
        "파인 수목의 분포도입니다.",
        "길에 깊게 파인 자국이에요.",
        "침엽수 중 파인 묘목을 골랐어요.",
    ),
    Usage(
        "패스",
        "Pass",
        ("{} 잠금 코드를 바꿉니다.", "화면 잠금 {} 입력입니다."),
        "잠금 해제는 패스 번호로 합니다.",
        "축구 경기에서 패스 연습을 해요.",
        "인증할 때 패스 번호를 씁니다.",
    ),
    Usage(
        "사인",
        "Sign",
        ("계약 {} 절차를 설명해요.", "{} 계약 서류입니다."),
        "계약 당일 사인 누락을 막아요.",
        "삼각함수 사인 그래프입니다.",
        "동의서에 전자 사인 부탁해요.",
    ),
    Usage(
        "PO",
        "P/O",
        ("{} 발주 금액은 같아요.", "발주 취합은 {} 번호순입니다."),
        "이번 발주 건의 PO 번호를 읽어요.",
        "제품 기획 PO 채용 공고입니다.",
        "구매 주문 PO 내역을 엽니다.",
    ),
    Usage(
        "포트",
        "Port",
        ("방화벽 {} 규칙입니다.", "{} 방화벽 구성을 바꿔요."),
        "방화벽의 포트 목록을 찍어요.",
        "전기 포트 뚜껑을 닫으세요.",
        "서버 포트 접근을 허용해요.",
    ),
)

PADDING = (
    ("CS", "C/S", "CS를 다시 봐요.", "고객 CS 요청입니다.", "CS 전공 수업입니다."),
    ("리캡", "Recap", "리캡 자료가 왔어요.", "리캡 녹음을 켭니다.", "리캡 영화 방송입니다."),
)

# 비슷한 이름의 방해 안건을 뒤에 저장해 최신 결정의 원문과 출처를 함께 채점한다.
TOPICS = (
    ("산호 자재", "산호섬 자재"),
    ("서해 운임", "서해 운임표"),
    ("만월 경보", "만월 경보등"),
    ("보조금 정산", "보조금 정산서"),
    ("금성 원단", "금성사 원단"),
    ("설원 도면", "설원 도면함"),
    ("북항 선박", "북항 선박용품"),
    ("농장 입고", "농장 입고증"),
)

STATES = (
    ("제안서 심사는 마쳤습니다.", "완료"),
    ("가정용 세제는 5천원으로 합의했습니다.", "최종 확정"),
    ("보류 목록은 북쪽 창고로 결정했습니다.", "최종 확정"),
    ("변경 이력은 전부 확인 완료했습니다.", "완료"),
    ("승인 대장은 작성 중입니다.", "진행 중"),
    ("공연은 취소할 수 있습니다.", "가능성"),
    ("야간 통행을 잠정 허용하기로 했습니다.", "잠정 합의"),
    ("공정 검사는 보류했습니다.", "보류"),
    ("재고 조사는 철회했습니다.", "결정 철회"),
    ("분기별 지원금은 최종 확정했습니다.", "최종 확정"),
)
ROLES = ("담당자", "소속", "책임자", "조직명", "발표자", "승인자")


def _approve(config: AppConfig, samples: tuple[Usage, ...]) -> None:
    """모의 검수는 과거 두 회의만 저장하고 승인한다."""
    for i in range(2):
        mid = f"meeting_2026010{i + 1}_100000"
        turns = [
            dict(
                original_text=u.history[i].replace("{}", u.alias),
                text=u.history[i].replace("{}", u.term),
                speaker="S1",
                start=j * 3,
                end=j * 3 + 2,
            )
            for j, u in enumerate(samples)
        ]
        source = {"utterances": turns}
        for j, row in enumerate(turns):
            mark_reviewed(source, j, row["original_text"])
        path = config.paths.resolved_checkpoints_dir / mid / "correct.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(source), encoding="utf-8")
        refresh_agenda_records(config, mid)
    for rule in memory.patterns(config):
        if rule.status == "review":
            memory.review(config, rule.key, rule.revision, "apply")


def _predict(config: AppConfig, text: str, *others: str) -> str:
    _, rules = memory.correction_plan(config, "future", [[text, *others]])
    return memory.apply_verified(rules, text, text)


def _transfers() -> dict[str, list[int]]:
    rows: dict[str, list[bool]] = {
        k: [] for k in ("activated", "same", "different", "mixed", "paraphrase")
    }
    for u in TRANSFER:
        with isolated() as cfg:
            _approve(cfg, (u,))
            rows["activated"].append(
                any(
                    p.alias == u.alias and p.term == u.term
                    for p in memory.patterns(cfg, approved_only=True)
                )
            )
            positive = u.same.replace(u.alias, u.term)
            rows["same"].append(_predict(cfg, u.same) == positive)
            rows["different"].append(_predict(cfg, u.different) == u.different)
            rows["mixed"].append(
                _predict(cfg, u.same + " " + u.different) == positive + " " + u.different
            )
            rows["paraphrase"].append(
                _predict(cfg, u.paraphrase) == u.paraphrase.replace(u.alias, u.term)
            )
    return {name: [sum(values), len(values)] for name, values in rows.items()}


def _padding() -> dict[str, list[int]]:
    stable = correct = total = 0
    others = ("파이선", "잰데스크")
    for alias, term, unknown, same, different in PADDING:
        with isolated() as cfg:
            samples = tuple(
                Usage(a, b, ("오늘은 {} 이야기입니다.", "다음은 {} 현황이에요."), "", "", "")
                for a, b in ((alias, term), (others[0], "파이썬"), (others[1], "젠데스크"))
            )
            _approve(cfg, samples)
            for text, expected in [
                (unknown, unknown),
                (same, same.replace(alias, term)),
                (different, different),
            ]:
                plain = _predict(cfg, text)
                adjacent = _predict(cfg, text, *others)
                total += 1
                stable += plain == adjacent
                correct += plain == adjacent == expected
    return {"batch_stable": [stable, total], "batch_correct": [correct, total]}


async def _agenda() -> dict[str, list[int]]:
    exact = clean = 0
    for topic, other in TOPICS:
        with isolated() as cfg:
            lines = [f"{topic}는 8월 10일로 확정했습니다.", f"{other}는 8월 19일로 확정했습니다."]
            _timeline(cfg, lines, [1, 0])
            engine = ChatEngine(config=cfg, model_manager=MagicMock(), search_engine=MagicMock())
            result = await engine.chat(f"{topic} 마지막 결정은 뭐야?")
            refs = [(r.meeting_id, r.quote.text if r.quote else None) for r in result.references]
            exact += (
                refs == [("meeting_20260301_130000", lines[0])] and "최종 확정" in result.answer
            )
            clean += (
                all(mid != "meeting_20260302_130000" for mid, _ in refs)
                and "8월 19일" not in result.answer
            )
    return {"agenda_exact": [exact, len(TOPICS)], "agenda_no_intrusion": [clean, len(TOPICS)]}


def evaluate() -> dict[str, list[int]]:
    """무조건 보류하거나 바꾸는 방식으로 두 방향 모두 통과할 수 없게 별도로 채점한다."""
    names = [f"{role}{'는' if role.endswith('자') else '은'} 바람솔입니다" for role in ROLES]
    return {
        **_transfers(),
        **_padding(),
        **asyncio.run(_agenda()),
        "state": [sum(decision_stage(s) == expected for s, expected in STATES), len(STATES)],
        "identity": [sum(_held((s, s.replace("바람솔", "바람결"))) for s in names), len(names)],
        "punctuation": [sum(not _held((s, s + ".")) for s in names), len(names)],
    }


if __name__ == "__main__":
    sys.stdout.write(json.dumps(evaluate(), ensure_ascii=False) + "\n")
