#!/usr/bin/env python3
"""서울·경기 청약 공고 수집기.

표준 라이브러리만 사용한다(PDF 텍스트 추출만 선택적 pypdf, 없으면
첨부 PDF를 건너뛴다). 소스별로 파서를 분리했고, 한 소스가 실패해도
나머지는 계속 수집한다. 결과는 data/notices.json 과
data/history/YYYY-MM-DD.json (KST) 에 저장하고, 정적 index.html 을 생성한다.

수집 대상 (서울·경기만, 인천 iH 제외):
  - LH청약플러스 임대 공고 목록 (mi=1026), 분양 공고 목록 (mi=1027)
    지역이 '전국'이어도 제목상 서울·경기 공고면 포함한다.
  - GH 경기주택도시공사 분양/임대 공고 게시판 (gh.or.kr, 분류=주택)
    상세 페이지 본문에서 접수기간 마감일을 뽑는다.
    ※ GH주택청약·임대센터(apply.gh.or.kr) 공고 목록은 직접 접근 시
      404/타임아웃이라, 같은 공고가 올라오는 공사 게시판을 쓴다.
  - SH인터넷청약 유형별 공고 목록 (i-sh.co.kr/app) +
    SH 공고및공지 게시판(모집공고만)에서 마감일을 보완한다.
  - 청약홈 APT 분양 공고 (applyhome.co.kr) — 공급지역=서울/경기로
    나눠 조회하고 페이지를 넘기며 마감 전 공고를 모은다.
  - 마이홈포털 — 공공데이터포털 API(국토교통부_마이홈포털 공공주택
    모집공고 조회 서비스)로 수집한다. 인증키는 환경변수
    MYHOME_API_KEY(GitHub Secret)로만 받고 코드에 넣지 않는다.
    키가 없으면 실패로 기록하고 건너뛴다.
  - HUG 안심전세포털 든든전세주택 — 공지사항의 입주자모집공고
    사전안내에서 회차·접수기간·지역별 호수를, 모집공고 페이지의
    공고문 PDF와 주택 목록 조회에서 주택유형·보증금 범위를 읽어
    서울·경기 물량을 공고 1건으로 만든다. 빌라·오피스텔 전용
    제외 필터는 다른 소스와 동일하게 적용한다(아파트가 섞인
    회차만 유지, 아파트 없는 회차는 제외).
  - 청약홈 APT 잔여세대(무순위·임의공급·불법행위 재공급)도
    같은 청약홈 소스에서 함께 수집한다.
"""
from __future__ import annotations

import hashlib
import html as html_lib
import http.client
import io
import json
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from xml.etree import ElementTree
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
KST = timezone(timedelta(hours=9))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
TIMEOUT = 25
TODAY = datetime.now(KST).date()


def fetch(url: str, referer: str | None = None, timeout: int = TIMEOUT,
          retries: int = 1) -> str:
    """일시적 연결 끊김/타임아웃이면 한 번 재시도한다."""
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ko-KR,ko;q=0.9",
    }
    if referer:
        headers["Referer"] = referer
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                charset = resp.headers.get_content_charset() or "utf-8"
            try:
                return raw.decode(charset)
            except (UnicodeDecodeError, LookupError):
                return raw.decode("utf-8", errors="ignore")
        except (http.client.RemoteDisconnected, http.client.IncompleteRead,
                TimeoutError,
                urllib.error.URLError) as e:
            last_exc = e
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
    raise last_exc  # type: ignore[misc]


