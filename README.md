# 서울·경기 청약 공고 모음

서울·경기 청약 공고를 1시간마다 모아 웹페이지로 보여주는 무료 프로젝트입니다.
GitHub 공개 저장소 + Actions(스케줄 실행) + Pages(호스팅)만 사용합니다.

## 구조

```
crawler.py                  수집기 (Python 표준 라이브러리만 사용)
template.html               웹페이지 템플릿 (외부 CDN 없음)
index.html                  생성된 웹페이지 (로컬 미리보기용)
_site/index.html            GitHub Pages 배포용
data/notices.json           현재 공고 목록
data/history/YYYY-MM-DD.json  날짜별 스냅샷 (KST)
.github/workflows/crawl.yml 1시간마다 수집 → 변경 시 커밋 → Pages 배포
```

## 수집 소스

| 소스 | 주소 | 상태 |
|---|---|---|
| LH청약플러스 임대 | apply.lh.or.kr (mi=1026) | 동작. 지역 필드로 서울·경기만 |
| LH청약플러스 분양 | apply.lh.or.kr (mi=1027) | 동작 |
| GH 경기주택도시공사 | gh.or.kr 분양/임대 공고 게시판 | 동작. 청약센터(apply.gh.or.kr) 목록은 직접 접근 시 타임아웃/404라 공사 게시판 사용, 분류=주택만 |
| SH인터넷청약 | i-sh.co.kr/app 유형별 목록 11종 | 동작. 전부 서울 |
| 청약홈 APT 분양 | applyhome.co.kr | 동작. 지역 서울·경기만, 첫 페이지(최근 공고) 기준 |
| 마이홈포털 | myhome.go.kr | 자동 접속 시 연결이 끊겨 실패 기록 후 건너뜀 |

한 소스가 실패해도 나머지는 계속 수집하고, 실패 이유는 `data/notices.json`의
`소스상태`에 기록됩니다. 중복 제거 키는 기관+공고명+게시일입니다.
인천(iH)과 서울·경기 외 지역은 제외합니다.

## 로컬 실행

```bash
python3 crawler.py        # 수집 + data 저장 + index.html 생성
open index.html           # 브라우저로 확인 (또는 파일 더블클릭)
```

Python 3.10 이상이면 되고, 추가 패키지 설치는 필요 없습니다.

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
