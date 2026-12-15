#!/usr/bin/env python3
"""서울·경기 청약 공고 수집기.

표준 라이브러리만 사용한다. 소스별로 파서를 분리했고, 한 소스가 실패해도
나머지는 계속 수집한다. 결과는 data/notices.json 과
data/history/YYYY-MM-DD.json (KST) 에 저장하고, 정적 index.html 을 생성한다.

수집 대상 (서울·경기만, 인천 iH 제외):
  - LH청약플러스 임대 공고 목록 (mi=1026), 분양 공고 목록 (mi=1027)
  - GH 경기주택도시공사 분양/임대 공고 게시판 (gh.or.kr)
    ※ GH주택청약·임대센터(apply.gh.or.kr) 공고 목록은 직접 접근 시
      타임아웃/404가 발생해, 같은 공고가 올라오는 공사 게시판을 쓴다.
  - SH인터넷청약 유형별 공고 목록 (i-sh.co.kr/app)
  - 청약홈 APT 분양 공고 목록 (applyhome.co.kr)
  - 마이홈포털 (myhome.go.kr) — 접속 실패 시 건너뜀
"""
from __future__ import annotations

import html as html_lib
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
KST = timezone(timedelta(hours=9))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
TIMEOUT = 25


def fetch(url: str, referer: str | None = None) -> str:
    headers = {"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
    try:
        return raw.decode(charset)
    except (UnicodeDecodeError, LookupError):
        return raw.decode("utf-8", errors="ignore")


def clean(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", " ", fragment)
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def table_rows(page: str) -> list[tuple[str, list[str]]]:
    """(행 HTML, 셀 텍스트 목록) 목록을 돌려준다."""
    rows = []
    for row_html in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S | re.I):
        cells = [clean(c) for c in
                 re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, re.S | re.I)]
        if cells:
            rows.append((row_html, cells))
    return rows


def norm_date(s: str) -> str:
    """2026.12.14 / 26.12.14 / 2026-12-14 -> 2026-12-14. 실패하면 원본."""
    s = (s or "").strip()
    m = re.match(r"(\d{2,4})[.\-/](\d{1,2})[.\-/](\d{1,2})", s)
    if not m:
        return s
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if y < 100:
        y += 2000
    return f"{y:04d}-{mo:02d}-{d:02d}"


def notice(org, kind, title, region, posted, deadline, status, link):
    return {
        "기관": org, "유형": kind, "공고명": title, "지역": region,
        "게시일": norm_date(posted), "마감일": norm_date(deadline),
        "상태": status, "링크": link,
    }


# ---------------------------------------------------------------- LH
def crawl_lh(mi: int, label: str) -> list[dict]:
    url = f"https://apply.lh.or.kr/lhapply/apply/wt/wrtanc/selectWrtancList.do?mi={mi}"
    page = fetch(url)
    out = []
    for row_html, cells in table_rows(page):
        # 번호, 유형, 공고명, 지역, 첨부, 게시일, 마감일, 상태, 조회수
        if len(cells) < 8 or not cells[0].isdigit():
            continue
        region = cells[3]
        if "서울" not in region and "경기" not in region:
            continue
        title = re.sub(r"\s*\d+일전\s*$", "", cells[2]).strip()
        link = url
        m = re.search(
            r'class="wrtancInfoBtn"[^>]*data-id1="(\d+)"|'
            r'data-id1="(\d+)" data-id2="(\d*)" data-id3="(\d*)" data-id4="(\d*)" class="wrtancInfoBtn"',
            row_html)
        m2 = re.search(
            r'data-id1="(\d+)" data-id2="(\d*)" data-id3="(\d*)" data-id4="(\d*)"',
            row_html)
        if m2:
            pan, sys_cd, upp, ais = m2.groups()
            link = ("https://apply.lh.or.kr/lhapply/apply/wt/wrtanc/"
                    f"selectWrtancInfo.do?panId={pan}&ccrCnntSysDsCd={sys_cd}"
                    f"&uppAisTpCd={upp}&aisTpCd={ais}&mi={mi}")
        out.append(notice("LH", cells[1] or label, title,
                          "서울" if "서울" in region else "경기",
                          cells[5], cells[6], cells[7], link))
    return out