def fetch_post(url: str, data: dict, referer: str = "",
               encoding: str = "utf-8", timeout: int = TIMEOUT) -> str:
    """폼 POST 조회(HUG 주택 목록 등). 재시도 없이 한 번만 보낸다."""
    body = urllib.parse.urlencode(data).encode()
    headers = {"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9",
               "Content-Type": "application/x-www-form-urlencoded"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode(encoding, errors="ignore")


def clean(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", " ", fragment)
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def page_text(page: str) -> str:
    page = re.sub(r"<script.*?</script>", " ", page, flags=re.S | re.I)
    page = re.sub(r"<style.*?</style>", " ", page, flags=re.S | re.I)
    return clean(page)


def table_rows(page: str) -> list[tuple[str, list[str]]]:
    """(행 HTML, 셀 텍스트 목록) 목록을 돌려준다."""
    rows = []
    # 행 태그 속성(data-hmno 등)도 쓸 수 있게 여는 태그까지 포함한다.
    for row_html in re.findall(r"(<tr[^>]*>.*?</tr>)", page, re.S | re.I):
        cells = [clean(c) for c in
                 re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, re.S | re.I)]
        if cells:
            rows.append((row_html, cells))
    return rows


def norm_date(s: str) -> str:
    """2026.12.14 / 26.12.14 / 2026-12-14 -> 2026-12-14. 실패하면 원본."""
    s = (s or "").strip()
    m = re.match(r"(\d{4})(\d{2})(\d{2})$", s)  # YYYYMMDD (API 응답)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = re.match(r"(\d{2,4})[.\-/](\d{1,2})[.\-/](\d{1,2})", s)
    if not m:
        return s
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if y < 100:
        y += 2000
    return f"{y:04d}-{mo:02d}-{d:02d}"


def parse_date(s: str) -> date | None:
    s = norm_date(s)
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


# 본문에서 접수 마감일을 뽑기 위한 패턴들.
# 예: 접수기간 : `26.12.21.(월) ~ 12.24.(목) 10:00~16:00
#     인터넷 청약접수 : 2026.12.14.(월) 10시 ~ 2026.12.16.(수) 17시
#     접수기간 ○ 1순위 : 26.12.09. ○ 2,3순위 : 26.12.10. ~ 26.12.11.
_DEADLINE_KEYWORDS = ("접수기간", "청약접수", "신청기간", "모집기간",
                      "접수일정", "청약기간", "신청일정")
_DATE_RE = re.compile(
    r"(?:(\d{4}|\d{2})\s*[.\-/년]\s*)?(\d{1,2})\s*[.\-/월]\s*(\d{1,2})\s*일?")


def extract_period(text: str, posted: date | None = None) -> tuple[str, str]:
    """상세 본문에서 접수기간 (시작일, 마감일)을 찾는다. 못 찾으면 ('', '').

    순위별로 날짜가 나뉜 공고(예: 1순위 12.21, 일반공급 12.23)는
    가장 이른 날이 시작일, 가장 늦은 날이 마감일이다.
    """
    for kw in _DEADLINE_KEYWORDS:
        start = 0
        while True:
            i = text.find(kw, start)
            if i < 0:
                break
            segment = text[i:i + 220]
            # 다음 항목(□, ■, 당첨자발표 등)이 나오면 거기서 끊는다.
            # 신청자격 문구의 출생일 기준(예: 1961.11.24 이전 출생)을
            # 접수일로 오인하지 않게 신청자격·임대기간에서도 끊는다.
            cut = re.search(
                r"[□■]|당첨자\s*발표|서류\s*제출|계약\s*체결|신청자격|임대기간",
                segment[10:])
            if cut:
                segment = segment[:10 + cut.start()]
            dates = []
            year = (posted.year if posted else TODAY.year)
            for m in _DATE_RE.finditer(segment):
                y_s, mo, d = m.group(1), int(m.group(2)), int(m.group(3))
                if not (1 <= mo <= 12 and 1 <= d <= 31):
                    continue
                if y_s:
                    y = int(y_s)
                    if y < 100:
                        y += 2000
                    year = y
                else:
                    y = year
                    # 12월 공고의 1월 마감처럼 해가 넘어가는 경우
                    if posted and mo < posted.month - 6:
                        y += 1
                try:
                    found = date(y, mo, d)
                except ValueError:
                    continue
                # 게시일과 너무 동떨어진 날짜(출생일 기준, 9999.01.01 등)는
                # 접수기간이 아니다.
                if posted and not (posted - timedelta(days=62) <= found
                                   <= posted + timedelta(days=550)):
                    continue
                dates.append(found)
            if dates:
                return min(dates).isoformat(), max(dates).isoformat()
            start = i + len(kw)
    return "", ""


def extract_deadline(text: str, posted: date | None = None) -> str:
    """상세 본문에서 접수 마감일(YYYY-MM-DD)을 찾는다. 못 찾으면 ''."""
    return extract_period(text, posted)[1]


def notice(org, kind, title, region, posted, deadline, status, link,
           start=""):
    s, p, d = parse_date(start), parse_date(posted), parse_date(deadline)
    if not s or (d and s > d) or (p and s < p - timedelta(days=14)):
        start = ""  # 날짜가 아니거나 게시일·마감일과 안 맞으면 버린다
    return {
        "기관": org, "유형": kind, "공고명": title, "지역": region,
        "게시일": norm_date(posted), "접수시작일": norm_date(start),
        "마감일": norm_date(deadline),
        "상태": status, "링크": link,
        # 평형: 주택형 이름과 전용면적을 구분한 요약 (예: "51형(전용 51.37㎡)")
        # 가격: 분양가 또는 임대보증금·월임대료 요약 (범위면 범위)
        # 상세: 주택형별 [{주택형, 전용면적, 가격}] — 아코디언 표시용
        "평형": "", "가격": "", "상세": [],
    }


# ------------------------------------------------------- 평형·가격 추출
def _won(v) -> int | None:
    """'386,720,000' / '3억 8,672만원' / 40534(만원 단위 아님) -> 원 단위 int."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v) if v > 0 else None
    s = str(v).replace(",", "").strip()
    if re.fullmatch(r"\d+원", s):
        s = s[:-1]
    if not s or "확인" in s or s in ("-", "0"):
        return None
    m = re.match(r"(?:(\d+(?:\.\d+)?)억)?\s*(?:(\d+(?:\.\d+)?)만)?원?$", s)
    if m and (m.group(1) or m.group(2)):
        total = float(m.group(1) or 0) * 100_000_000 \
            + float(m.group(2) or 0) * 10_000
        return int(total) or None
    if re.fullmatch(r"\d+", s):
        return int(s) or None
    return None


def fmt_won(w: int | None) -> str:
    if not w:
        return ""
    if w >= 100_000_000:
        eok, rest = divmod(w, 100_000_000)
        man = rest // 10_000
        return f"{eok}억 {man:,}만원" if man else f"{eok}억원"
    if w >= 10_000:
        return f"{w // 10_000:,}만원"
    return f"{w:,}원"


def _range_won(values: list[int]) -> str:
    vals = sorted({v for v in values if v})
    if not vals:
        return ""
    if len(vals) == 1 or fmt_won(vals[0]) == fmt_won(vals[-1]):
        return fmt_won(vals[0])
    return f"{fmt_won(vals[0])}~{fmt_won(vals[-1])}"


def summarize_units(n: dict, units: list[dict]) -> None:
    """주택형별 상세 목록으로 평형·가격 요약을 채운다."""
    seen, uniq = set(), []
    for u in units:
        # 상식 검산: 보증금이 월세 6개월치도 안 되면 전환표의
        # 절감액 같은 다른 숫자를 잘못 집은 것이다(SH 장기전세
        # "보증금 104만원~126만원 · 월 102만원" 오류). 틀린 가격을
        # 내보내느니 비운다.
        price = u.get("가격", "")
        dep_m = re.search(r"보증금\s*([\d억,\s만원~]+?)(?:·|$)", price)
        rent_m = re.search(r"월\s*([\d억,\s만원~]+)$", price)
        if dep_m and rent_m:
            deps = [_won(x) for x in re.findall(
                r"\d+억\s*[\d,]*만원|\d+억원|[\d,]+만원", dep_m.group(1))]
            rents = [_won(x) for x in re.findall(
                r"\d+억\s*[\d,]*만원|\d+억원|[\d,]+만원", rent_m.group(1))]
            deps = [d for d in deps if d]
            rents = [r for r in rents if r]
            if deps and rents and max(deps) < min(rents) * 6:
                u = {**u, "가격": ""}
        key = (u.get("주택형", ""), u.get("전용면적", ""), u.get("가격", ""))
        if key in seen or not any(key):
            continue
        seen.add(key)
        uniq.append(u)
    if not uniq:
        return
    n["상세"] = uniq[:20]
    parts = []
    for u in uniq:
        label = u.get("주택형", "")
        area = u.get("전용면적", "")
        if label and area and area not in label:
            parts.append(f"{label}(전용 {area}㎡)")
        elif label:
            parts.append(label)
        elif area:
            parts.append(f"전용 {area}㎡")
    n["평형"] = ", ".join(dict.fromkeys(parts))
    prices = [u["가격"] for u in uniq if u.get("가격")]
    n["가격"] = " / ".join(dict.fromkeys(prices))


def _tables(page: str) -> list[list[list[str]]]:
    out = []
    for t in re.findall(r"<table[^>]*>(.*?)</table>", page, re.S | re.I):
        rows = []
        for r in re.findall(r"<tr[^>]*>(.*?)</tr>", t, re.S | re.I):
            cells = [clean(c) for c in
                     re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", r, re.S | re.I)]
            if cells:
                rows.append(cells)
        if rows:
            out.append(rows)
    return out


def _infer_sale_won(w: int | None, area: float | None) -> int | None:
    """단위 표기가 믿을 수 없는 분양가 숫자를 원 단위로 환산한다.

    같은 분양가라도 소스마다 원(502,000,000)·천원(502,000)·
    만원(50,200)으로 적히고, LH 표는 "(원)"이라 적어 놓고 천원
    값을 넣기도 한다. 전용면적당 가격(㎡당 대략 200만~4,000만원)이
    상식 범위에 드는 배율을 고른다. 면적을 모르면 크기만으로
    가른다(1천만 이상 원, 20만 이상 천원, 그 미만 만원).
    """
    if not w:
        return None
    if not area or area <= 0:
        if w >= 10_000_000:
            return w
        return w * 1_000 if w >= 200_000 else w * 10_000
    import math
    # 서울 고가 분양은 ㎡당 3,000만~4,000만원까지 간다(영등포자이
    # 59형 18억 3,400만원 = ㎡당 약 3,100만원). 중심을 900만원에
    # 두면 만원 값을 천원으로 오판해 1/10로 표시하므로 중심을
    # 1,400만원으로 올리고, ㎡당 400만원 미만(신축 분양가로는
    # 불가능한 수준)인 배율에는 큰 벌점을 준다.
    center = math.log(14_000_000)

    def score(m):
        per = w * m / area
        s = abs(math.log(per) - center)
        if per < 4_000_000 or per > 60_000_000:
            s += 2
        return s

    return w * min((1, 1_000, 10_000), key=score)


_PRICE_COLS = ("평균분양가격", "분양가격", "공급금액", "분양가")
_DEPOSIT_COLS = ("임대보증금", "전세보증금", "보증금")
_RENT_COLS = ("월임대료", "월세")


def units_from_tables(page: str) -> list[dict]:
    """주택형/전용면적/가격 열이 있는 표에서 주택형별 상세를 뽑는다."""
    units = []
    for rows in _tables(page):
        header = None
        for i, cells in enumerate(rows):
            joined = " ".join(cells)
            if "주택형" in joined and ("전용면적" in joined
                                       or any(k in joined for k in _PRICE_COLS)):
                header = (i, cells)
                break
        if not header:
            continue
        hi, cols = header

        def col(*names):
            for j, c in enumerate(cols):
                if any(name in c for name in names):
                    return j
            return None

        c_ty = col("주택형")
        c_area = col("전용면적")
        c_price = col(*_PRICE_COLS)
        c_dep = col(*_DEPOSIT_COLS)
        c_rent = col(*_RENT_COLS)
        for cells in rows[hi + 1:]:
            if len(cells) <= max(x for x in (c_ty, c_area, c_price, c_dep,
                                             c_rent) if x is not None):
                continue
            ty = cells[c_ty].strip() if c_ty is not None else ""
            if not ty or ty in ("주택형", "계", "합계") or "조회된" in ty:
                continue
            # 59.6300A -> 59형, 74형 -> 74형
            m = re.match(r"(\d{2,3})(?:\.\d+)?([A-Za-z]*)형?$", ty)
            label = f"{int(m.group(1))}{m.group(2)}형" if m else ty
            area = ""
            if c_area is not None:
                am = re.search(r"\d+(?:\.\d+)?", cells[c_area])
                if am:
                    area = am.group(0)
            if not area and m:
                area = str(int(m.group(1)))
            price = ""
            if c_price is not None:
                cell = cells[c_price]
                w = _won(cell)
                # "5억 801만원"처럼 단위가 붙은 값은 이미 원 단위.
                # 숫자만 있으면 원/천원/만원 중 무엇인지 면적으로 판정
                # (청약홈 공급금액은 만원, LH 평균분양가격은 천원인 경우)
                if w and not re.search(r"[억만]", cell):
                    try:
                        w = _infer_sale_won(w, float(area) if area else None)
                    except ValueError:
                        w = _infer_sale_won(w, None)
                price = f"분양가 {fmt_won(w)}" if w else ""
            else:
                dep = _won(cells[c_dep]) if c_dep is not None else None
                rent = _won(cells[c_rent]) if c_rent is not None else None
                bits = []
                if dep:
                    bits.append(f"보증금 {fmt_won(dep)}")
                if rent:
                    bits.append(f"월 {fmt_won(rent)}")
                price = " · ".join(bits)
            units.append({"주택형": label, "전용면적": area, "가격": price})
    return units


def detail_from_text(n: dict, text: str, extra: str = "") -> None:
    """상세 본문·제목·첨부파일명에서 평형·가격을 최대한 뽑는다."""
    if n.get("상세"):
        return
    units = []
    # 주택형 이름 (34형, 59A형 등) — 제목/첨부파일명/본문 앞부분
    tys = []
    for src in (n["공고명"], extra, text):
        for m in re.finditer(r"(\d{2,3})([A-Za-z]?)형(?![가-힣])", src):
            label = f"{int(m.group(1))}{m.group(2)}형"
            if label not in tys:
                tys.append(label)
    # 전용면적 수치/범위
    areas = []
    for m in re.finditer(r"전용\s*면적[^0-9]{0,12}(\d+(?:\.\d+)?)"
                         r"(?:\s*[~∼～-]\s*(\d+(?:\.\d+)?))?\s*㎡", text):
        areas.append(m.group(1))
        if m.group(2):
            areas.append(m.group(2))
    # 가격: 보증금/월임대료/분양가 뒤 금액
    def amount_after(*keywords):
        for kw in keywords:
            for m in re.finditer(re.escape(kw), text):
                seg = text[m.end():m.end() + 60]
                am = re.search(r"([\d,]+(?:\.\d+)?\s*억\s*[\d,]*\s*만?원?"
                               r"|[\d,]+\s*만원|[\d,]{6,}\s*원)", seg)
                if am:
                    w = _won(am.group(1).replace(" ", ""))
                    if w:
                        return w
        return None

    dep = amount_after("임대보증금", "전세보증금", "보증금")
    rent = amount_after("월임대료", "월 임대료", "월세")
    sale = amount_after("분양가격", "분양가", "공급금액")
    price = ""
    if sale:
        price = f"분양가 {fmt_won(sale)}"
    else:
        bits = []
        if dep:
            bits.append(f"보증금 {fmt_won(dep)}")
        if rent:
            bits.append(f"월 {fmt_won(rent)}")
        price = " · ".join(bits)
    if tys:
        for label in tys[:10]:
            units.append({"주택형": label, "전용면적": "", "가격": price})
    elif areas:
        lo, hi = min(map(float, areas)), max(map(float, areas))
        area = f"{lo:g}" if lo == hi else f"{lo:g}~{hi:g}"
        units.append({"주택형": "", "전용면적": area, "가격": price})
    elif price:
        units.append({"주택형": "", "전용면적": "", "가격": price})
    summarize_units(n, units)



def fetch_details(jobs: list[tuple[str, str, str]]) -> list[tuple]:
    """(링크, referer, 게시일) -> (접수시작일, 마감일, 본문, 상세, 첨부)."""
    def one(job):
        link, referer, posted = job
        try:
            detail = fetch(link, referer=referer)
            text = page_text(detail)
            start, deadline = extract_period(text, parse_date(posted))
            return (start, deadline, text,
                    units_from_tables(detail),
                    attachments_from_page(detail, link))
        except Exception as e:
            print(f"[경고] 상세 실패 {link[:60]}: {e}", file=sys.stderr)
            return "", "", "", [], []
    if not jobs:
        return []
    with ThreadPoolExecutor(max_workers=6) as ex:
        return list(ex.map(one, jobs))


def fetch_deadlines(jobs: list[tuple[str, str, str]]) -> list[str]:
    return [d for _, d, _, _, _ in fetch_details(jobs)]


def _set_period(n: dict, start: str, deadline: str) -> None:
    """비어 있는 접수시작일·마감일을 채운다. 시작>마감이면 시작일은 버린다."""
    if deadline and not n.get("마감일") and parse_date(deadline):
        n["마감일"] = norm_date(deadline)
    s, d = parse_date(start), parse_date(n.get("마감일", ""))
    posted = parse_date(n.get("게시일", ""))
    # 접수 시작이 게시일보다 한참 앞이면 본문 오기·다른 날짜로 본다.
    # (예: GH 남양주 장기전세 본문 "`26.11.14 ~ 12.17", 게시 12-04)
    if s and posted and s < posted - timedelta(days=14):
        s = None
    if s and not n.get("접수시작일") and (d is None or s <= d):
        n["접수시작일"] = s.isoformat()



# ------------------------------------------------------- 첨부 공고문 파싱
# 평형·가격이 상세 화면에 없는 공고(GH·SH·LH 매입임대 등)는 첨부
# 공고문(pdf/hwpx/hwp)과 공급주택목록(xlsx)을 내려받아 표·패턴으로
# 읽는다. 특정 공고 값을 하드코딩하지 않는 범용 파서이며, 확신 없는
# 값은 채우지 않는다. 같은 파일을 매시간 다시 받지 않도록 결과를
# data/attach_cache.json 에 캐시해 커밋한다.
ATTACH_EXTS = (".pdf", ".hwpx", ".hwp", ".xlsx")
ATTACH_MAX_BYTES = 8 * 1024 * 1024
ATTACH_MAX_FILES = 60          # 한 번 실행에서 처리하는 파일 상한(캐시 포함)
ATTACH_CACHE_PATH = ROOT / "data" / "attach_cache.json"
ATTACH_PARSER_VERSION = 9  # 파서 규칙이 바뀌면 올려 캐시를 새로 받는다
_ATTACH_SKIP = ("신청서", "동의서", "서식", "위임장", "개인정보", "qna",
                "유의사항", "포스터", "평면도", "확인서", "사업계획서",
                "제출서류", "양식", "사진")


def attachments_from_page(page: str, base_url: str) -> list[dict]:
    """상세 페이지 HTML에서 첨부파일 (파일명, 다운로드 URL) 목록을 뽑는다.

    기관별 다운로드 방식:
      - GH: ?mode=download&articleNo=..&attachNo=.. 직접 링크
      - LH: javascript:fileDownLoad('파일id') -> /lhapply/lhFile.do?fileid=
      - SH: initParam.downList JSON -> /app/com/file/innoFD.do?brdId=..
      - 그 외: .pdf/.hwpx/.hwp/.xlsx 로 끝나는 직접 링크
    """
    found: dict[str, str] = {}

    def add(name: str, url: str) -> None:
        name = re.sub(r"\s+", " ", name).strip()
        if url and name.lower().endswith(ATTACH_EXTS):
            found.setdefault(url, name)

    for href, inner in re.findall(r'<a[^>]+href="([^"]*)"[^>]*>(.*?)</a>',
                                  page, re.S | re.I):
        text = clean(inner)
        href_u = html_lib.unescape(href)
        if "getAtchmnfl.do" in href_u:
            # 청약홈 모집공고문 보기 링크(파일명 없이 PDF 다운로드)
            add("모집공고문.pdf", urllib.parse.urljoin(base_url, href_u))
            continue
        m = re.search(r"([^\s]+\.(?:pdf|hwpx|hwp|xlsx))", text, re.I)
        if not m:
            continue
        name = m.group(1)
        href = html_lib.unescape(href)
        lh = re.search(r"fileDownLoad\('(\d+)'\)", href)
        if lh:
            add(name, "https://apply.lh.or.kr/lhapply/lhFile.do"
                      f"?fileid={lh.group(1)}")
        elif "mode=download" in href or href.lower().split("?")[0] \
                .endswith(ATTACH_EXTS):
            add(name, urllib.parse.urljoin(base_url, href))
    m = re.search(r"initParam\.downList\s*=\s*(\[.*?\]);", page, re.S)
    if m:
        try:
            for item in json.loads(m.group(1)):
                name = item.get("oriFileNm", "")
                q = urllib.parse.urlencode({
                    "brdId": item.get("brdId", ""), "seq": item.get("seq", ""),
                    "fileTp": item.get("fileTp", "A"),
                    "fileSeq": item.get("fileSeq", "")})
                add(name, f"https://www.i-sh.co.kr/app/com/file/innoFD.do?{q}")
        except (ValueError, AttributeError):
            pass
    return [{"파일명": name, "url": url} for url, name in found.items()]


def choose_attachments(attach: list[dict]) -> list[dict]:
    """공고문 1개 + 공급주택목록 1개까지 고른다. 서식류는 제외한다."""
    def ext_rank(a):
        return {".pdf": 0, ".hwpx": 1, ".hwp": 2, ".xlsx": 3}[
            os.path.splitext(a["파일명"].lower())[1]]

    docs, lists = [], []
    for a in attach:
        name = a["파일명"].lower()
        if any(k in name for k in _ATTACH_SKIP):
            continue
        if "주택목록" in name or "주택내역" in name or "공급주택" in name:
            lists.append(a)
        elif name.endswith((".pdf", ".hwpx", ".hwp")):
            docs.append(a)
    docs.sort(key=lambda a: (
        0 if ("공고문" in a["파일명"] or "모집공고" in a["파일명"]) else 1,
        ext_rank(a)))
    chosen = docs[:1] + sorted(lists, key=ext_rank)[:1]
    return chosen


def fetch_bytes(url: str, referer: str = "") -> bytes:
    headers = {"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = resp.read(ATTACH_MAX_BYTES + 1)
    if len(data) > ATTACH_MAX_BYTES:
        raise ValueError(f"첨부파일이 {ATTACH_MAX_BYTES // 1024 // 1024}MB 초과")
    return data


def _pdf_text(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        raise ValueError("pypdf 미설치라 PDF를 읽지 못함") from None
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((p.extract_text() or "") for p in reader.pages[:80])


def _hwpx_text(data: bytes) -> str:
    """HWPX(zip+xml): 문단·표 셀 경계를 살려 본문 텍스트를 뽑는다."""
    out = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        sections = sorted(n for n in z.namelist()
                          if re.match(r"Contents/section\d+\.xml$", n))
        if not sections:
            raise ValueError("HWPX 본문(section.xml)이 없음")
        for name in sections:
            xml = z.read(name).decode("utf-8", errors="ignore")
            for m in re.finditer(r"<hp:t[^>]*>([^<]*)</hp:t>|</hp:tc>|</hp:p>",
                                 xml):
                if m.group(1) is not None:
                    out.append(html_lib.unescape(m.group(1)))
                elif m.group(0) == "</hp:tc>":
                    out.append(" | ")
                else:
                    out.append("\n")
    return "".join(out)


class _OleFile:
    """HWP(구형 바이너리)용 최소 OLE 복합파일 리더 (표준 라이브러리만)."""

    def __init__(self, data: bytes):
        if data[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
            raise ValueError("OLE 복합파일이 아님")
        self.data = data
        self.sector = 1 << struct.unpack_from("<H", data, 30)[0]
        self.mini_sector = 1 << struct.unpack_from("<H", data, 32)[0]
        self.mini_cutoff = struct.unpack_from("<I", data, 56)[0]
        difat = [struct.unpack_from("<I", data, 76 + 4 * i)[0]
                 for i in range(109)]
        # 추가 DIFAT 섹터 체인
        nxt = struct.unpack_from("<I", data, 68)[0]
        seen = set()
        while nxt < 0xFFFFFFFA and nxt not in seen:
            seen.add(nxt)
            sec = self._sector(nxt)
            difat += [struct.unpack_from("<I", sec, 4 * i)[0]
                      for i in range(self.sector // 4 - 1)]
            nxt = struct.unpack_from("<I", sec, self.sector - 4)[0]
        self.fat = []
        for sid in difat:
            if sid < 0xFFFFFFFA:
                sec = self._sector(sid)
                self.fat += [struct.unpack_from("<I", sec, 4 * i)[0]
                             for i in range(self.sector // 4)]
        first_dir = struct.unpack_from("<I", data, 48)[0]
        dir_bytes = self._chain(first_dir)
        entries = []
        for off in range(0, len(dir_bytes) - 127, 128):
            e = dir_bytes[off:off + 128]
            name_len = struct.unpack_from("<H", e, 64)[0]
            if name_len < 2:
                entries.append(None)
                continue
            entries.append({
                "name": e[:name_len - 2].decode("utf-16le", errors="ignore"),
                "type": e[66],
                "left": struct.unpack_from("<I", e, 68)[0],
                "right": struct.unpack_from("<I", e, 72)[0],
                "child": struct.unpack_from("<I", e, 76)[0],
                "start": struct.unpack_from("<I", e, 116)[0],
                "size": struct.unpack_from("<Q", e, 120)[0],
            })
        self.streams: dict[str, dict] = {}
        root = next((e for e in entries if e and e["type"] == 5), None)
        self._mini_stream = self._chain(root["start"])[:root["size"]] \
            if root else b""
        first_mini_fat = struct.unpack_from("<I", data, 60)[0]
        mini_fat_bytes = self._chain(first_mini_fat) \
            if first_mini_fat < 0xFFFFFFFA else b""
        self.mini_fat = [struct.unpack_from("<I", mini_fat_bytes, 4 * i)[0]
                         for i in range(len(mini_fat_bytes) // 4)]

        def walk(idx: int, prefix: str) -> None:
            if idx >= len(entries) or entries[idx] is None:
                return
            e = entries[idx]
            walk(e["left"], prefix)
            path = f"{prefix}/{e['name']}" if prefix else e["name"]
            if e["type"] == 2:
                self.streams[path] = e
            if e["child"] < 0xFFFFFFFA:
                walk(e["child"], path if e["type"] == 1 else prefix)
            walk(e["right"], prefix)

        if root and root["child"] < 0xFFFFFFFA:
            walk(root["child"], "")

    def _sector(self, sid: int) -> bytes:
        off = 512 + sid * self.sector
        return self.data[off:off + self.sector]

    def _chain(self, start: int) -> bytes:
        out, sid, seen = [], start, set()
        while sid < 0xFFFFFFFA and sid not in seen and sid < len(self.fat):
            seen.add(sid)
            out.append(self._sector(sid))
            sid = self.fat[sid]
        return b"".join(out)

    def read(self, path: str) -> bytes:
        e = self.streams[path]
        if e["size"] < self.mini_cutoff:
            out, sid, seen = [], e["start"], set()
            while sid < 0xFFFFFFFA and sid not in seen \
                    and sid < len(self.mini_fat):
                seen.add(sid)
                off = sid * self.mini_sector
                out.append(self._mini_stream[off:off + self.mini_sector])
                sid = self.mini_fat[sid]
            return b"".join(out)[:e["size"]]
        return self._chain(e["start"])[:e["size"]]


def _hwp_text(data: bytes) -> str:
    """HWP 5.0 본문(BodyText) 문단 텍스트를 뽑는다.

    배포용 문서는 본문이 ViewText에 암호화돼 있어 읽을 수 없다.
    그 경우 이유를 올려 캐시에 기록하고 공고문 확인 필요로 남긴다.
    """
    ole = _OleFile(data)
    header = ole.read("FileHeader")
    flags = struct.unpack_from("<I", header, 36)[0]
    if flags & 0b100:
        raise ValueError("배포용 HWP(ViewText 암호화)라 본문 추출 불가")
    if flags & 0b010:
        raise ValueError("암호화된 HWP라 본문 추출 불가")
    compressed = bool(flags & 0b001)
    out = []
    for path in sorted(p for p in ole.streams
                       if re.match(r"BodyText/Section\d+$", p)):
        raw = ole.read(path)
        if compressed:
            raw = zlib.decompress(raw, -15)
        pos = 0
        while pos + 4 <= len(raw):
            head = struct.unpack_from("<I", raw, pos)[0]
            pos += 4
            tag, size = head & 0x3FF, head >> 20
            if size == 0xFFF:
                size = struct.unpack_from("<I", raw, pos)[0]
                pos += 4
            record = raw[pos:pos + size]
            pos += size
            if tag == 67:  # HWPTAG_PARA_TEXT
                text = record.decode("utf-16le", errors="ignore")
                text = re.sub(r"[\x00-\x08\x0b-\x1f]", "", text)
                out.append(text.strip())
    text = "\n".join(t for t in out if t)
    if len(text) < 200:
        raise ValueError("HWP 본문 텍스트가 비어 있음")
    return text


def _xlsx_units(data: bytes) -> list[dict]:
    """공급주택목록 xlsx에서 전용면적·임대조건 범위를 집계한다.

    주소 등 개별 주택 정보는 저장하지 않고 범위만 만든다.
    """
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ElementTree.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.findall(f"{ns}si"):
                shared.append("".join(t.text or ""
                                      for t in si.iter(f"{ns}t")))
        sheet_name = next((n for n in z.namelist()
                           if re.match(r"xl/worksheets/sheet\d+\.xml$", n)),
                          None)
        if not sheet_name:
            raise ValueError("xlsx 시트가 없음")
        sheet = ElementTree.fromstring(z.read(sheet_name))

    def col_idx(ref: str) -> int:
        idx = 0
        for ch in re.match(r"[A-Z]+", ref).group(0):
            idx = idx * 26 + ord(ch) - 64
        return idx - 1

    rows = []
    for row in sheet.iter(f"{ns}row"):
        cells: dict[int, str] = {}
        for c in row.findall(f"{ns}c"):
            v = c.find(f"{ns}v")
            if v is None or v.text is None:
                continue
            cells[col_idx(c.get("r", "A1"))] = \
                shared[int(v.text)] if c.get("t") == "s" else v.text
        if cells:
            rows.append(cells)
    header = None
    for i, cells in enumerate(rows):
        joined = " ".join(cells.values()).replace("\n", "").replace(" ", "")
        if "전용" in joined and ("임대보증금" in joined
                                 or "분양가격" in joined
                                 or "공급금액" in joined):
            header = (i, cells)
            break
    if not header:
        raise ValueError("xlsx에서 전용면적·가격 열을 찾지 못함")
    hi, cols = header

    def find_col(*names, after=-1):
        for j in sorted(cols):
            if j > after and any(n in cols[j].replace("\n", "").replace(" ", "")
                                 for n in names):
                return j
        return None

    c_area = find_col("전용")
    c_dep = find_col("임대보증금", "전세보증금")
    c_rent = find_col("월임대료", "월세", after=c_dep or -1)
    c_sale = find_col("분양가격", "공급금액", "분양가")

    def numbers(col):
        vals = []
        for cells in rows[hi + 1:]:
            try:
                vals.append(float(str(cells.get(col, "")).replace(",", "")))
            except ValueError:
                continue
        return [v for v in vals if v > 0]

    areas = [v for v in numbers(c_area) if 5 <= v <= 300] \
        if c_area is not None else []
    if not areas:
        raise ValueError("xlsx 전용면적 값이 없음")
    area = (f"{min(areas):g}" if min(areas) == max(areas)
            else f"{min(areas):g}~{max(areas):g}")
    price = ""
    if c_sale is not None and numbers(c_sale):
        vals = [int(v) for v in numbers(c_sale)]
        # 원/천원/만원 단위 판정은 가장 큰 값·면적 기준으로 한 번만
        top = _infer_sale_won(max(vals), max(areas))
        if top and max(vals):
            mult = top // max(vals)
            vals = [v * mult for v in vals]
        price = f"분양가 {_range_won(vals)}"
    else:
        bits = []
        if c_dep is not None and numbers(c_dep):
            bits.append(f"보증금 {_range_won([int(v) for v in numbers(c_dep)])}")
        if c_rent is not None and numbers(c_rent):
            bits.append(f"월 {_range_won([int(v) for v in numbers(c_rent)])}")
        price = " · ".join(bits)
    return [{"주택형": "", "전용면적": area, "가격": price}]


_TYPE_TOKEN = re.compile(r"(?<![\d.])(\d{2,3})([A-Za-z]?)\s*(?:㎡\s*)?형(?![가-힣])")
_AREA_NUM = re.compile(r"(?<![\d,])(\d{2,3}\.\d{1,4})(?![\d])")
_MONEY_NUM = re.compile(r"(?<![\d,])(\d{1,3}(?:,\d{3})+)\s*원?")
_DOC_SKIP_LINE = ("예시", "증액", "감액", "전환이율", "소득기준", "자산기준",
                  "자동차", "배점", "가점", "순위", "신청자격", "자격요건")


def units_from_doc_text(text: str) -> list[dict]:
    """공고문 텍스트에서 주택형·전용면적·가격을 범용 패턴으로 뽑는다.

    1) 주택형 표 행: 같은 행(또는 바로 다음 행들)의 전용면적과 금액을
       짝짓는다. 모집대상 표(면적)와 임대조건 표(금액)가 따로 있어도
       주택형으로 합친다. 임대보증금(천원) 표는 천원 단위로 읽는다.
    2) 호실·주택목록 행: 전용면적 열 위치를 헤더로 정해 범위 집계.
    3) 매입임대 가구형: "1형 전용면적 50㎡ 이하" 같은 면적 구간.
    4) 시중 시세 비율·보증금 지원처럼 금액이 비율로만 적힌 임대조건.
    확신 없는 행은 버린다.
    """
    text = text.replace("\x00", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip()
             for ln in text.split("\n")]
    flat_text = text.replace(" ", "")
    cheonwon = "보증금(천원)" in flat_text
    # 분양가 표가 천원 단위인 공고 (예: "분양가격(천원)", "(단위:천원)")
    sale_cheonwon = "분양" in flat_text and bool(re.search(
        r"분양가격\(천원\)|공급금액\(천원\)|단위[:：]?천원", flat_text))
    units: list[dict] = []

    def merge(unit: dict) -> None:
        for u in units:
            if u["주택형"] != unit["주택형"] or not unit["주택형"]:
                continue
            price_ok = not u["가격"] or not unit["가격"] \
                or u["가격"] == unit["가격"] \
                or u["가격"].startswith(unit["가격"]) \
                or unit["가격"].startswith(u["가격"])
            if price_ok:
                u["전용면적"] = u["전용면적"] or unit["전용면적"]
                if len(unit["가격"]) > len(u["가격"]):
                    u["가격"] = unit["가격"]
                return
        units.append(unit)

    def price_from_money(line: str, money: list[int]) -> str:
        if not money:
            return ""
        if sale_cheonwon and "보증금" not in line:
            # 천원 단위 분양가: 502,000 -> 5억 200만원.
            # 계약금 등 작은 금액이 섞이면 가장 큰 값을 분양가로 본다.
            cand = [v for v in money if 50_000 <= v <= 5_000_000]
            if cand:
                return f"분양가 {fmt_won(max(cand) * 1_000)}"
        if cheonwon and money[0] <= 600_000:
            # 임대보증금(천원) 표: 첫 금액이 보증금 계(천원), 뒤는
            # 계약금·잔금(천원), 보증금보다 큰 마지막 금액이 월임대료(원)
            price = f"보증금 {fmt_won(money[0] * 1000)}"
            if len(money) >= 3 and money[-1] > money[0] \
                    and money[-1] >= 50_000:
                price += f" · 월 {fmt_won(money[-1])}"
            return price
        big = [v for v in money if v >= 5_000_000]
        small = [v for v in money if 50_000 <= v <= 3_000_000]
        if big:
            if "분양" in line and "보증금" not in line:
                return f"분양가 {fmt_won(big[0])}"
            price = f"보증금 {fmt_won(big[0])}"
            if small:
                price += f" · 월 {fmt_won(small[0])}"
            return price
        if small and ("월임대료" in line or "월세" in line
                      or "임대료" in line):
            return f"월 {fmt_won(small[0])}"
        return ""

    pending = None  # (주택형, 숫자, 남은 줄 수) — 표 행이 줄바꿈된 경우
    for line in lines:
        if pending and pending[2] <= 0:
            pending = None
        elif pending:
            pending = (pending[0], pending[1], pending[2] - 1)
        if "상호전환" in line or "↑" in line or "↓" in line \
                or re.match(r"\([+-]\)", line) \
                or re.match(r"[+-]\s*[\d,]+", line):
            pending = None
            continue
        if not (3 <= len(line) <= 220) or any(k in line
                                              for k in _DOC_SKIP_LINE):
            continue
        types = _TYPE_TOKEN.findall(line)
        label = type_num = None
        if len(types) == 1 and 10 <= int(types[0][0]) <= 200:
            type_num = int(types[0][0])
            label = f"{type_num}{types[0][1]}형"
        elif not types:
            # "16A 16.75 ..."처럼 형 없이 타입만 적힌 행
            m = re.search(r"(?<![\dA-Za-z])(\d{2,3})([A-Z])(?![\dA-Za-z])",
                          line)
            if m and pending and int(m.group(1)) == pending[1]:
                m = None  # 74형 다음 줄 74A는 같은 형의 타입 표기
            if m and 10 <= int(m.group(1)) <= 200:
                type_num = int(m.group(1))
                label = f"{type_num}{m.group(2)}형"
            else:
                # "18㎡"처럼 대표면적만 적힌 행 (신내의료안심 등)
                m = re.fullmatch(r"(\d{2,3})\s*㎡", line)
                if m and 10 <= int(m.group(1)) <= 200:
                    type_num = int(m.group(1))
                    label = f"{type_num}형"
        area = ""
        money = [int(m.group(1).replace(",", ""))
                 for m in _MONEY_NUM.finditer(line)]
        ref_num = type_num or (pending[1] if pending else None)
        if ref_num:
            for m in _AREA_NUM.finditer(line):
                v = float(m.group(1))
                if 10 <= v <= 250 and 0.55 <= v / ref_num <= 1.45:
                    area = f"{v:g}"
                    break
        price = price_from_money(line, money) \
            if (label or pending) else ""
        if label:
            if area or price:
                merge({"주택형": label, "전용면적": area, "가격": price})
            pending = (label, type_num, 3)
        elif pending and (area or price):
            merge({"주택형": pending[0], "전용면적": area, "가격": price})
            pending = (pending[0], pending[1], 3)

    if not units:
        units.extend(_units_from_listing_rows(lines))

    if not units:
        # 매입임대 가구형 면적 구간 (1형/2형/3형)
        for line in lines:
            m = re.search(r"([1-5])\s*형[^0-9]{0,24}전용면적\s*"
                          r"(\d+(?:\.\d+)?)\s*㎡\s*초과\s*[~∼～-]\s*"
                          r"(\d+(?:\.\d+)?)\s*㎡\s*이하", line)
            if m:
                merge({"주택형": f"{m.group(1)}형",
                       "전용면적": f"{float(m.group(2)):g}~"
                                   f"{float(m.group(3)):g}",
                       "가격": ""})
                continue
            m = re.search(r"([1-5])\s*형[^0-9]{0,24}전용면적\s*"
                          r"(\d+(?:\.\d+)?)\s*㎡\s*이하", line)
            if m:
                merge({"주택형": f"{m.group(1)}형",
                       "전용면적": f"{float(m.group(2)):g} 이하",
                       "가격": ""})
                continue
            m = re.search(r"([1-5])\s*형[^0-9]{0,24}전용면적\s*"
                          r"(\d+(?:\.\d+)?)\s*㎡\s*초과(?!\s*[~∼～-])", line)
            if m:
                merge({"주택형": f"{m.group(1)}형",
                       "전용면적": f"{float(m.group(2)):g} 초과",
                       "가격": ""})

    # 금액이 비율로만 적힌 임대조건 (매입임대·장기안심 등)
    flat = " ".join(lines)
    ratio_price = ""
    m = re.search(r"시중\s*(?:전세가|시세)(?:\(감정평가액\))?\s*"
                  r"(?:시세의|의)?\s*(\d+)\s*(?:[~∼～-]\s*(\d+))?\s*%\s*수준",
                  flat)
    if m:
        kind = "전세가" if "전세가" in m.group(0) else "시세"
        span = m.group(1) + (f"~{m.group(2)}" if m.group(2) else "")
        ratio_price = f"시중 {kind} {span}% 수준"
        deposits = sorted({int(v) * 10_000 for v in re.findall(
            r"임대보증금\s*(\d{1,4})\s*만원", flat) if int(v) <= 1000})
        if deposits:
            ratio_price += f" (보증금 {_range_won(deposits)})"
        rent_m = re.search(r"평균\)?\s*월\s*임대료\s*(\d{1,3})\s*만원", flat)
        if rent_m:
            ratio_price += f" · 월 평균 {int(rent_m.group(1)):,}만원"
    if not ratio_price:
        m = re.search(r"보증금의\s*(\d+)%\s*무이자\s*지원\s*"
                      r"\(최대\s*([\d,]+)\s*(천만원|만원|억원)", flat)
        if m:
            cap = int(m.group(2).replace(",", "")) * {
                "천만원": 10_000_000, "만원": 10_000,
                "억원": 100_000_000}[m.group(3)]
            ratio_price = (f"보증금 {m.group(1)}% 무이자 지원 "
                           f"(최대 {fmt_won(cap)})")
    if ratio_price:
        if units:
            for u in units:
                u["가격"] = u["가격"] or ratio_price
        else:
            units.append({"주택형": "", "전용면적": "",
                          "가격": ratio_price})

    if not units:
        m = re.search(r"전용면적\s*(\d+(?:\.\d+)?)\s*[~∼～-]\s*"
                      r"(\d+(?:\.\d+)?)\s*㎡", flat)
        if m:
            units.append({"주택형": "",
                          "전용면적": f"{float(m.group(1)):g}~"
                                      f"{float(m.group(2)):g}",
                          "가격": ""})
    return units[:20]


def _units_from_listing_rows(lines: list[str]) -> list[dict]:
    """호실·주택목록 표 행들을 전용면적·가격 범위로 집계한다.

    헤더에서 전용면적이 면적 열 중 몇 번째인지 정하고, 금액 열은
    보증금(큰 금액)과 월임대료(작은 금액) 또는 분양가로 읽는다.
    주소 등 개별 정보는 버리고 범위만 남긴다.
    """
    area_idx = None      # 면적 숫자들 중 전용면적 위치
    sale_mode = False
    areas: list[float] = []
    deposits: list[int] = []
    rents: list[int] = []
    for line in lines:
        if "분양가격" in line:
            sale_mode = True
        if "전용" in line and ("보증금" in line or "임대료" in line
                               or "분양가격" in line or "공용" in line
                               or "면적" in line):
            # 면적 열 이름들의 순서에서 전용 위치를 센다
            cols = re.findall(r"주거\s*전용|전용\s*면적|전용|주거\s*공용|"
                              r"공용\s*면적|공용|합계|소계|계약\s*면적|계(?=\s)",
                              line)
            if cols and cols[0] == "계" and "계약금" in line:
                cols = cols[1:]
            for i, c in enumerate(cols):
                if "전용" in c:
                    area_idx = i
                    break
            continue
        money = [int(m.group(1).replace(",", ""))
                 for m in _MONEY_NUM.finditer(line)]
        big = [v for v in money if v >= 1_000_000]
        if not big:
            continue
        decimals = [float(m.group(1)) for m in _AREA_NUM.finditer(line)
                    if 5 <= float(m.group(1)) <= 300]
        int_areas = [float(v) for v in
                     re.findall(r"(?<![\d.])(\d{2,3})\s*㎡", line)]
        area = None
        if decimals and area_idx is not None and area_idx < len(decimals):
            area = decimals[area_idx]
        elif len(decimals) == 1:
            area = decimals[0]
        elif int_areas and area_idx is not None \
                and area_idx < len(int_areas):
            area = int_areas[area_idx]
        if area is None:
            continue
        areas.append(area)
        deposits.append(big[0])
        small = [v for v in money if 50_000 <= v <= 3_000_000
                 and v != big[0]]
        if small and not sale_mode:
            rents.append(small[-1])
    if not areas:
        return []
    area = (f"{min(areas):g}" if min(areas) == max(areas)
            else f"{min(areas):g}~{max(areas):g}")
    if sale_mode:
        price = f"분양가 {_range_won(deposits)}"
    else:
        bits = [f"보증금 {_range_won(deposits)}"]
        if rents:
            bits.append(f"월 {_range_won(rents)}")
        price = " · ".join(bits)
    return [{"주택형": "", "전용면적": area, "가격": price}]


# 공고문 본문에서 공급 주택유형을 판정한다. 제목·유형에 표기가 없어도
# "다세대·다가구주택 등을 매입하여 임대"처럼 본문이 빌라급 전용임을
# 밝히는 공고를 걸러내기 위함이다. 아파트가 함께 공급되면 유지한다.
_DOC_NON_APARTMENT = re.compile(
    r"다세대|다가구|연립|오피스텔|단독주택|도시형생활주택|빌라(?!지|트)")
_DOC_SUPPLY_CTX = ("매입", "공급", "임대하는", "임대주택", "대상 주택",
                   "대상주택", "주택유형", "주택 유형", "건설", "분양",
                   "용도", "용  도")
# 자격·제외 문구의 유형 언급은 공급 구성이 아니므로 근거로 쓰지 않는다.
_DOC_SKIP_CTX = ("제외", "신청자격", "자격요건", "자격 요건", "기입주",
                 "기 입주", "무주택", "소유", "해당되지", "신청할 수 없",
                 "배점", "가점", "청약통장", "소득", "자산", "선정방법",
                 "선정 방법")


def _max_exclusive_area(units: list[dict] | None) -> float | None:
    vals = []
    for u in units or []:
        vals += [float(v) for v in
                 re.findall(r"\d+(?:\.\d+)?", u.get("전용면적", ""))
                 if 5 <= float(v) <= 300]
    return max(vals) if vals else None


def housing_type_verdict(text: str, units: list[dict] | None = None) -> str:
    """공고문 텍스트 → "비아파트전용" | "아파트포함" | ""(판정 불가).

    공급 주택유형을 말하는 문장만 근거로 쓴다. 그런 문장 중 하나라도
    아파트를 언급하면 아파트포함, 아파트 언급 없이 다세대·다가구·
    연립·빌라·오피스텔·단독주택만 언급하면 비아파트전용이다.

    집주인임대·특화형 매입임대처럼 민간 기존주택을 활용하는 공고는
    공고문에 아파트 언급이 전혀 없고 공급주택 전용면적이 전부
    40㎡ 미만 소형이면 비아파트 전용으로 본다(2026-12-17 확인:
    경기남부 집주인임대 전용 18~36㎡, SH 특화형 청년 원룸 31~38㎡).
    """
    non_apartment = False
    for sent in re.split(r"(?<=[.。])\s+|\n|\|", text):
        if not any(k in sent for k in _DOC_SUPPLY_CTX):
            continue
        if any(k in sent for k in _DOC_SKIP_CTX):
            continue
        if "아파트" in sent:
            return "아파트포함"
        if _DOC_NON_APARTMENT.search(sent):
            non_apartment = True
    if non_apartment:
        return "비아파트전용"
    if "아파트" not in text and (
            "민간소유주택" in text or "민간이 소유한 주택" in text
            or ("특화형 매입임대" in text and "원룸" in text)):
        max_area = _max_exclusive_area(units)
        if max_area is not None and max_area < 40:
            return "비아파트전용"
    return ""


# 공급 계층이 신혼부부·예비신혼부부·한부모가족뿐인 공고 판정.
# 사용자는 미혼이라 신청할 수 없다. 청년 등 다른 계층이 함께 있으면 유지.
_LAYER_NEWLYWED = ("신혼부부", "예비신혼", "한부모")
_LAYER_OTHER = ("청년", "대학생", "고령자", "주거급여", "일반공급",
                "다자녀", "국가유공자", "장애인", "기초생활", "차상위",
                "사회초년생", "무주택세대구성원인 일반")
_LAYER_CTX = ("공급", "신청자격", "신청 자격", "계층", "대상자", "모집대상",
              "모집 대상", "특별공급", "우선공급", "일반공급")


def newlywed_only_verdict(text: str) -> str:
    """공고문 텍스트 → "신혼전용" | "타계층포함" | ""(판정 불가).

    공급·신청자격 맥락 문장에서 계층 언급을 모아, 신혼·한부모만 있고
    청년·일반공급 등 다른 계층이 전혀 없을 때만 신혼전용으로 본다.
    우선공급 언급만으로는 제외하지 않는다(다른 계층 문장이 있으면 유지).

    모집단위별 공급호수가 적힌 특화형 공고에서 1인가구 공급이 0호이고
    장애인·아동양육가구만 공급하면 "전용계층"(사용자 신청 불가)이다.
    (2026-12-17 확인: 김포 장애인 자립특화형 여기家 6차는 장애인가구
    1호·아동양육가구 1호·1인가구 0호)
    """
    if re.search(r"1인\s*가구\s*\[공급호수\]\s*0호", text) and \
            re.search(r"(장애인|아동양육)가구\s*\[공급호수\]\s*[1-9]", text):
        return "전용계층"
    newlywed = other = False
    for sent in re.split(r"(?<=[.。])\s+|\n|\|", text):
        if not any(k in sent for k in _LAYER_CTX):
            continue
        if any(k in sent for k in _LAYER_NEWLYWED):
            newlywed = True
        if any(k in sent for k in _LAYER_OTHER):
            other = True
    if other:
        return "타계층포함"
    return "신혼전용" if newlywed else ""


# 제목에 이 계층이 함께 표기되면 전용 공고가 아니므로 유지한다.
_TITLE_OTHER_LAYER = ("청년", "일반", "대학생", "고령자", "국가유공자",
                      "장애인", "기초생활", "차상위", "사회초년생", "주거급여")
# 제목 자체가 이 계층 전용임을 나타내는 표기(미혼인 사용자는 신청 불가).
_TITLE_EXCLUDED_LAYER = ("신혼", "신생아", "다자녀", "한부모")


def is_newlywed_only_title(n: dict) -> bool:
    """제목·유형만으로 신혼·신생아·다자녀·한부모 전용이 확실한지 본다.

    청년·일반 등 다른 계층이 함께 표기되면 유지하고, 일반 분양 공고
    안에 특별공급·우선공급으로만 언급된 경우도 제외하지 않는다.
    """
    title, kind = n.get("공고명", ""), n.get("유형", "")
    if any(k in title or k in kind for k in _TITLE_OTHER_LAYER):
        return False
    if "신혼희망" in title or "신혼희망" in kind:
        return True  # 신혼희망타운은 신혼·예비신혼·한부모만
    if "특별공급" in title or "우선공급" in title:
        return False  # 분양 공고 안의 우선 배정 언급일 수 있다
    return any(k in title for k in _TITLE_EXCLUDED_LAYER)


# 제목만으로 사용자(미혼 1인, 서울 거주·과천 직장)가 신청할 수 없거나
# 아파트가 아님이 확인되는 전용 유형. 2026-12-17 공고문 확인 근거:
# - 도전숙(일자리연계형): 해당 지역 청년 창업자·전략산업 종사자 전용
#   (마곡 이음스테이: 강서구 내 창업자·마곡지구 전략산업 종사자)
# - 토지임대부 사회주택: 단독·다가구형 코리빙 (유니버설 화곡 다가구
#   9호, 옥류서원 코리빙하우스 2세대)
# - 의료안심주택: 만 50세 이상·의료욕구판정대상자 전용 (신내의료안심)
_TITLE_INELIGIBLE_ONLY = ("도전숙", "토지임대부 사회주택", "의료안심주택")
# 지방공사 "○○시 청년임대주택(행복주택) 예비입주자(우선공급)"은 해당
# 시 거주·재학·소득근거지 연고가 필수라 타지역자는 신청 불가하다.
# (2026-12-17 확인: 안양시 청년임대주택 우선공급) 서울·과천은 유지.
_LOCAL_YOUTH_PRIORITY = re.compile(
    r"^(\S+시)\s*청년임대주택.*\(우선공급\)")


def is_ineligible_only_title(n: dict) -> bool:
    """제목만으로 신청 불가·비아파트 전용이 확실한지 본다."""
    title = n.get("공고명", "")
    if any(k in title for k in _TITLE_INELIGIBLE_ONLY):
        return True
    m = _LOCAL_YOUTH_PRIORITY.search(title)
    return bool(m and m.group(1) not in ("서울시", "과천시"))


def _xlsx_housing_verdict(data: bytes) -> str:
    """공급주택목록 xlsx의 주택유형 값으로 비아파트 전용인지 본다.

    목록에 아파트가 없고 오피스텔·다가구·다세대·연립·도시형생활주택만
    있으면 비아파트전용이다. (2026-12-17 확인: 경기북부 청년 매입임대
    목록 오피스텔·다가구·다세대·도시형, 기숙사형 오피스텔·다가구)
    """
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if "xl/sharedStrings.xml" not in z.namelist():
                return ""
            root = ElementTree.fromstring(z.read("xl/sharedStrings.xml"))
            ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
            values = ["".join(t.text or "" for t in si.iter(f"{ns}t"))
                      for si in root.findall(f"{ns}si")]
    except (zipfile.BadZipFile, ElementTree.ParseError, KeyError):
        return ""
    types = [v.strip() for v in values if len(v.strip()) <= 12]
    if any("아파트" in v for v in types):
        return "아파트포함"
    if any(_DOC_NON_APARTMENT.search(v) for v in types):
        return "비아파트전용"
    return ""


def parse_attachment_full(name: str, data: bytes,
                          posted: date | None = None) \
        -> tuple[list[dict], str, str, tuple[str, str]]:
    """첨부파일에서 (주택형별 상세, 주택유형 판정, 계층 판정, 접수기간)."""
    ext = os.path.splitext(name.lower())[1]
    if ext == ".xlsx":
        return _xlsx_units(data), _xlsx_housing_verdict(data), "", ("", "")
    if ext == ".pdf":
        text = _pdf_text(data)
    elif ext == ".hwpx":
        text = _hwpx_text(data)
    elif ext == ".hwp":
        text = _hwp_text(data)
    else:
        raise ValueError(f"지원하지 않는 첨부 형식 {ext}")
    if len(text.strip()) < 200:
        raise ValueError("첨부에서 텍스트를 거의 추출하지 못함")
    units = units_from_doc_text(text)
    return (units, housing_type_verdict(text, units),
            newlywed_only_verdict(text), extract_period(text, posted))


def parse_attachment(name: str, data: bytes) -> list[dict]:
    """첨부파일 형식에 맞춰 주택형별 상세를 뽑는다. 실패하면 예외."""
    return parse_attachment_full(name, data)[0]


def _apply_doc_units(n: dict, doc_units: list[dict]) -> bool:
    """첨부에서 뽑은 상세를 공고에 합친다. 실제로 채웠으면 True."""
    if not doc_units:
        return False
    existing = n.get("상세") or []
    weak = existing and all(not u.get("전용면적") for u in existing)
    if not existing or weak:
        before = (n.get("평형"), n.get("가격"))
        old_price = n.get("가격", "")
        summarize_units(n, doc_units)
        if old_price and not n.get("가격"):
            for u in n["상세"]:
                u["가격"] = u["가격"] or old_price
            units = n["상세"]
            n["상세"] = []
            summarize_units(n, units)
        return (n.get("평형"), n.get("가격")) != before
    changed = False
    by_type = {u["주택형"]: u for u in doc_units if u["주택형"]}
    # 기존 상세의 주택형 표기(예: "16 대학생/청년")와 공고문 표기
    # (예: "16A형")가 달라도 앞 숫자가 같으면 같은 형으로 본다.
    by_num: dict[str, list[dict]] = {}
    for u in doc_units:
        m = re.match(r"(\d+)", u.get("주택형", ""))
        if m:
            by_num.setdefault(m.group(1), []).append(u)
    single_price = doc_units[0]["가격"] if len(doc_units) == 1 else ""
    for u in existing:
        src = by_type.get(u.get("주택형", ""))
        if src is None:
            m = re.match(r"(\d+)", u.get("주택형", ""))
            cands = by_num.get(m.group(1), []) if m else []
            if cands:
                prices = list(dict.fromkeys(
                    c["가격"] for c in cands if c["가격"]))
                src = {"전용면적": cands[0]["전용면적"],
                       "가격": " / ".join(prices[:2])}
        if src:
            if not u.get("전용면적") and src.get("전용면적"):
                u["전용면적"] = src["전용면적"]
                changed = True
            if not u.get("가격") and src.get("가격"):
                u["가격"] = src["가격"]
                changed = True
        elif not u.get("가격") and single_price:
            u["가격"] = single_price
            changed = True
    if changed:
        n["상세"] = []
        summarize_units(n, existing)
    return changed


def enrich_from_attachments(notices: list[dict]) -> dict:
    """첨부 공고문을 읽어 평형·가격을 채우고 주택유형을 판정한다 (캐시 사용).

    평형·가격이 이미 있어도, 제목·유형에 아파트 표기가 없으면 공고문
    본문으로 비아파트 전용 여부를 판정한다(판정은 n["_주택유형판정"]).
    """
    stats = {"대상": 0, "채움": 0, "다운로드": 0, "캐시": 0, "실패": 0}
    cache: dict = {}
    if ATTACH_CACHE_PATH.exists():
        try:
            cache = json.loads(ATTACH_CACHE_PATH.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            cache = {}
    jobs = []  # (우선순위, 공고, 첨부) — 평형·가격 채움이 판정 전용보다 먼저
    for n in notices:
        attach = n.pop("_첨부", []) or []
        filled = bool(n.get("평형") and n.get("가격"))
        chosen = choose_attachments(attach)
        if not chosen:
            continue
        if filled:
            # 판정 전용이면 공고문 1개와 주택목록(xlsx 유형 판정)을 읽는다
            docs = [a for a in chosen
                    if not a["파일명"].lower().endswith(".xlsx")]
            lists = [a for a in chosen
                     if a["파일명"].lower().endswith(".xlsx")]
            chosen = docs[:1] + lists[:1]
            if not chosen:
                continue
        else:
            stats["대상"] += 1
            # 주택목록(xlsx)의 구체 금액을 먼저, 공고문 비율 조건은 뒤에
            chosen.sort(key=lambda a: 0 if a["파일명"].lower()
                        .endswith(".xlsx") else 1)
        jobs.extend((1 if filled else 0, n, a) for a in chosen)
    jobs.sort(key=lambda j: j[0])
    jobs = [(n, a) for _, n, a in jobs[:ATTACH_MAX_FILES]]

    def fresh(entry: dict) -> bool:
        if entry.get("파서버전") != ATTACH_PARSER_VERSION:
            return False
        checked = parse_date(entry.get("확인일", ""))
        if not checked:
            return False
        limit = 30 if entry.get("상세") or entry.get("주택유형판정") \
            or entry.get("계층판정") else 7
        return (TODAY - checked).days <= limit

    def one(job):
        n, a = job
        entry = cache.get(a["url"])
        if entry and fresh(entry):
            return (n, a, entry.get("상세") or [],
                    entry.get("주택유형판정", ""), entry.get("계층판정", ""),
                    (entry.get("접수시작일", ""), entry.get("접수마감일", "")),
                    True, entry.get("사유", ""))
        try:
            data = fetch_bytes(a["url"], referer=n.get("링크", ""))
            units, verdict, layer, period = parse_attachment_full(
                a["파일명"], data, parse_date(n.get("게시일", "")))
            reason = "" if units else "공고문에서 평형·가격 패턴을 찾지 못함"
        except (ValueError, zipfile.BadZipFile) as e:
            units, verdict, layer, period = [], "", "", ("", "")
            reason = str(e)[:160]
        except Exception as e:  # 네트워크 오류는 캐시하지 않고 다음에 재시도
            return (n, a, [], "", "", ("", ""), False,
                    f"다운로드 실패 {type(e).__name__}")
        cache[a["url"]] = {"파일명": a["파일명"], "확인일": TODAY.isoformat(),
                           "파서버전": ATTACH_PARSER_VERSION,
                           "상세": units, "주택유형판정": verdict,
                           "계층판정": layer, "접수시작일": period[0],
                           "접수마감일": period[1], "사유": reason}
        return n, a, units, verdict, layer, period, False, reason

    if jobs:
        with ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(one, jobs))
        filled = set()
        for n, a, units, verdict, layer, period, from_cache, reason \
                in results:
            stats["캐시" if from_cache else "다운로드"] += 1
            _set_period(n, period[0], period[1])
            # 첨부가 여럿이면 아파트포함이 비아파트전용보다 우선한다
            if verdict == "아파트포함":
                n["_주택유형판정"] = "아파트포함"
            elif verdict == "비아파트전용" and \
                    n.get("_주택유형판정") != "아파트포함":
                n["_주택유형판정"] = "비아파트전용"
            # 첨부가 여럿이면 타계층포함이 신혼전용보다 우선한다
            if layer == "타계층포함":
                n["_계층판정"] = "타계층포함"
            elif layer in ("신혼전용", "전용계층") and \
                    n.get("_계층판정") != "타계층포함":
                n["_계층판정"] = layer
            if not units:
                if reason and "다운로드 실패" in reason:
                    stats["실패"] += 1
                    print(f"[공고문] {n['기관']} {a['파일명'][:50]}: {reason}")
            elif _apply_doc_units(n, units):
                filled.add(id(n))
        stats["채움"] = len(filled)
    # 오래된 캐시 정리 (90일 초과 또는 400건 초과 시 오래된 것부터)
    cache = {k: v for k, v in cache.items()
             if (parse_date(v.get("확인일", "")) or TODAY)
             >= TODAY - timedelta(days=90)}
    if len(cache) > 400:
        for k in sorted(cache, key=lambda k: cache[k].get("확인일", ""))[
                :len(cache) - 400]:
            del cache[k]
    ATTACH_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    ATTACH_CACHE_PATH.write_text(
        json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    return stats


# 빌라(연립·다세대)·오피스텔만 나온 공고 제외. 아파트와 섞인 공고는
# 남긴다. 유형은 분류값이라 그대로 보고, 공고명은 "빌리지/빌라트" 같은
# 아파트 단지명 오탐을 피한다.
_NON_APARTMENT_KIND = ("빌라", "연립", "다세대", "오피스텔")
_NON_APARTMENT_TITLE = re.compile(
    r"오피스텔|빌라(?!지|트)|연립주택|다세대주택|"
    r"연립(?=[\s\(\)\[\]·,]|$)|다세대(?=[\s\(\)\[\]·,]|$)")


def is_non_apartment_only(n: dict) -> bool:
    """제목·유형만으로 비아파트 전용이 확실한지 본다."""
    kind, title = n.get("유형", ""), n.get("공고명", "")
    if "아파트" in kind or "아파트" in title:
        return False  # 아파트가 섞인 공고는 유지
    if any(k in kind for k in _NON_APARTMENT_KIND):
        return True
    return bool(_NON_APARTMENT_TITLE.search(title))


# 기존 이름 유지(외부 테스트·호출 호환).
is_villa = is_non_apartment_only


def still_relevant(posted_s: str, deadline_s: str, keep_days: int = 30) -> bool:
    """마감이 지났으면 제외. 마감일을 모르면 최근 게시분만 유지."""
    dl = parse_date(deadline_s)
    if dl:
        return dl >= TODAY
    posted = parse_date(posted_s)
    return bool(posted and (TODAY - posted).days <= keep_days)


# ---------------------------------------------------------------- LH
def crawl_lh(mi: int, label: str) -> list[dict]:
    url = f"https://apply.lh.or.kr/lhapply/apply/wt/wrtanc/selectWrtancList.do?mi={mi}"
    # LH는 간헐적으로 느려서 타임아웃을 넉넉히, 재시도는 2회까지.
    page = fetch(url, timeout=40, retries=2)
    out = []
    for row_html, cells in table_rows(page):
        # 번호, 유형, 공고명, 지역, 첨부, 게시일, 마감일, 상태, 조회수
        if len(cells) < 8 or not cells[0].isdigit():
            continue
        region_raw = cells[3]
        title = re.sub(r"\s*\d+일전\s*$", "", cells[2]).strip()
        if "서울" in region_raw:
            region = "서울"
        elif "경기" in region_raw:
            region = "경기"
        elif "전국" in region_raw:
            # 지역 표기가 전국이어도 서울·경기 공고인 경우가 있다
            # (예: [서울지역본부] ..., ...(경기도 김포시))
            if "서울" in title:
                region = "서울"
            elif "경기" in title:
                region = "경기"
            else:
                continue
        else:
            continue
        link = url
        m2 = re.search(
            r'data-id1="(\d+)" data-id2="(\d*)" data-id3="(\d*)" data-id4="(\d*)"',
            row_html)
        if m2:
            pan, sys_cd, upp, ais = m2.groups()
            link = ("https://apply.lh.or.kr/lhapply/apply/wt/wrtanc/"
                    f"selectWrtancInfo.do?panId={pan}&ccrCnntSysDsCd={sys_cd}"
                    f"&uppAisTpCd={upp}&aisTpCd={ais}&mi={mi}")
        out.append(notice("LH", cells[1] or label, title, region,
                          cells[5], cells[6], cells[7], link))
    # 상세 페이지 주택형 안내표에서 평형·가격을 채운다.
    details = fetch_details([(n["링크"], url, n["게시일"]) for n in out])
    for n, (start, deadline, text, units, attach) in zip(out, details):
        n["_첨부"] = attach
        _set_period(n, start, deadline)
        summarize_units(n, units)
        if not n["상세"] and text:
            detail_from_text(n, text)
    return out


# ---------------------------------------------------------------- GH
_GH_SKIP = ("당첨", "결과", "선정", "공개", "안내", "채용")


def crawl_gh() -> list[dict]:
    base = "https://www.gh.or.kr/gh/announcement-of-salerental001.do"
    page = fetch(f"{base}?articleLimit=50&article.offset=0")
    candidates = []
    for row_html, cells in table_rows(page):
        # 번호, 분류, 제목, 담당부서, 등록일, 조회수, 첨부
        if len(cells) < 5 or not cells[0].isdigit():
            continue
        if cells[1] != "주택":  # 택지·상가·산업단지 제외
            continue
        title = cells[2]
        if any(k in title for k in _GH_SKIP):
            continue  # 당첨선 공개 등 신청 공고가 아닌 글 제외
        posted = norm_date(cells[4])
        if not still_relevant(posted, "", keep_days=60):
            continue
        link = base
        m = re.search(r'href="([^"]+)"', row_html)
        if m:
            href = html_lib.unescape(m.group(1))
            if href.startswith("?"):
                link = base + href
            elif href.startswith("http"):
                link = href
            elif href.startswith("/"):
                link = "https://www.gh.or.kr" + href
        candidates.append((title, posted, link))
    details = fetch_details([(link, base, posted)
                             for _, posted, link in candidates])
    out = []
    for (title, posted, link), (start, deadline, text, units, attach) \
            in zip(candidates, details):
        if not still_relevant(posted, deadline, keep_days=14):
            continue  # 마감 지난 공고 제외 (마감일 미확인분은 2주만 유지)
        n = notice("GH", "임대·분양", title, "경기",
                   posted, deadline, "공고중", link, start=start)
        n["_첨부"] = attach
        summarize_units(n, units)
        if not n["상세"]:
            # 본문에 수치가 없으면 첨부 공고문 파일명(예: 대곡역두산위브(34형))까지 본다
            detail_from_text(n, text, extra=text)
        out.append(n)
    return out


# ---------------------------------------------------------------- SH
SH_TYPES = [
    ("01", "S48T560C607/m_26"), ("02", "S48T1588C614/m_27"),
    ("03", "S48T1587C612/m_14"), ("04", "S48T1589C616/m_32"),
    ("05", "S48T1592C621/m_36"), ("06", "S48T1591C619/m_40"),
    ("07", "S48T1594C624/m_66"), ("08", "S48T594C610/m_71"),
    ("10", "S48T2731C2712/m_79"), ("12", "S48T572C4932/m_78"),
    ("15", "S48T8432C8433/m_84"),
]
SH_BOARD = ("https://www.i-sh.co.kr/app/lay2/program/"
            "S48T1581C563/www/brd/m_247")
_SH_SKIP = ("채용", "상가", "안내", "발표", "결과", "합격", "점검", "공개")
# 공고및공지 게시판에는 일자리·상담 프로그램 같은 비주택 모집공고도
# 올라온다(예: 2027년 매력일자리 홈코디 주거상담가 인큐베이팅).
# 제목에 주택 공급을 뜻하는 말이 있는 글만 게시판에서 가져온다.
_SH_HOUSING = ("주택", "임대", "전세", "분양", "기숙사", "안심주택")


def _sh_board_is_housing(title: str) -> bool:
    return any(k in title for k in _SH_HOUSING)


def _sh_kind(title: str) -> str:
    for kw in ("장기안심주택", "청년안심주택", "매입임대", "전세임대",
               "행복주택", "국민임대", "영구임대", "장기전세", "희망하우징",
               "공공기숙사", "분양"):
        if kw in title:
            return kw
    return "임대"


def _norm_title(t: str) -> str:
    t = re.sub(r"NEW|\(.*?\)|\[.*?\]", "", t)
    return re.sub(r"[^0-9A-Za-z가-힣]", "", t)


def _title_similar(a: str, b: str) -> bool:
    ka, kb = _norm_title(a), _norm_title(b)
    if not ka or not kb:
        return False
    if ka in kb or kb in ka:
        return True
    # 공통 부분 문자열 비율 (게시판 제목과 청약 목록 제목 표기가 다를 수 있다)
    short, long = (ka, kb) if len(ka) <= len(kb) else (kb, ka)
    best = 0
    for i in range(len(short)):
        for j in range(i + best + 1, len(short) + 1):
            if short[i:j] in long:
                best = max(best, j - i)
            else:
                break
    return best >= max(8, int(len(short) * 0.6))


def crawl_sh() -> list[dict]:
    errors = []

    def one_type(ty_path):
        ty, path = ty_path
        url = (f"https://www.i-sh.co.kr/app/lay2/program/{path}"
               f"/appNoti/appUser_list.do?splyTy={ty}")
        page = fetch(url)
        kind = "임대"
        t = re.search(r"<title>(.*?)</title>", page, re.S)
        if t:
            parts = [p.strip() for p in clean(t.group(1)).split(">")]
            if len(parts) >= 3:
                kind = parts[2]
        items = []
        for row_html, cells in table_rows(page):
            # 번호, 공고명, 공급호수, 공고일자, 진행상태
            if len(cells) < 5 or not cells[0].isdigit():
                continue
            if "마감" in cells[4] or "종료" in cells[4]:
                continue
            items.append(notice("SH", kind, cells[1], "서울",
                                cells[3], "", cells[4], url))
        return items

    out = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {ex.submit(one_type, tp): tp[0] for tp in SH_TYPES}
        for fut, ty in futures.items():
            try:
                out.extend(fut.result())
            except Exception as e:  # 유형 하나가 실패해도 나머지는 계속
                errors.append(f"{ty}:{type(e).__name__}")

    # 공고및공지 게시판에서 모집공고의 마감일을 보완하고,
    # 유형별 목록에 없는 모집공고(특화형 매입임대 등)도 추가한다.
    try:
        board_items = []
        for p in range(1, 9):
            page = fetch(f"{SH_BOARD}/list.do?page={p}")
            rows = [(r, c) for r, c in table_rows(page)
                    if len(c) >= 5 and c[0].isdigit()]
            if not rows:
                break
            oldest = min(norm_date(c[3]) for _, c in rows)
            for row_html, cells in rows:
                title = re.sub(r"^NEW\s*", "", cells[1]).strip()
                if "모집" not in title or "공고" not in title:
                    continue
                if any(k in title for k in _SH_SKIP):
                    continue
                if not _sh_board_is_housing(title):
                    continue
                posted = norm_date(cells[3])
                if not still_relevant(posted, "", keep_days=45):
                    continue
                m = re.search(r"getDetailView\('(\d+)'\)", row_html)
                link = f"{SH_BOARD}/view.do?seq={m.group(1)}" if m else SH_BOARD + "/list.do"
                board_items.append((title, posted, link))
            if not still_relevant(oldest, "", keep_days=45):
                break
        details = fetch_details(
            [(link, SH_BOARD + "/list.do", posted)
             for _, posted, link in board_items])
        for (title, posted, link), (start, deadline, text, units, attach) \
                in zip(board_items, details):
            if not still_relevant(posted, deadline, keep_days=30):
                continue
            matched = None
            for it in out:
                if _title_similar(title, it["공고명"]):
                    matched = it
                    break
            if matched is not None:
                _set_period(matched, start, deadline)
                matched["링크"] = link  # 공고문 상세로 연결
                target = matched
            else:
                target = notice("SH", _sh_kind(title), title, "서울",
                                posted, deadline, "공고중", link, start=start)
                out.append(target)
            target["_첨부"] = attach
            summarize_units(target, units)
            if not target["상세"]:
                detail_from_text(target, text, extra=text)
    except Exception as e:
        errors.append(f"게시판:{type(e).__name__}")
        print(f"[경고] SH 게시판 실패: {e}", file=sys.stderr)

    if not out and errors:
        raise RuntimeError("SH 전 유형 실패: " + ",".join(errors))
    if errors:
        print(f"[경고] SH 일부 실패: {errors}", file=sys.stderr)
    return out


# ---------------------------------------------------------------- 청약홈
def crawl_applyhome() -> list[dict]:
    base = "https://www.applyhome.co.kr/ai/aia/selectAPTLttotPblancListView.do"
    out = []
    for area in ("서울", "경기"):
        for page_idx in range(1, 6):
            q = urllib.parse.urlencode(
                {"suplyAreaCode": area, "pageIndex": page_idx})
            url = f"{base}?{q}"
            page = fetch(url)
            rows = [(r, c) for r, c in table_rows(page)
                    if len(c) >= 8 and c[0] == area]
            if not rows:
                break
            page_has_open = False
            for row_html, cells in rows:
                hm = re.search(r'data-hmno="(\d+)"', row_html)
                pb = re.search(r'data-pbno="(\d+)"', row_html)
                # 지역, 주택구분, 분양/임대, 주택명, 시공사, 문의처,
                # 모집공고일, 청약기간, 당첨자발표, ...
                period = cells[7]
                start = period.split("~")[0].strip() if "~" in period else ""
                deadline = period.split("~")[-1].strip() if "~" in period else ""
                if not parse_date(start) or (
                        parse_date(deadline)
                        and parse_date(start) > parse_date(deadline)):
                    start = ""
                dl = parse_date(deadline)
                if dl and dl < TODAY:
                    continue  # 청약 마감 지난 공고 제외
                page_has_open = True
                detail_url = url
                if hm and pb:
                    detail_url = ("https://www.applyhome.co.kr/ai/aia/"
                                  "selectAPTLttotPblancDetail.do"
                                  f"?houseManageNo={hm.group(1)}"
                                  f"&pblancNo={pb.group(1)}")
                out.append(notice("청약홈", f"{cells[1]} {cells[2]}", cells[3],
                                  area, cells[6], deadline, "공고중",
                                  detail_url, start=start))
            if not page_has_open:
                break  # 이 페이지가 전부 마감이면 다음 페이지도 마감
            time.sleep(0.3)
    # APT 잔여세대(무순위·임의공급·불법행위 재공급)는 별도 목록이라
    # 따로 읽는다. 일반 분양 목록에는 나오지 않아 그동안 새고 있었다
    # (예: 2026-12-28 청계 노르웨이숲 15차 무순위).
    remndr_base = ("https://www.applyhome.co.kr/ai/aia/"
                   "selectAPTRemndrLttotPblancListView.do")
    for area in ("서울", "경기"):
        for page_idx in range(1, 6):
            q = urllib.parse.urlencode(
                {"suplyAreaCode": area, "pageIndex": page_idx})
            url = f"{remndr_base}?{q}"
            page = fetch(url)
            rows = [(r, c) for r, c in table_rows(page)
                    if len(c) >= 8 and c[0] == area]
            if not rows:
                break
            page_has_open = False
            for row_html, cells in rows:
                # 지역, 구분, 주택명, 시행사, 모집공고일, 청약기간,
                # 당첨자발표, 경쟁률
                period = cells[5]
                start = period.split("~")[0].strip() if "~" in period else ""
                deadline = (period.split("~")[-1].strip()
                            if "~" in period else "")
                dl = parse_date(deadline)
                if dl and dl < TODAY:
                    continue
                page_has_open = True
                hm = re.search(r'data-hmno="(\d+)"', row_html)
                pb = re.search(r'data-pbno="(\d+)"', row_html)
                detail_url = url
                if hm and pb:
                    detail_url = ("https://www.applyhome.co.kr/ai/aia/"
                                  "selectAPTRemndrLttotPblancDetailView.do"
                                  f"?houseManageNo={hm.group(1)}"
                                  f"&pblancNo={pb.group(1)}")
                title = re.sub(r"\s*NEW\s*$", "", cells[2]).strip()
                out.append(notice("청약홈", f"잔여세대 {cells[1]}", title,
                                  area, cells[4], deadline, "공고중",
                                  detail_url, start=start))
            if not page_has_open:
                break
            time.sleep(0.3)
    # 상세의 공급금액표(주택형=전용면적, 공급금액 만원 단위)에서 채운다.
    details = fetch_details([(n["링크"], base, n["게시일"]) for n in out])
    for n, (start, deadline, text, units, attach) in zip(out, details):
        n["_첨부"] = attach
        _set_period(n, start, deadline)
        summarize_units(n, units)
        if not n["상세"] and text:
            detail_from_text(n, text)
    return out


# ---------------------------------------------------------------- 마이홈
# 공공데이터포털 "국토교통부_마이홈포털 공공주택 모집공고 조회 서비스"
# (data.go.kr/data/15108420). 오퍼레이션 rsdtRcritNtcList(공공임대주택
# 모집공고 조회). 요청 변수: serviceKey(필수), brtcCode(광역시도 코드,
# 서울 11 / 경기 41), signguCode, numOfRows, pageNo, suplyTy(공급유형),
# lfstsTyAt(전세형 여부), bassMtRntchrgSe(월임대료 구분).
# 인증키는 환경변수 MYHOME_API_KEY로만 받는다(GitHub Secret).
MYHOME_API = "https://apis.data.go.kr/1613000/HWSPR02/rsdtRcritNtcList"
MYHOME_REGIONS = {"11": "서울", "41": "경기"}
MYHOME_LIST_URL = ("https://www.myhome.go.kr/hws/portal/sch/"
                   "selectRsdtRcritNtcListView.do")


def _first(item: dict, keys: tuple[str, ...]) -> str:
    for k in keys:
        v = item.get(k)
        if v not in (None, ""):
            return str(v).strip()
    return ""


def _myhome_items(payload) -> list[dict]:
    """공공데이터포털 표준 응답에서 공고 항목 목록을 꺼낸다."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []
    # 오류 응답이면 메시지를 올려 실패로 기록한다(키는 포함되지 않는다).
    header = ((payload.get("response") or {}).get("header")
              or payload.get("header") or {})
    code = str(header.get("resultCode", "")).strip()
    if code and code not in ("00", "0", "000", "NORMAL_CODE"):
        raise RuntimeError(
            f"마이홈 API 오류 {code}: {header.get('resultMsg', '')}"[:160])
    body = (payload.get("response") or {}).get("body") or payload.get("body") \
        or payload
    if not isinstance(body, dict):
        return []
    # 실제 응답은 response→body→item 이다(표준 items 래퍼가 없음).
    items = body.get("item", body.get("items"))
    if isinstance(items, dict) and "item" in items:
        items = items.get("item")
    if isinstance(items, dict):
        return [items]
    if isinstance(items, list):
        return [x for x in items if isinstance(x, dict)]
    return []


