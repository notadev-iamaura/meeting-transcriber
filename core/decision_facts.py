"""전사 교정과 안건 검색에 같은 인물·조직·의사결정 판정 기준을 쓴다."""

from __future__ import annotations

import re

_ROLE = re.compile(
    r"(?:담당자?|책임자|소속|회사명|조직명|이름|발표자|참석자|승인자|오너|담당 부서)"
    r"(?:은|는|이|가|을|를)?[\s:：]+[가-힣A-Za-z./-]+(?:\s*(?:에서|대신)\s*[\w.-]+)?|"
    r"(?<!\w)(?:[가-힣A-Za-z./-]{1,20}?\s*)"
    r"(?:님|씨(?!에스)|매니저|팀장|실장|부장|과장|대리|대표|이사|본부장|선임|책임|박사|사원|팀|파트|"
    r"사업부|본부|지사|센터|주식회사|회사|연구소|그룹|공사|재단|위원회|대학|부서|법인|은행|병원)"
    r"(?=님|으로|에게|에서|은|는|을|를|이|가|과|와|께|의|도|로|에|입니다|\W|$)|"
    r"(?<!\w)[가-힣A-Za-z./-]{2,20}(?:이|가|은|는|에게|께서)\s*"
    r"(?=담당|진행|맡|책임|처리|검토|공유|승인|보고|확인|인계|전달|작업|작성|발표|배정)|"
    r"(?<!\w)[김이박최정강조윤장임한오서신권황안송전홍유고문손배백허남심노하곽성차주우구민]"
    r"[가-힣]{2}(?=에게|께서|씨|님|와\s|과\s|한테|에서\s|(?:은|는|이|가|에게|으로|로)\s)"
)
_HANDOFF = re.compile(
    r"(?:회사|기업|기관|회사명|소속|조직|이름|성명|담당자|부서)(?:은|는|이|가)?[\s:：]+[\w./-]+|"
    r"(?<!\w)[가-힣A-Za-z./-]{2,24}(?:에서|과|와|에|이|가)\s*(?=주관|계약|제휴|협업|협력|근무|담당|의뢰|위탁)|"
    r"(?:담당자?|책임자|발표자|소속|오너|조직|주체|승인자|배정)[^\n.,!?]{0,28}?"
    r"(?:에서|대신|말고|아니라|→|->)\s*[\w./-]+|"
    r"(?:[\w./-]{2,20})(?:에서|가\s*아니라|이\s*아니라|에서부터)\s*[\w./-]{2,20}(?:에게|로|가|이)\s*(?=담당|이관|배정|인계|맡)"
)
_ASSIGNEE = re.compile(
    r"(?<!\w)[김이박최정강조윤장임한오서신권황안송전홍유고문손배백허남심노하곽성차주우구민]"
    r"[가-힣]{2}(?=입니다|이에요|예요|이라고|라고|였습니다)|"
    r"(?:(?:담당자?|검토자|승인자|작성자|제출자|책임자|발표자|인수자|인계자|오너)[은는이가을를]?|"
    r"(?:검토|승인|작성|제출)(?:[은는이가]|(?=[:：])))"
    r"[\s:：]+(?:[\w.-]+\s+(?:아니라|말고|대신)\s+)?[\w-]+(?:\.[\w-]+)*"
)
_MODAL = re.compile(
    r"수\s*(?:도\s*)?(?:있|없)|"
    r"(?:진행|검토|개발|협의|작업|논의|처리|준비|추진|수정|테스트|확인)\s*중|"
    r"(?:제안|제의|추천|잠정|가안|최종|예정|조건부|가결|부결|합의|검토|가능성|추정|논의|"
    r"재논의|번복|미결|보류|철회|무산|유보|중지|이관|이전|담당|맡|배정|변경|연기|취소|"
    r"하기로|하겠|합시다|어떨|없던\s*(?:걸|일|것)|것\s*같|일단|아마|만약|예상|끝냈|마쳤|미루|미뤘|재확정)|"
    r"는\s*중|(?:되|하|라|다|이|으)면(?=\s|[,.])"
)
_CONDITIONAL = re.compile(
    r"만약|혹시|가정(?=하|해|했|한|할|이라|으로|\W|$)|여부|않|아니|아닙|아닌|못했|미(?:확정|승인|완료|결정|합의)|불가능|불확실|정하지|(?<!\w)안\s*(?:했|됐|할|하)|"
    r"조건부|(?:되|하|라|다|이|으)면(?=\s|[,.])|경우에|[?？]|(?:까요|나요|습니까|할지)[.\s]*$"
)
_POSSIBLE = re.compile(r"가능성|가능합니다|수\s*도?\s*있|듯합|것\s*같|아마|일지도|예상")
_PROPOSE = re.compile(r"제안|제의|합시다|읍시다|하자고|었으면|면\s*좋겠|미룹시다|어떨")
_RETRACT = re.compile(r"철회|취소|무산|번복|없던\s*(?:걸|일|것)|백지화")
_CHANGE = re.compile(r"변경|미뤘|미루기|연기|앞당|바꿨|바꾸기|조정했|재조정|전환했")
_SCHEDULE = re.compile(
    r"일정|일자|기한|날짜|미뤘|미루기|연기|앞당|[월화수목금토일]요일|"
    r"\d+\s*(?:월|일|시|주)|(?:이번|다음|지난|다다음)\s*(?:주|달|분기)|"
    r"(?<!\w)(?:금주|내주|차주|익주|오늘|내일|모레|주말|주중)(?:로|부터|까지|에|중|\W|$)"
)
_AGREE = re.compile(
    r"(?:확정|합의|결정|승인|채택)(?:을\s*했|이\s*됐|합니다|됩니다|했습니다|됐|되었|하였|함|됨|입니다|했|하기로|[.!。]|$)|"
    r"정했|정하기로|하기로\s*(?:했|합|결정|함|하였|됐)"
)
_DECISION_WORD = re.compile(r"확정|합의|결정|승인|채택|하기로|정했")
_DONE = re.compile(r"완료|끝냈|마쳤|처리했|마무리했|종료했")
_PENDING = re.compile(
    r"잠정|가안|예정|검토\s*중|논의\s*중|미정|미결|보류|유보|검토해\s*보|계획입니다"
)
_TOPIC_NOUN = re.compile(
    r"(?:취소|철회|변경|반려|보류|완료|제안|승인|결정|확정|연기|합의|신청|중단)"
    r"(?=\s*(?:정책|절차|규정|페이지|메뉴|버튼|수수료|방식|내역|사유|신청|요청|양식|기준|방법|기능|화면|알림|약관|서비스))"
)
_DISCUSSION = re.compile(r"(?:논의|검토|협의)(?:했|하였|합니다|해\s*보|하고|할\s*계획|하겠)")
_IN_PROGRESS = re.compile(r"(?:진행|준비|개발|추진|작업|처리|작성|수정|테스트|확인)\s*중")
_TOPIC_PREFIX = re.compile(r"^([\w /.+-]{2,60}?)(?:은|는|이|가)\s+(.+)$")


