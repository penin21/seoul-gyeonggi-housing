"""HUG 든든전세 파싱·필터 테스트. 실행: python3 -m unittest discover tests"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from crawler import hug_types_from_text, is_non_apartment_only, parse_hug_notice


class HugNoticeParseTest(unittest.TestCase):
    def test_13th_pre_notice(self):
        # 2026-12-23 HUG 공지사항 사전안내 실제 문구
        text = ("<든든전세주택 제13차 입주자모집공고 사전안내> "
                "ㅁ 공고호수 : 900호(서울446호, 인천311호, 경기142호, 부산1호) "
                "ㅁ 공고일정 : '26.12.30(수) ~ '27.1.8(금) "
                "ㅁ 입주자격 : 공고일기준 무주택세대구성원")
        info = parse_hug_notice(text)
        self.assertEqual(info["회차"], "13")
        self.assertEqual(info["호수"]["서울"], 446)
        self.assertEqual(info["호수"]["경기"], 142)
        self.assertEqual(info["접수시작일"], "2026-12-30")
        self.assertEqual(info["마감일"], "2027-01-08")


class HugFilterTest(unittest.TestCase):
    """HUG도 예외 없이 동일 필터: 아파트 섞이면 유지, 없으면 제외."""

    def _notice(self, types):
        return {"공고명": "든든전세주택 제13차 입주자모집공고 (서울 446호·경기 142호)",
                "유형": "든든전세주택·" + "·".join(types)}

    def test_types_from_doc_with_apartment(self):
        # 제13차 공고문 첫 문장
        types = hug_types_from_text(
            "든든전세주택은 HUG가 다세대·연립·오피스텔(주거용)·아파트를 "
            "매입하여 무주택세대주 및 구성원에게 임대하는 주택입니다.")
        self.assertIn("아파트", types)
        self.assertFalse(is_non_apartment_only(self._notice(types)))

    def test_types_from_doc_without_apartment_excluded(self):
        types = hug_types_from_text(
            "든든전세주택은 HUG가 다세대·연립·오피스텔(주거용)을 "
            "매입하여 무주택세대주 및 구성원에게 임대하는 주택입니다.")
        self.assertNotIn("아파트", types)
        self.assertTrue(is_non_apartment_only(self._notice(types)))

    def test_house_list_types_only_non_apartment_excluded(self):
        self.assertTrue(is_non_apartment_only(
            self._notice(["다세대주택", "오피스텔(주거용)"])))

    def test_house_list_types_with_apartment_kept(self):
        self.assertFalse(is_non_apartment_only(
            self._notice(["다세대주택", "오피스텔(주거용)", "아파트"])))


if __name__ == "__main__":
    unittest.main()