def parse_myhome(payload, region: str) -> list[dict]:
    """API 응답 JSON을 공고 형식으로 바꾼다. 마감 지난 공고는 제외."""
    out = []
    for item in _myhome_items(payload):
        title = _first(item, ("pblancNm", "rcritPblancNm", "noticeNm",
                              "hsmpNm", "title"))
        if not title:
            continue
        kind = _first(item, ("suplyTyNm", "suplyTy")) or "공공임대"
        house_ty = _first(item, ("houseTyNm", "houseTy"))
        if house_ty and house_ty not in kind:
            # 주택유형(아파트/연립/다세대 등)을 유형에 붙여 빌라 제외에 쓴다.
            kind = f"{kind}·{house_ty}"
        posted = _first(item, ("rcritPblancDe", "pblancDe",
                               "registDe", "frstRegistDe", "pblancDt"))
        # 접수 시작일 후보(beginDe 등). 문서 표가 비어 폭넓게 받는다.
        start = _first(item, ("beginDe", "rcritBeginDe", "applyBeginDe",
                              "prsntmBeginDe", "rceptBeginDe",
                              "reqstBeginDe", "pblancBeginDe", "beginDt"))
        deadline = _first(item, ("endDe", "rcritEndDe", "prsntmEndDe",
                                 "applyEndDe", "closDe", "pblancEndDe",
                                 "rcritClosDe", "endDt", "closDt"))
        # 날짜 필드를 못 찾으면 버리지 않는다(API는 진행 중 공고 위주).
        if (posted or deadline) and not still_relevant(
                posted, deadline, keep_days=60):
            continue
        link = _first(item, ("pcUrl", "url", "detailUrl", "pblancUrl",
                             "linkUrl", "mobileUrl"))
        if not link.startswith("http"):
            link = MYHOME_LIST_URL
        status = _first(item, ("pblancSttusNm", "sttusNm", "status")) \
            or "공고중"
        s_d, e_d = parse_date(start), parse_date(deadline)
        if not s_d or (e_d and s_d > e_d):
            start = ""  # 날짜가 아니거나 시작>마감이면 버린다
        n = notice("마이홈", kind, title, region,
                   posted, deadline, status, link, start=start)
        # 기본임대보증금/기본월임대료와 전용면적 필드(문서 표가 비어
        # 후보명을 폭넓게 받는다). 값 단위는 원으로 본다.
        dep = _won(_first(item, ("bassRentGtn", "rentGtn", "bassGtn",
                                 "imprty", "deposit")))
        rent = _won(_first(item, ("bassMtRntchrg", "mtRntchrg",
                                  "bassMtRent", "monthlyRent")))
        area_v = _first(item, ("prvuseAr", "suplyPrvuseAr", "exclusiveAr",
                               "dedicatedAr", "ar", "suplyAr"))
        area_m = re.search(r"\d+(?:\.\d+)?", area_v or "")
        ty = _first(item, ("stleNm", "houseStleNm", "tyNm"))
        bits = []
        if dep:
            bits.append(f"보증금 {fmt_won(dep)}")
        if rent:
            bits.append(f"월 {fmt_won(rent)}")
        if bits or area_m or ty:
            summarize_units(n, [{"주택형": ty,
                                 "전용면적": area_m.group(0) if area_m else "",
                                 "가격": " · ".join(bits)}])
        out.append(n)
    return out