def _predicate(text: str) -> str:
    """안건명 속 동작 명사가 뒤에 명시한 현재 상태를 덮어쓰지 않게 한다."""
    text = _TOPIC_NOUN.sub("", text.strip())
    match = _TOPIC_PREFIX.match(text)
    if not match:
        return text
    title, body = match.groups()
    # 조건과 불확실성은 위치와 무관하게 보존한다.
    if _CONDITIONAL.search(title) or re.search(r"잠정|조건부|가능성|미정|가안|예정", title):
        return text
    events = (_AGREE, _DONE, _IN_PROGRESS, _DISCUSSION, _PENDING, _RETRACT, _CHANGE, _PROPOSE)
    if any(p.search(body) for p in events):
        return body
    return text


def protected_facts(text: str) -> tuple[tuple[str, ...], ...]:
    """표기나 공백 차이만 허용하고 역할과 상태의 순서를 보존한다."""
    return tuple(
        tuple(re.sub(r"\s+", "", m[0]).rstrip(".").casefold() for m in pattern.finditer(text))
        for pattern in (_ROLE, _MODAL, _HANDOFF, _ASSIGNEE)
    )


def decision_stage(text: str) -> str:
    """불확실한 표현에 우선권을 주고 서술된 사건만 분류한다."""
    sentence = text
    text = _predicate(text)
    if _CONDITIONAL.search(text):
        if re.search(r"(?:검토|논의)\s*중", text):
            return "검토 중"
        return (
            "미결"
            if re.search(
                r"미정|미확정|미결|미승인|미완료|미합의|정하지|(?:결정|확정|합의|승인)(?:되|하)지",
                text,
            )
            else ""
        )
    if _POSSIBLE.search(text):
        return "가능성"
    if _PROPOSE.search(text):
        return "신규 제안"
    if re.search(r"잠정|가안", text):
        return "잠정 합의" if _DECISION_WORD.search(text) else "잠정"
    if re.search(r"재논의|다시\s*(?:논의|검토)|재검토", text):
        return "재논의"
    if _DISCUSSION.search(text) and not _AGREE.search(text) and not _DONE.search(text):
        return "검토 중"
    if re.search(r"보류|유보|중단", text):
        return "보류"
    if _PENDING.search(text):
        return "검토 중" if re.search(r"검토|논의", text) else "미결"
    if _RETRACT.search(text):
        return "결정 철회"
    if re.search(r"재확정|다시\s*(?:합의|확정|결정)", text):
        return "재확정"
    if _CHANGE.search(text):
        # '출시 일정은 변경했습니다'의 일정 단서는 주제부에도 있다.
        return "일정 변경" if _SCHEDULE.search(sentence) else "결정 변경"
    if _DONE.search(text):
        return "완료"
    if _IN_PROGRESS.search(text):
        return "진행 중"
    if re.search(r"검토합니다|검토하고|검토하기|검토하겠", text):
        return "검토 중"
    if _AGREE.search(text):
        return "최종 확정"
    if re.search(r"하겠습니다|할게요|맡겠|담당합니다", text):
        return "후속 업무"
    return ""


def uncertain_decision(text: str) -> bool:
    """추측이나 조건에 포함된 결정을 확정으로 읽지 않게 한다."""
    text = _predicate(text)
    return bool(
        (
            _DECISION_WORD.search(text)
            or _CHANGE.search(text)
            or _RETRACT.search(text)
            or _DONE.search(text)
        )
        and any(p.search(text) for p in (_CONDITIONAL, _PENDING, _POSSIBLE, _PROPOSE))
    )
