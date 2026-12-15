"""인식 오류 교정과 대화체를 다시 쓰는 변경을 구분한다."""

from __future__ import annotations

import re
import unicodedata

# 조사가 붙은 경우에만 뒷부분을 허용한다. '우리나라', '내부' 등의 일부는 세지 않는다.
_REFERENCE = re.compile(
    r"(?<!\w)(저희|우리|제가|내가|저|나|너희|본인|누가|누구|뭐|무엇|어디|언제|왜|어떻게)"
    r"(?=(?:한테|에게|께서|에서|으로|까지|부터|인가요|죠|예요|에요|[가이은는을를의에도만와과로랑])?(?!\w))"
)
# 지시 대상이 달라지는 교정은 조사나 문장부호 정리와 분리한다.
_CLASSIFIER = re.compile(
    r"(\d+(?:[.,]\d+)*)\s*(명|인|건|개|대|회|차|곳|장|권|통|조|팀|배|점|원|초|분|시간|일|주|달|개월|년|번)"
    r"(?=(?:으로|부터|까지|씩|정도|입니다|입니다만|[이에가은는을를의도만와과로])?(?!\w))"
)
# 표준 표기 안에서 실제로 발음이 짧아지거나 길어지는 활용이다.
_CONTRACTED = {
    "되어": "돼",
    "되었": "됐",
    "하여": "해",
    "하였": "했",
    "보았": "봤",
    "주었": "줬",
    "놓아": "놔",
    "놓았": "놨",
    "것이에요": "거예요",
}
_FORMS = re.compile("|".join(sorted(_CONTRACTED, key=len, reverse=True)))


def _compact(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.casefold())


def verbatim_risk(original: str, candidate: str, *, preserve_spoken_length: bool = False) -> bool:
    """원 대화에서 대상·단위·발음이 달라질 수 있으면 원음 확인을 우선한다."""
    original = unicodedata.normalize("NFC", original)
    candidate = unicodedata.normalize("NFC", candidate)
    a, b = _compact(original), _compact(candidate)
    if not a or a == b:
        return False
    if preserve_spoken_length and len(a) != len(b):
        # 한글 음절이 추가되거나 사라지는 경우다. 숫자·영문 표기 전환은 별도 규칙에 맡긴다.
        if re.sub("[가-힣]", "", a) == re.sub("[가-힣]", "", b):
            return True
    if _REFERENCE.findall(original) != _REFERENCE.findall(candidate):
        return True

    def units(text: str) -> list[tuple[str, str]]:
        return [(number.replace(",", ""), unit) for number, unit in _CLASSIFIER.findall(text)]

    if units(original) != units(candidate):
        return True

    def contract(text: str) -> str:
        return _FORMS.sub(lambda m: _CONTRACTED[m[0]], text)

    return contract(a) == contract(b)