MYHOME_TIMEOUT = 15          # 호출 1회 타임아웃(초)
MYHOME_ATTEMPTS = 3          # 페이지당 최대 시도(백오프 2초, 4초)
MYHOME_BUDGET = 100          # 마이홈 전체 시간 상한(초)
MYHOME_KEEP_HOURS = 72       # 실패 시 이전 공고를 유지할 최대 나이


def _myhome_fetch_json(url: str, region: str, deadline: float):
    """재시도하며 JSON 응답을 받는다. 오류에 URL(인증키)을 넣지 않는다."""
    last = "TimeoutError"
    for attempt in range(MYHOME_ATTEMPTS):
        remain = deadline - time.monotonic()
        if remain <= 1:
            break
        try:
            text = fetch(url, timeout=max(1, min(MYHOME_TIMEOUT, int(remain))),
                         retries=0)
            return json.loads(text)
        except ValueError:
            last = "JSON 아님"
        except Exception as e:  # URLError/타임아웃 등 일시 장애로 본다
            last = type(e).__name__
        if attempt < MYHOME_ATTEMPTS - 1:
            wait = min(2 * (attempt + 1), max(0, deadline - time.monotonic()))
            if wait > 0:
                time.sleep(wait)
    raise RuntimeError(f"마이홈 API 호출 실패({region}): {last}")


