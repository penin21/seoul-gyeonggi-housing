#!/usr/bin/env python3
"""서울·경기 청약 공고 수집기.

표준 라이브러리만 사용한다. 소스별로 파서를 분리했고, 한 소스가 실패해도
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
"""
from __future__ import annotations

import html as html_lib
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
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
        except (http.client.RemoteDisconnected, TimeoutError,
                urllib.error.URLError) as e:
            last_exc = e
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
    raise last_exc  # type: ignore[misc]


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


def extract_deadline(text: str, posted: date | None = None) -> str:
    """상세 본문에서 접수 마감일(YYYY-MM-DD)을 찾는다. 못 찾으면 ''."""
    for kw in _DEADLINE_KEYWORDS:
        start = 0
        while True:
            i = text.find(kw, start)
            if i < 0:
                break
            segment = text[i:i + 220]
            # 다음 항목(□, ■, 당첨자발표 등)이 나오면 거기서 끊는다
            cut = re.search(r"[□■]|당첨자\s*발표|서류\s*제출|계약\s*체결", segment[10:])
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
                    dates.append(date(y, mo, d))
                except ValueError:
                    continue
            if dates:
                return max(dates).isoformat()
            start = i + len(kw)
    return ""


def notice(org, kind, title, region, posted, deadline, status, link):
    return {
        "기관": org, "유형": kind, "공고명": title, "지역": region,
        "게시일": norm_date(posted), "마감일": norm_date(deadline),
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
    if len(vals) == 1:
        return fmt_won(vals[0])
    return f"{fmt_won(vals[0])}~{fmt_won(vals[-1])}"


def summarize_units(n: dict, units: list[dict]) -> None:
    """주택형별 상세 목록으로 평형·가격 요약을 채운다."""
    seen, uniq = set(), []
    for u in units:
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
                w = _won(cells[c_price])
                # 청약홈 공급금액은 만원 단위 표기
                if w and w < 1_000_000:
                    w *= 10_000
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
                         r"(?:\s*[~∼-]\s*(\d+(?:\.\d+)?))?\s*㎡", text):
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



def fetch_details(jobs: list[tuple[str, str, str]]) -> list[tuple[str, str, list]]:
    """(링크, referer, 게시일) -> (마감일, 본문텍스트, 주택형별상세) 병렬 조회."""
    def one(job):
        link, referer, posted = job
        try:
            detail = fetch(link, referer=referer)
            text = page_text(detail)
            return (extract_deadline(text, parse_date(posted)), text,
                    units_from_tables(detail))
        except Exception as e:
            print(f"[경고] 상세 실패 {link[:60]}: {e}", file=sys.stderr)
            return "", "", []
    if not jobs:
        return []
    with ThreadPoolExecutor(max_workers=6) as ex:
        return list(ex.map(one, jobs))


def fetch_deadlines(jobs: list[tuple[str, str, str]]) -> list[str]:
    return [d for d, _, _ in fetch_details(jobs)]


# 빌라(연립·다세대)만 나온 공고 제외. 아파트와 섞인 공고는 남긴다.
# 유형은 분류값이라 그대로 보고, 공고명은 "빌리지/빌라트" 같은
# 아파트 단지명 오탐을 피한다.
_VILLA_KIND = ("빌라", "연립", "다세대")
_VILLA_TITLE = re.compile(
    r"빌라(?!지|트)|연립주택|다세대주택|연립(?=[\s\(\)\[\]·,]|$)|다세대(?=[\s\(\)\[\]·,]|$)")


