"""공고 정렬 단위 테스트. 실행: python3 -m unittest discover tests

정렬 규칙: 접수중(마감 빠른 순) → 접수 시작 전(시작 빠른 순)
→ 시작일 모름(마감 빠른 순) → 마감 지남.
"""
import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import crawler  # noqa: E402

TODAY = date(2026, 12, 31)


def notice(name, start="", end="", posted="2026-12-20"):
    return {"공고명": name, "접수시작일": start, "마감일": end,
            "게시일": posted}


class TestNoticeSort(unittest.TestCase):
    def test_group_order(self):
        notices = [
            notice("마감지남", "2026-12-21", "2026-12-23"),
            notice("시작모름", "", "2027-01-05"),
            notice("시작전D-4", "2027-01-04", "2027-01-05"),
            notice("접수중", "2026-12-31", "2027-01-06"),
            notice("시작전D-1", "2027-01-01", "2027-01-02"),
        ]
        crawler.sort_notices(notices, TODAY)
        self.assertEqual(
            [n["공고명"] for n in notices],
            ["접수중", "시작전D-1", "시작전D-4", "시작모름", "마감지남"])

    def test_open_sorted_by_deadline(self):
        notices = [
            notice("마감늦음", "2026-12-21", "2027-01-10"),
            notice("마감없음", "2026-12-21", ""),
            notice("마감빠름", "2026-12-30", "2027-01-02"),
            notice("오늘시작오늘마감", "2026-12-31", "2026-12-31"),
        ]
        crawler.sort_notices(notices, TODAY)
        self.assertEqual(
            [n["공고명"] for n in notices],
            ["오늘시작오늘마감", "마감빠름", "마감늦음", "마감없음"])

    def test_upcoming_sorted_by_start_then_deadline(self):
        notices = [
            notice("같은시작늦은마감", "2027-01-04", "2027-01-06"),
            notice("같은시작빠른마감", "2027-01-04", "2027-01-05"),
            notice("먼저시작", "2027-01-02", "2027-01-20"),
        ]
        crawler.sort_notices(notices, TODAY)
        self.assertEqual(
            [n["공고명"] for n in notices],
            ["먼저시작", "같은시작빠른마감", "같은시작늦은마감"])

    def test_unknown_start_sorted_by_deadline_before_expired(self):
        notices = [
            notice("마감지남", "", "2026-12-30"),
            notice("시작모름마감없음", "", ""),
            notice("시작모름", "", "2027-01-03"),
        ]
        crawler.sort_notices(notices, TODAY)
        self.assertEqual(
            [n["공고명"] for n in notices],
            ["시작모름", "시작모름마감없음", "마감지남"])

    def test_expired_even_if_start_in_future(self):
        # 시작일이 미래여도 마감이 지났으면 맨 아래
        notices = [
            notice("이상한날짜", "2027-01-10", "2026-12-30"),
            notice("접수중", "2026-12-31", "2027-01-06"),
        ]
        crawler.sort_notices(notices, TODAY)
        self.assertEqual([n["공고명"] for n in notices],
                         ["접수중", "이상한날짜"])


if __name__ == "__main__":
    unittest.main()