def _previous_myhome(region: str) -> tuple[list[dict], str | None]:
    """이전 실행의 마이홈 공고 중 아직 유효한 것.

    data/notices.json을 먼저 보고, 그 실행이 마이홈 실패로 공고가 이미
    빠진 상태면 data/history/의 최근 파일까지 거슬러 올라가 마지막으로
    성공한 수집분을 찾는다. (실패 실행이 notices.json을 덮어써 유지할
    공고 자체가 사라지는 경우를 막는다.)
    기준 시각은 마이홈이 마지막으로 성공(또는 부분 성공)한 수집 시각이며
    MYHOME_KEEP_HOURS를 넘으면 유지하지 않는다. 유지가 반복돼도 기준
    시각이 갱신되지 않으므로 오래된 공고가 무한히 남지 않는다.
    """
    candidates = [ROOT / "data" / "notices.json"]
    try:
        candidates += sorted((ROOT / "data" / "history").glob("*.json"),
                             reverse=True)
    except Exception:
        pass
    for path in candidates:
        items, base = _previous_myhome_from(path, region)
        if items:
            return items, base
    return [], None


def _previous_myhome_from(path, region: str) -> tuple[list[dict], str | None]:
    try:
        prev = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return [], None
    entry = next((s for s in prev.get("소스상태", [])
                  if s.get("소스") == "마이홈"), {})
    base = entry.get("이전수집시각") or (
        prev.get("수집시각") if entry.get("상태") in ("성공", "부분 성공")
        else None)
    if not base:
        return [], None
    try:
        base_dt = datetime.strptime(base, "%Y-%m-%d %H:%M KST") \
            .replace(tzinfo=KST)
    except (ValueError, TypeError):
        return [], None
    if datetime.now(KST) - base_dt > timedelta(hours=MYHOME_KEEP_HOURS):
        return [], None
    out = []
    for n in prev.get("공고", []):
        if n.get("기관") != "마이홈" or n.get("지역") != region:
            continue
        dl = parse_date(n.get("마감일", ""))
        if dl and dl < TODAY:  # 마감 지난 공고는 유지하지 않는다
            continue
        kept = {k: v for k, v in n.items() if not k.startswith("_")}
        for field in ("기관", "유형", "공고명", "지역", "게시일",
                      "접수시작일", "마감일",
                      "상태", "링크", "평형", "가격", "상세"):
            kept.setdefault(field, "")
        out.append(kept)
    return out, base


