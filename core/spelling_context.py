"""겹치는 약어나 제품명에 대해 같은 절 안의 분야 단서를 비교한다."""

from __future__ import annotations

import re
import unicodedata

# 한글 조사·복합어를 포함한다. 반대 분야와 부정 표지는 승인된 프로젝트보다 우선한다.
_DOMAINS = (
    (
        {"cs", "씨에스", "c/s"},
        re.compile(
            r"(?<!\w)(?:고객|문의|상담|티켓|응대|콜센터|인입|에이전트|헬프데스크|Zendesk|젠데스크)",
            re.I,
        ),
        re.compile(
            r"(?<!\w)(?:전공|알고리즘|자료\s*구조|컴퓨터\s*과학|학과|컴공|운영\s*체제|수강|강의)"
        ),
    ),
    (
        {"리캡", "recap"},
        re.compile(
            r"(?<!\w)(?:전사|녹음|애플리케이션|어플리케이션|앱|회의록|화자|설치|배포|업데이트|마이크|STT)",
            re.I,
        ),
        re.compile(
            r"(?<!\w)(?:방송|영상|지난\s*경기|경기\s*요약|하이라이트|스포츠|유튜브|다시\s*보기|드라마)"
        ),
    ),
)
_CLAUSE = re.compile(r"[,;!?。？！\n]|\.(?!\w)|(?:반면|하지만|그리고|그런데|대신)\s+")
_NEGATED = re.compile(r"아니라|아닌|말고")
_FILLER = frozenset(
    [
        "오늘",
        "어제",
        "내일",
        "다음",
        "이번",
        "지난",
        "지금",
        "먼저",
        "다시",
        "일단",
        "우선",
        "저희",
        "우리",
        "여기",
        "저기",
        "이번에",
        "관련",
        "이번에는",
        "내용",
        "업무",
        "확인",
        "진행",
        "예정",
        "작업",
        "자료",
        "회의",
        "현황",
        "검토",
        "공유",
        "담당자",
        "변경",
        "사항",
        "사용",
        "대한",
        "건의",
        "경우",
        "계획",
        "정리",
        "요청",
        "부분",
        "같이",
        "통해",
        "맞는",
        "이야기",
        "설명",
        "해당",
        "전달",
    ]
)
_PARTICLE = re.compile(
    r"(?:에서는|에서도|에서만|으로는|으로도|으로부터|로부터|보다는|보다도|처럼은|까지는|"
    r"보다|에서|으로|마다|부터|까지|에게|처럼|하고|[을를은는이가와과도의에로만])$"
)
_PREDICATE = re.compile(
    r"^(.{2,}?)(?:했습니다|하였습니다|합니다|했어요|하셨어요|하세요|해요|됩니다|됐습니다|되었습니다)$"
)
_SHORT_CODE = re.compile(r"[A-Za-z](?:[./-]?[A-Za-z]){1,2}")


def context_words(
    clause: str, alias: str, term: str, *, for_similarity: bool = False
) -> frozenset[str]:
    """같은 절의 내용어만 남긴다. 표기 자체나 반복적인 회의 문구는 근거로 쓰지 않는다."""

    def tokens(value: str) -> list[str]:
        return re.findall(r"[^\W_]+", unicodedata.normalize("NFC", value).casefold())

    excluded = set(tokens(alias)) | set(tokens(term))
    words = set()
    actions = set()
    for word in tokens(clause):
        if word in excluded or word.isnumeric():
            continue
        if word.endswith(("니다", "어요", "해요", "세요")):
            # 행동을 나타내는 서술어도 분야 구분에 도움이 된다. 명시적 승인 단서로
            # 승격하지 않고 임베딩 입력에만 명사형을 사용한다.
            action = _PREDICATE.fullmatch(word) if for_similarity else None
            if action and action[1] not in excluded | _FILLER and not action[1].isnumeric():
                actions.add(action[1])
            continue
        stem = _PARTICLE.sub("", word)
        if len(stem) < 2:
            stem = word
        if len(stem) >= 2 and stem not in excluded and stem not in _FILLER:
            words.add(stem)
            # '높이'처럼 명사의 끝 음절도 조사처럼 보인다. 검수 단서는 원형도
            # 대조하되, 한 단어를 의미 비교의 독립 단서 두 개로 세지 않는다.
            if (
                not for_similarity
                and len(stem) + 1 == len(word)
                and word[-1] in "이가과와로도의에"
                and word not in _FILLER
            ):
                words.add(word)
    # 명사 단서가 충분하면 관용적인 종결 동사에 의미가 희석되지 않게 한다.
    if for_similarity and len(words) == 1:
        words.update(actions)
    return frozenset(words)


def local_clause(text: str, position: int) -> str:
    """같은 발화에 다른 프로젝트나 동음이의어가 함께 나와도 현재 절만 이용한다."""
    start = 0
    for boundary in _CLAUSE.finditer(text):
        if boundary.end() <= position:
            start = boundary.end()
        elif boundary.start() > position:
            return text[start : boundary.start()]
    return text[start:]


def allows_context(
    alias: str,
    term: str,
    text: str,
    position: int,
    *,
    scoped: bool = False,
    semantic: bool = False,
    lookup: bool = False,
    cues: frozenset[str] = frozenset(),
    keep_cues: frozenset[str] = frozenset(),
) -> bool:
    """교정은 일치하는 근거가 있어야 한다. 검색어만 짧으면 원문 대조까지 판단을 미룬다."""
    forms = {alias.casefold(), term.casefold()}
    clause = local_clause(text, position)
    if _NEGATED.search(clause):
        return False
    words = context_words(clause, alias, term) if cues or keep_cues else frozenset()
    if keep_cues.intersection(words):
        return False
    supported = scoped or semantic or bool(cues.intersection(words))
    for variants, positive, negative in _DOMAINS:
        if not forms <= variants:
            continue
        if negative.search(clause):
            return False
        return supported or lookup or bool(positive.search(clause))
    # 같은 로마자 약어 안에서 기호만 바뀌어도 뜻이 다를 수 있다.
    short_code = all(_SHORT_CODE.fullmatch(form) for form in forms)
    return supported or lookup or (not cues and not short_code)


def blocked_rewrite(original: str, candidate: str) -> bool:
    """모델이 독립적으로 바꾼 동음이의어도 반대 문맥에서는 원문으로 보류한다."""
    for variants, _, negative in _DOMAINS:
        if not negative.search(original):
            continue
        for form in variants:
            pattern = re.compile(r"(?<![\w/])" + re.escape(form) + r"(?![a-zA-Z/])", re.I)
            if not any(other in candidate.casefold() for other in variants - {form}):
                continue
            protected = [
                sum(
                    bool(negative.search(local_clause(text, m.start())))
                    for m in pattern.finditer(text)
                )
                for text in (original, candidate)
            ]
            if protected[0] > protected[1]:
                return True
    return False