def is_villa(n: dict) -> bool:
    kind, title = n.get("유형", ""), n.get("공고명", "")
    if "아파트" in kind or "아파트" in title:
        return False  # 아파트가 섞인 공고는 유지
    if any(k in kind for k in _VILLA_KIND):
        return True
    return bool(_VILLA_TITLE.search(title))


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
    for n, (_, text, units) in zip(out, details):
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
    for (title, posted, link), (deadline, text, units) in zip(candidates,
                                                              details):
        if not still_relevant(posted, deadline, keep_days=14):
            continue  # 마감 지난 공고 제외 (마감일 미확인분은 2주만 유지)
        n = notice("GH", "임대·분양", title, "경기",
                   posted, deadline, "공고중", link)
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
        for (title, posted, link), (deadline, text, units) in zip(
                board_items, details):
            if not still_relevant(posted, deadline, keep_days=30):
                continue
            matched = None
            for it in out:
                if _title_similar(title, it["공고명"]):
                    matched = it
                    break
            if matched is not None:
                if deadline and not matched["마감일"]:
                    matched["마감일"] = deadline
                matched["링크"] = link  # 공고문 상세로 연결
                target = matched
            else:
                target = notice("SH", _sh_kind(title), title, "서울",
                                posted, deadline, "공고중", link)
                out.append(target)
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
                deadline = period.split("~")[-1].strip() if "~" in period else ""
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
                                  detail_url))
            if not page_has_open:
                break  # 이 페이지가 전부 마감이면 다음 페이지도 마감
            time.sleep(0.3)
    # 상세의 공급금액표(주택형=전용면적, 공급금액 만원 단위)에서 채운다.
    details = fetch_details([(n["링크"], base, n["게시일"]) for n in out])
    for n, (_, text, units) in zip(out, details):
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
        posted = _first(item, ("rcritPblancDe", "pblancDe", "beginDe",
                               "registDe", "frstRegistDe", "pblancBeginDe",
                               "rcritBeginDe", "beginDt", "pblancDt"))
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
        n = notice("마이홈", kind, title, region,
                   posted, deadline, status, link)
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


def crawl_myhome() -> list[dict]:
    key = os.environ.get("MYHOME_API_KEY", "").strip()
    if not key:
        raise RuntimeError("MYHOME_API_KEY 미설정 — GitHub Secret 등록 필요")
    # 공공데이터포털 키는 인코딩/디코딩 두 형태가 발급된다. 이미
    # 퍼센트 인코딩된 키는 그대로, 아니면 인코딩해서 넣는다.
    key_q = key if "%" in key else urllib.parse.quote(key, safe="")
    out = []
    for brtc, region in MYHOME_REGIONS.items():
        for page_no in range(1, 11):
            q = urllib.parse.urlencode({
                "brtcCode": brtc, "numOfRows": 100, "pageNo": page_no,
                "_type": "json",
            })
            url = f"{MYHOME_API}?serviceKey={key_q}&{q}"
            try:
                text = fetch(url, timeout=20)
            except Exception as e:
                # URL(인증키 포함)이 오류 메시지에 새지 않게 한다.
                raise RuntimeError(
                    f"마이홈 API 호출 실패({region}): {type(e).__name__}"
                ) from None
            try:
                payload = json.loads(text)
            except ValueError:
                raise RuntimeError(
                    f"마이홈 API 응답이 JSON이 아님({region})") from None
            raw = _myhome_items(payload)
            items = parse_myhome(payload, region)
            out.extend(items)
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
            if len(_myhome_items(payload)) < 100:
                break
    return out


SOURCE_DIAG: dict[str, str] = {}

SOURCES = [
    ("LH 임대", lambda: crawl_lh(1026, "임대")),
    ("LH 분양", lambda: crawl_lh(1027, "분양")),
    ("GH", crawl_gh),
    ("SH", crawl_sh),
    ("청약홈", crawl_applyhome),
    ("마이홈", crawl_myhome),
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


def collect() -> tuple[list[dict], list[dict]]:
    notices, report = [], []
    seen = set()
    for name, fn in SOURCES:
        started = time.time()
        try:
            items = fn()
            kept = excluded = 0
            for it in items:
                if is_villa(it):
                    excluded += 1
                    continue
                key = (it["기관"], it["공고명"], it["게시일"])
                if key in seen:
                    continue
                seen.add(key)
                notices.append(it)
                kept += 1
            entry = {"소스": name, "상태": "성공", "수집": kept,
                     "초": round(time.time() - started, 1)}
            if excluded:
                entry["빌라제외"] = excluded
                print(f"[제외] {name}: 빌라·연립·다세대 {excluded}건")
            if kept == 0 and SOURCE_DIAG.get(name):
                entry["진단"] = SOURCE_DIAG[name][:500]
            report.append(entry)
            print(f"[성공] {name}: {kept}건")
        except Exception as e:  # 한 소스 실패가 전체를 죽이면 안 된다
            report.append({"소스": name, "상태": "실패",
                           "이유": f"{type(e).__name__}: {e}"[:200],
                           "초": round(time.time() - started, 1)})
            print(f"[실패] {name}: {type(e).__name__}: {e}", file=sys.stderr)
    notices = _drop_superseded(notices)
    notices.sort(key=lambda n: (n["마감일"] or "9999", n["게시일"]))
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