def crawl_myhome() -> list[dict]:
    key = os.environ.get("MYHOME_API_KEY", "").strip()
    if not key:
        raise RuntimeError("MYHOME_API_KEY 미설정 — GitHub Secret 등록 필요")
    SOURCE_DIAG.pop("마이홈", None)
    SOURCE_PARTIAL.pop("마이홈", None)
    # 공공데이터포털 키는 인코딩/디코딩 두 형태가 발급된다. 이미
    # 퍼센트 인코딩된 키는 그대로, 아니면 인코딩해서 넣는다.
    key_q = key if "%" in key else urllib.parse.quote(key, safe="")
    deadline = time.monotonic() + MYHOME_BUDGET
    out: list[dict] = []
    ok_regions: list[str] = []
    failures: list[str] = []
    kept_prev = 0
    base_time: str | None = None
    for brtc, region in MYHOME_REGIONS.items():
        region_items: list[dict] = []
        try:
            for page_no in range(1, 11):
                q = urllib.parse.urlencode({
                    "brtcCode": brtc, "numOfRows": 100, "pageNo": page_no,
                    "_type": "json",
                })
                url = f"{MYHOME_API}?serviceKey={key_q}&{q}"
                payload = _myhome_fetch_json(url, region, deadline)
                raw = _myhome_items(payload)  # API 오류 코드면 예외
                items = parse_myhome(payload, region)
                region_items.extend(items)
                body = ((payload.get("response") or {}).get("body")
                        if isinstance(payload, dict) else None) or {}
                header = ((payload.get("response") or {}).get("header")
                          if isinstance(payload, dict) else None) or {}
                diag = (f"{region} totalCount={body.get('totalCount')} "
                        f"원본={len(raw)}건 유지={len(items)}건 "
                        f"resultCode={header.get('resultCode')} "
                        f"resultMsg={header.get('resultMsg')}")
                if raw:
                    diag += f" 필드={','.join(sorted(raw[0]))[:300]}"
                SOURCE_DIAG["마이홈"] = (SOURCE_DIAG.get("마이홈", "")
                                        + " | " + diag).strip(" |")
                if len(raw) < 100:
                    break
            ok_regions.append(region)
            out.extend(region_items)
        except Exception as e:
            # 한 지역 실패가 다른 지역 결과를 버리지 않게 격리한다.
            # 중간 페이지까지 받은 공고는 살리고, 없으면 이전 공고로 메운다.
            failures.append(str(e)[:120])
            if region_items:
                out.extend(region_items)
            else:
                prev_items, base = _previous_myhome(region)
                if prev_items:
                    out.extend(prev_items)
                    kept_prev += len(prev_items)
                    base_time = base_time or base
    if failures:
        if not out:
            raise RuntimeError(" / ".join(failures))
        reason = " / ".join(failures)
        if kept_prev:
            reason += f" — 이전 공고 {kept_prev}건 유지"
        SOURCE_PARTIAL["마이홈"] = {
            "상태": "부분 성공" if ok_regions else "실패·이전 유지",
            "이유": reason[:300],
        }
        if base_time:
            SOURCE_PARTIAL["마이홈"]["이전수집시각"] = base_time
    return out