# ---------------------------------------------------------------- GH
def crawl_gh() -> list[dict]:
    url = "https://www.gh.or.kr/gh/announcement-of-salerental001.do"
    page = fetch(url)
    out = []
    for row_html, cells in table_rows(page):
        # 번호, 분류, 제목, 담당부서, 등록일, 조회수, 첨부
        if len(cells) < 5 or not cells[0].isdigit():
            continue
        if cells[1] != "주택":  # 택지·상가 제외
            continue
        title = cells[2]
        link = url
        m = re.search(r'href="([^"]*announcement-of-salerental001\.do[^"]*)"', row_html)
        if m:
            href = html_lib.unescape(m.group(1))
            link = href if href.startswith("http") else "https://www.gh.or.kr" + href
        out.append(notice("GH", "임대·분양", title, "경기",
                          cells[4], "", "공고중", link))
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


def crawl_sh() -> list[dict]:
    out = []
    for ty, path in SH_TYPES:
        url = (f"https://www.i-sh.co.kr/app/lay2/program/{path}"
               f"/appNoti/appUser_list.do?splyTy={ty}")
        page = fetch(url)
        kind = "임대"
        t = re.search(r"<title>(.*?)</title>", page, re.S)
        if t:
            parts = [p.strip() for p in clean(t.group(1)).split(">")]
            # SH인터넷청약시스템 > 주택임대 > 장기전세주택 > 인터넷 청약
            if len(parts) >= 3:
                kind = parts[2]
        for row_html, cells in table_rows(page):
            # 번호, 공고명, 공급호수, 공고일자, 진행상태
            if len(cells) < 5 or not cells[0].isdigit():
                continue
            out.append(notice("SH", kind, cells[1], "서울",
                              cells[3], "", cells[4], url))
        time.sleep(0.5)
    return out


# ---------------------------------------------------------------- 청약홈
def crawl_applyhome() -> list[dict]:
    url = "https://www.applyhome.co.kr/ai/aia/selectAPTLttotPblancListView.do"
    page = fetch(url)
    out = []
    for row_html, cells in table_rows(page):
        # 지역, 주택구분, 분양/임대, 주택명, 시공사, 문의처, 모집공고일,
        # 청약기간, 당첨자발표, ...
        if len(cells) < 8 or cells[0] not in ("서울", "경기"):
            continue
        period = cells[7]
        deadline = period.split("~")[-1].strip() if "~" in period else ""
        out.append(notice("청약홈", f"{cells[1]} {cells[2]}", cells[3],
                          cells[0], cells[6], deadline, "공고중", url))
    return out


# ---------------------------------------------------------------- 마이홈
def crawl_myhome() -> list[dict]:
    # 마이홈포털은 자동 접속 시 연결이 끊기는 경우가 잦다.
    # 실패하면 호출 쪽에서 기록하고 건너뛴다.
    url = "https://www.myhome.go.kr/hws/portal/main/getMgtMainPage.do"
    page = fetch(url)
    out = []
    for row_html, cells in table_rows(page):
        joined = " ".join(cells)
        if ("서울" in joined or "경기" in joined) and "공고" in joined:
            region = "서울" if "서울" in joined else "경기"
            out.append(notice("마이홈", "공공임대·분양", cells[0][:120],
                              region, "", "", "공고중", url))
    return out


SOURCES = [
    ("LH 임대", lambda: crawl_lh(1026, "임대")),
    ("LH 분양", lambda: crawl_lh(1027, "분양")),
    ("GH", crawl_gh),
    ("SH", crawl_sh),
    ("청약홈", crawl_applyhome),
    ("마이홈", crawl_myhome),
]


def collect() -> tuple[list[dict], list[dict]]:
    notices, report = [], []
    seen = set()
    for name, fn in SOURCES:
        started = time.time()
        try:
            items = fn()
            kept = 0
            for it in items:
                key = (it["기관"], it["공고명"], it["게시일"])
                if key in seen:
                    continue
                seen.add(key)
                notices.append(it)
                kept += 1
            report.append({"소스": name, "상태": "성공", "수집": kept,
                           "초": round(time.time() - started, 1)})
            print(f"[성공] {name}: {kept}건")
        except Exception as e:  # 한 소스 실패가 전체를 죽이면 안 된다
            report.append({"소스": name, "상태": "실패",
                           "이유": f"{type(e).__name__}: {e}"[:200],
                           "초": round(time.time() - started, 1)})
            print(f"[실패] {name}: {type(e).__name__}: {e}", file=sys.stderr)
    notices.sort(key=lambda n: (n["마감일"] or "9999", n["게시일"]), reverse=False)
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
