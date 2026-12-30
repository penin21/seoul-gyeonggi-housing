# 서울·경기 청약 공고 모음

서울·경기 청약 공고를 1시간마다 모아 웹페이지로 보여주는 무료 프로젝트입니다.
GitHub 공개 저장소 + Actions(스케줄 실행) + Pages(호스팅)만 사용합니다.

## 구조

```
crawler.py                  수집기 (표준 라이브러리 + PDF용 pypdf 선택)
template.html               웹페이지 템플릿 (외부 CDN 없음)
index.html                  생성된 웹페이지 (로컬 미리보기용)
_site/index.html            GitHub Pages 배포용
data/notices.json           현재 공고 목록
data/attach_cache.json      첨부 공고문 파싱 결과 캐시
data/history/YYYY-MM-DD.json  날짜별 스냅샷 (KST)
.github/workflows/crawl.yml 1시간마다 수집 → 변경 시 커밋 → Pages 배포
```

## 수집 소스

| 소스 | 주소 | 상태 |
|---|---|---|
| LH청약플러스 임대 | apply.lh.or.kr (mi=1026) | 동작. 서울·경기 + 지역 표기가 '전국'이어도 제목상 서울·경기인 공고 포함 |
| LH청약플러스 분양 | apply.lh.or.kr (mi=1027) | 동작. 정정공고가 있으면 원본은 제외 |
| GH 경기주택도시공사 | gh.or.kr 분양/임대 공고 게시판 | 동작. 청약센터(apply.gh.or.kr) 목록은 직접 접근 시 404라 공사 게시판 사용, 분류=주택만, 상세 본문에서 접수 마감일 추출, 마감 지난 공고 제외 |
| SH인터넷청약 | i-sh.co.kr/app 유형별 목록 11종 + 공고및공지 게시판 | 동작. 전부 서울. 게시판 모집공고 상세에서 마감일 보완, 유형 목록에 없는 모집공고도 추가 |
| 청약홈 APT 분양·잔여세대 | applyhome.co.kr | 동작. 공급지역=서울/경기로 나눠 조회하고 페이지를 넘기며 마감 전 공고만 수집. 잔여세대(무순위·임의공급·불법행위 재공급) 별도 목록도 함께 수집 |
| HUG 든든전세주택 | khug.or.kr/jeonse | 동작. 공지사항 사전안내에서 회차·접수기간·지역별 호수, 공고문 PDF·주택 목록에서 주택유형·보증금 범위를 읽어 서울·경기 물량을 1건으로 표시. 빌라·오피스텔 전용 제외 필터 동일 적용(아파트 섞인 회차만 유지) |
| 마이홈포털 | 공공데이터포털 API (apis.data.go.kr/1613000/HWSPR02/rsdtRcritNtcList) | 사이트 직접 접속은 서버가 연결을 끊어(2026-12-15 확인) 공식 API 사용. 서울(brtcCode=11)·경기(41)만 조회. 인증키는 환경변수 `MYHOME_API_KEY`로만 받으며, 없으면 실패로 기록하고 건너뜀 |

한 소스가 실패해도 나머지는 계속 수집하고, 실패 이유는 `data/notices.json`의
`소스상태`에 기록됩니다. 중복 제거 키는 기관+공고명+게시일입니다.
인천(iH)과 서울·경기 외 지역은 제외합니다.

## 로컬 실행

```bash
python3 crawler.py        # 수집 + data 저장 + index.html 생성
open index.html           # 브라우저로 확인 (또는 파일 더블클릭)
```

Python 3.10 이상이면 됩니다. 첨부 PDF 공고문을 읽으려면 무료
라이브러리 pypdf가 필요하고(`pip install pypdf`), 없으면 PDF 첨부만
건너뛰고 나머지는 정상 동작합니다. GitHub Actions에서는 워크플로가
자동으로 설치합니다.

## GitHub에 올리는 법

1. GitHub에서 새 **공개(Public)** 저장소를 만듭니다. 이름 예: `housing-notices`
   (README 추가 옵션은 끄세요.)
2. 이 폴더에서:

   ```bash
   git remote add origin https://github.com/penin21/housing-notices.git
   git branch -M main
   git push -u origin main
   ```

3. 저장소 **Settings → Pages → Build and deployment → Source**를
   **GitHub Actions**로 설정합니다.
4. **Actions** 탭에서 워크플로를 한 번 수동 실행(Run workflow)해 확인합니다.
   이후 매시간 자동 실행되고, 페이지는
   `https://penin21.github.io/housing-notices/` 에서 열립니다.

주의: 공개 저장소이므로 개인정보·비밀번호·토큰을 코드에 넣지 마세요.
이 프로젝트는 공개 공고 목록만 수집합니다.

## 마이홈 API 인증키 등록

마이홈 공고는 공공데이터포털 API로 수집합니다. 키가 없어도 나머지
소스는 정상 동작하고, 마이홈만 실패로 표시됩니다.

1. [공공데이터포털 마이홈 API](https://www.data.go.kr/data/15108420/openapi.do)
   에서 활용신청해 인증키를 발급받습니다(무료, 자동승인).
2. GitHub 저장소 **Settings → Secrets and variables → Actions →
   New repository secret**에서 이름 `MYHOME_API_KEY`, 값에 발급받은
   인증키를 넣어 저장합니다. 키를 코드나 채팅에 적지 마세요.
3. Actions 탭에서 워크플로를 수동 실행하면 마이홈 수집이 시작됩니다.

로컬에서 테스트할 때는 `MYHOME_API_KEY=발급키 python3 crawler.py`처럼
환경변수로만 넘기세요.


## 평형·가격 표시

각 공고 아래 "평형·가격" 버튼을 누르면 주택형별 전용면적과 가격
(분양가 또는 임대보증금·월임대료)이 아코디언으로 펼쳐진다.
LH·청약홈은 상세 페이지 표에서, 마이홈은 API의 기본임대보증금·
기본월임대료 필드에서 가져온다. 평형·가격이 비어 있는 공고는 첨부
공고문(pdf·hwpx·hwp)과 공급주택목록(xlsx)을 내려받아 표·패턴으로
읽어 채운다(특정 공고 값을 하드코딩하지 않는 범용 파서). 결과는
`data/attach_cache.json`에 캐시해 같은 파일을 매시간 다시 받지
않는다. 배포용 HWP(ViewText 암호화)와 이미지 PDF처럼 읽을 수 없는
첨부는 이유를 캐시에 기록하고 "공고문 확인 필요"로 남긴다.
주택형 이름(59형 등)과 전용면적(㎡)은 구분해 적는다.