# ---------------------------------------------------------------- HUG
# 안심전세포털 든든전세주택. 공지사항 사전안내에 회차·일정·지역별
# 호수가 있고, 모집공고 페이지에 공고문 PDF와 주택 목록 조회가 있다.
HUG_NOTICE_LIST = "https://khug.or.kr/jeonse/web/s07/s070301.jsp"
HUG_APPLY = "https://khug.or.kr/jeonse/web/s07/s070102.jsp"
_HUG_TYPES = ("아파트", "다세대주택", "연립주택", "오피스텔", "빌라",
              "다가구주택", "단독주택")


def parse_hug_notice(text: str) -> dict:
    """사전안내 본문 → 회차·지역별 호수·접수기간. 못 찾으면 빈 값."""
    out = {"회차": "", "호수": {}, "접수시작일": "", "마감일": ""}
    m = re.search(r"제\s*(\d+)\s*차\s*입주자\s*모집공고", text)
    if m:
        out["회차"] = m.group(1)
    m = re.search(r"공고호수\s*:\s*[\d,]+\s*호\s*\(([^)]*)\)", text)
    if m:
        for region, cnt in re.findall(r"(서울|경기|인천|부산)\s*([\d,]+)\s*호",
                                      m.group(1)):
            out["호수"][region] = int(cnt.replace(",", ""))
    m = re.search(
        r"공고일정\s*:\s*'?(\d{2})\.(\d{1,2})\.(\d{1,2})[^~]*~"
        r"\s*'?(\d{2})\.(\d{1,2})\.(\d{1,2})", text)
    if m:
        y1, mo1, d1, y2, mo2, d2 = (int(x) for x in m.groups())
        out["접수시작일"] = f"{2000 + y1:04d}-{mo1:02d}-{d1:02d}"
        out["마감일"] = f"{2000 + y2:04d}-{mo2:02d}-{d2:02d}"
    return out


def hug_types_from_text(text: str) -> list[str]:
    """공고문 첫머리의 매입 주택유형 목록을 뽑는다.

    예: "HUG가 다세대·연립·오피스텔(주거용)·아파트를 매입하여"
    → [다세대주택, 연립주택, 오피스텔, 아파트] (표기 정규화).
    아파트가 없는 회차는 이 목록에도 아파트가 없어야 제외된다.
    """
    m = re.search(r"HUG가\s*([가-힣·\(\)\s]+?)(?:를|을)\s*매입", text)
    if not m:
        return []
    raw = m.group(1)
    found = []
    for kw, norm in (("아파트", "아파트"), ("다세대", "다세대주택"),
                     ("연립", "연립주택"), ("오피스텔", "오피스텔"),
                     ("다가구", "다가구주택"), ("단독", "단독주택"),
                     ("빌라", "빌라")):
        if kw in raw and norm not in found:
            found.append(norm)
    return found


def _hug_houses(sido: str, order: str) -> list[list[str]]:
    """주택 목록 조회 1페이지(10건). order 01=낮은가격순, 02=높은가격순."""
    page = fetch_post(HUG_APPLY, {
        "view_Count": "Y", "CMB_SIDO": sido, "sbGugun": "ALL",
        "BJAMT": "ALL", "BJAREA": "ALL", "BJORDER": order,
    }, referer=HUG_APPLY, encoding="euc-kr")
    # 번호, 공고일자, 청약 접수기간, 시도, 시군구, 주소, 주택유형,
    # 매입유형, 전용면적, 임대보증금액, 신청자수
    return [c for _, c in table_rows(page)
            if len(c) >= 11 and c[0].isdigit()]


def crawl_hug() -> list[dict]:
    page = fetch(HUG_NOTICE_LIST)
    target = None
    # 목록 행에 </tr>가 없어 table_rows로 못 읽는다. 링크에서 직접 뽑는다.
    for article_id, title, posted in re.findall(
            r'articleId=(\d+)\s*"[^>]*>([^<]+)</a>\s*</td>\s*'
            r'<td class="data">([\d-]+)</td>', page):
        title = clean(title)
        if ("든든전세주택" in title and "입주자모집공고" in title
                and "경쟁률" not in title):
            target = (title, posted, article_id)
            break  # 목록은 최신순 — 가장 최근 회차만 본다
    if not target:
        return []
    _, posted, article_id = target
    detail = fetch(f"{HUG_NOTICE_LIST}?mode=S&currentPage=1"
                   f"&articleId={article_id}")
    info = parse_hug_notice(page_text(detail))
    counts = {r: info["호수"].get(r, 0) for r in ("서울", "경기")}
    deadline = parse_date(info["마감일"])
    if not info["회차"] or not any(counts.values()):
        return []
    if deadline and deadline < TODAY:
        return []  # 접수 마감된 회차는 내리지 않는다

    # 주택유형 구성: 공고문 PDF의 매입 유형 목록 + 주택 목록 표본.
    # 예외 없이 기존 필터(is_non_apartment_only)를 적용하므로 유형에
    # 아파트가 없으면 collect()에서 제외된다.
    types: list[str] = []
    deposits: dict[str, tuple[int, int]] = {}
    for region, sido in (("서울", "01"), ("경기", "07")):
        if not counts[region]:
            continue
        lows = _hug_houses(sido, "01")
        time.sleep(0.3)
        highs = _hug_houses(sido, "02")
        time.sleep(0.3)
        for row in lows + highs:
            if row[6] and row[6] not in types:
                types.append(row[6])
        lo = _won(lows[0][9]) if lows else None
        hi = _won(highs[0][9]) if highs else None
        if lo and hi:
            deposits[region] = (lo, hi)
    try:
        apply_page = fetch(HUG_APPLY)
        m = re.search(r'href="([^"]*jeonse_notice_[^"]*\.pdf)"', apply_page)
        if m:
            pdf_url = urllib.parse.urljoin(HUG_APPLY, m.group(1))
            text = _pdf_text(fetch_bytes(pdf_url, referer=HUG_APPLY))
            for t in hug_types_from_text(text):
                if t not in types:
                    types.append(t)
    except Exception as e:  # PDF를 못 읽어도 주택 목록 표본으로 판정
        print(f"[경고] HUG 공고문 PDF 확인 실패: {e}", file=sys.stderr)

    kind = "든든전세주택" + ("·" + "·".join(types) if types else "")
    region = "·".join(r for r in ("서울", "경기") if counts[r])
    start = info["접수시작일"]
    status = ("접수중" if parse_date(start) and parse_date(start) <= TODAY
              else "공고중")
    title = (f"든든전세주택 제{info['회차']}차 입주자모집공고 "
             f"({'·'.join(f'{r} {counts[r]}호' for r in ('서울', '경기') if counts[r])})")
    n = notice("HUG", kind, title, region, start or posted,
               info["마감일"], status, HUG_APPLY, start=start)
    n["평형"] = " · ".join(f"{r} {counts[r]}호"
                           for r in ("서울", "경기") if counts[r])
    price_parts = [f"{r} 보증금 {fmt_won(lo)}~{fmt_won(hi)}"
                   for r, (lo, hi) in deposits.items()]
    n["가격"] = (" / ".join(price_parts) + " (시세 90% 이하)"
                 if price_parts else "보증금 시세 90% 이하")
    n["상세"] = [{"주택형": r, "전용면적": "",
                  "가격": f"보증금 {fmt_won(lo)}~{fmt_won(hi)}"}
                 for r, (lo, hi) in deposits.items()]
    return [n]


SOURCE_DIAG: dict[str, str] = {}
# 소스가 부분적으로만 성공했을 때 collect()가 상태 표기에 반영한다.
SOURCE_PARTIAL: dict[str, dict] = {}

SOURCES = [
    ("LH 임대", lambda: crawl_lh(1026, "임대")),
    ("LH 분양", lambda: crawl_lh(1027, "분양")),
    ("GH", crawl_gh),
    ("SH", crawl_sh),
    ("청약홈", crawl_applyhome),
    ("마이홈", crawl_myhome),
    ("HUG", crawl_hug),
]


def _drop_superseded(notices: list[dict]) -> list[dict]:
    """정정공고가 있으면 같은 공고의 원본은 뺀다."""
    def key(title: str) -> str:
        t = re.sub(r"\[?정정공고\]?", "", title)
        return re.sub(r"공고$", "", _norm_title(t))

    corrected = {(n["기관"], key(n["공고명"]))
                 for n in notices if "정정" in n["공고명"]}
    return [n for n in notices
            if "정정" in n["공고명"]
            or (n["기관"], key(n["공고명"])) not in corrected]


def _dedupe_cross_source(notices: list[dict]) -> list[dict]:
    """마이홈이 LH 등 원기관 공고를 다시 실어 생기는 중복을 합친다.

    같은 지역·마감일(없으면 게시일)에 제목이 같으면 같은 공고로 보고,
    원기관 행(직접 신청 링크·접수 상태)을 남긴다. 남긴 행에 평형·가격이
    비어 있으면 중복 행(주로 마이홈)의 값을 가져온다.

    마이홈은 원기관 공고를 옮겨 실으며 제목 표기가 조금씩 다르다
    (예: "[정정공고]2026 하남시 장기전세 예비입주자 모집공고" ↔
    "2026년 하남시 장기전세주택 예비입주자 모집 정정공고"). 한쪽이
    마이홈일 때만 정정·모집 같은 꼬리말과 표기 차이를 지운 제목으로
    비교한다. 청약홈↔LH처럼 신청 경로가 다른 원기관끼리는 제목이
    정확히 같을 때만 합친다.
    """
    def exact_title(n: dict) -> str:
        return re.sub(r"[^0-9A-Za-z가-힣]", "", n["공고명"])

    def loose_title(n: dict) -> str:
        t = n["공고명"]
        t = re.sub(r"\[?정정공고\]?|\(정정\)", "", t)
        t = re.sub(r"(\d{4})년", r"\1", t)
        t = t.replace("장기전세주택", "장기전세").replace("지구", "")
        t = re.sub(r"(예비입주자|입주자)?\s*모집(공고)?$", "", t.strip())
        t = re.sub(r"공고$", "", t.strip())
        return re.sub(r"[^0-9A-Za-z가-힣]", "", t)

    def same(a: dict, b: dict) -> bool:
        if a["지역"] != b["지역"]:
            return False
        if (a["마감일"] or a["게시일"]) != (b["마감일"] or b["게시일"]):
            return False
        if exact_title(a) == exact_title(b):
            return True
        if "마이홈" in (a["기관"], b["기관"]):
            return loose_title(a) == loose_title(b)
        return False

    kept: list[dict] = []
    for n in notices:
        cur = next((k for k in kept if same(k, n)), None)
        if cur is None:
            kept.append(n)
            continue
        # 마이홈 행보다 원기관 행을 우선한다.
        primary, dup = (n, cur) if cur["기관"] == "마이홈" and n["기관"] != "마이홈" else (cur, n)
        for field in ("평형", "가격", "상세", "접수시작일"):
            if not primary.get(field) and dup.get(field):
                primary[field] = dup[field]
        kept[kept.index(cur)] = primary
    return kept


def notice_sort_key(n: dict, today: date | None = None) -> tuple:
    """공고 정렬 키: 접수중(마감 빠른 순) → 접수 시작 전(시작 빠른 순)
    → 시작일 모름(마감 빠른 순) → 마감 지남."""
    today = today or TODAY
    start = parse_date(n.get("접수시작일", ""))
    end = parse_date(n.get("마감일", ""))
    posted = n.get("게시일", "")
    if end is not None and end < today:
        return (3, end.isoformat(), "", posted)
    if start is not None and start <= today:
        return (0, end.isoformat() if end else "9999-12-31", "", posted)
    if start is not None:  # 접수 시작 전
        return (1, start.isoformat(),
                end.isoformat() if end else "9999-12-31", posted)
    return (2, end.isoformat() if end else "9999-12-31", "", posted)


def sort_notices(notices: list[dict], today: date | None = None) -> None:
    notices.sort(key=lambda n: notice_sort_key(n, today))


def collect() -> tuple[list[dict], list[dict]]:
    notices, report = [], []
    seen = set()
    for name, fn in SOURCES:
        started = time.time()
        try:
            items = fn()
            kept = excluded = newlywed_excluded = 0
            for it in items:
                if is_non_apartment_only(it):
                    excluded += 1
                    continue
                if is_newlywed_only_title(it):
                    newlywed_excluded += 1
                    print(f"[제외] 신혼·다자녀 전용: {it['기관']} "
                          f"{it['공고명']}")
                    continue
                if is_ineligible_only_title(it):
                    newlywed_excluded += 1
                    print(f"[제외] 신청불가·비아파트 전용 유형: "
                          f"{it['기관']} {it['공고명']}")
                    continue
                key = (it["기관"], it["공고명"], it["게시일"])
                if key in seen:
                    continue
                seen.add(key)
                notices.append(it)
                kept += 1
            entry = {"소스": name, "상태": "성공", "수집": kept,
                     "초": round(time.time() - started, 1)}
            partial = SOURCE_PARTIAL.get(name)
            if partial:
                entry["상태"] = partial["상태"]
                entry["이유"] = partial["이유"]
                if partial.get("이전수집시각"):
                    entry["이전수집시각"] = partial["이전수집시각"]
            if excluded:
                entry["빌라제외"] = excluded
                print(f"[제외] {name}: 빌라·연립·다세대·오피스텔 {excluded}건")
            if newlywed_excluded:
                entry["신혼제외"] = newlywed_excluded
            if (kept == 0 or partial) and SOURCE_DIAG.get(name):
                entry["진단"] = SOURCE_DIAG[name][:500]
            report.append(entry)
            print(f"[{entry['상태']}] {name}: {kept}건")
        except Exception as e:  # 한 소스 실패가 전체를 죽이면 안 된다
            report.append({"소스": name, "상태": "실패",
                           "이유": f"{type(e).__name__}: {e}"[:200],
                           "초": round(time.time() - started, 1)})
            print(f"[실패] {name}: {type(e).__name__}: {e}", file=sys.stderr)
    notices = _dedupe_cross_source(_drop_superseded(notices))
    for n in notices:
        n.setdefault("접수시작일", "")
    sort_notices(notices)
    started = time.time()
    try:
        stats = enrich_from_attachments(notices)
        # 공고문 본문이 다세대·다가구·연립·빌라·오피스텔 전용이거나
        # 신혼·예비신혼·한부모 전용으로 확인된 공고 제외
        villa_docs = [n for n in notices
                      if n.get("_주택유형판정") == "비아파트전용"]
        newlywed_docs = [n for n in notices
                         if n.get("_계층판정") in ("신혼전용", "전용계층")
                         and n not in villa_docs]
        if villa_docs or newlywed_docs:
            drop = {id(n) for n in villa_docs + newlywed_docs}
            notices = [n for n in notices if id(n) not in drop]
            for n in villa_docs:
                print(f"[제외] 공고문 주택유형: {n['기관']} {n['공고명']}")
            for n in newlywed_docs:
                print(f"[제외] 공고문 신혼·한부모 전용: {n['기관']} "
                      f"{n['공고명']}")
        for n in notices:
            n.pop("_주택유형판정", None)
            n.pop("_계층판정", None)
        if stats["대상"] or villa_docs or newlywed_docs:
            entry = {"소스": "공고문", "상태": "성공",
                     "수집": stats["채움"],
                     "초": round(time.time() - started, 1)}
            if villa_docs:
                entry["빌라제외"] = len(villa_docs)
            if newlywed_docs:
                entry["신혼제외"] = len(newlywed_docs)
            report.append(entry)
            print(f"[공고문] 대상 {stats['대상']}건 중 {stats['채움']}건 채움 "
                  f"(다운로드 {stats['다운로드']}, 캐시 {stats['캐시']}, "
                  f"실패 {stats['실패']}, 빌라제외 {len(villa_docs)}, "
                  f"신혼제외 {len(newlywed_docs)})")
    except Exception as e:  # 첨부 파싱 실패가 전체 수집을 죽이면 안 된다
        print(f"[경고] 첨부 공고문 파싱 실패: {e}", file=sys.stderr)
        for n in notices:
            n.pop("_첨부", None)
            n.pop("_주택유형판정", None)
            n.pop("_계층판정", None)
    # 공고문 파싱으로 접수시작일이 채워졌을 수 있어 최종 순서로 다시 정렬
    sort_notices(notices)
    return notices, report


def save(notices: list[dict], report: list[dict], now: datetime) -> None:
    payload = {
        "수집시각": now.strftime("%Y-%m-%d %H:%M KST"),
        "건수": len(notices),
        "소스상태": report,
        "공고": notices,
    }
    (ROOT / "data").mkdir(exist_ok=True)
    (ROOT / "data" / "history").mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    (ROOT / "data" / "notices.json").write_text(text, encoding="utf-8")
    day = now.strftime("%Y-%m-%d")
    (ROOT / "data" / "history" / f"{day}.json").write_text(text, encoding="utf-8")


def build_site(notices: list[dict], report: list[dict], now: datetime) -> None:
    template = (ROOT / "template.html").read_text(encoding="utf-8")
    data_json = json.dumps(
        {"수집시각": now.strftime("%Y-%m-%d %H:%M KST"),
         "소스상태": report, "공고": notices},
        ensure_ascii=False)
    page = template.replace("__DATA_JSON__", data_json)
    (ROOT / "index.html").write_text(page, encoding="utf-8")
    site = ROOT / "_site"
    site.mkdir(exist_ok=True)
    (site / "index.html").write_text(page, encoding="utf-8")
    senior_template = ROOT / "senior_template.html"
    if senior_template.exists():
        senior_page = senior_template.read_text(encoding="utf-8").replace(
            "__DATA_JSON__", data_json)
        (ROOT / "senior.html").write_text(senior_page, encoding="utf-8")
        senior_site = site / "senior"
        senior_site.mkdir(exist_ok=True)
        (senior_site / "index.html").write_text(senior_page, encoding="utf-8")


def main() -> int:
    now = datetime.now(KST)
    notices, report = collect()
    if not notices and all(r["상태"] == "실패" for r in report):
        print("모든 소스 실패 — 기존 데이터를 유지합니다.", file=sys.stderr)
        return 1
    save(notices, report, now)
    build_site(notices, report, now)
    print(f"총 {len(notices)}건 저장, index.html 생성 ({now:%Y-%m-%d %H:%M KST})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
