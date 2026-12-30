"""평형·가격 추출 단위 테스트. 실행: python3 -m unittest discover tests"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import crawler  # noqa: E402

LH_TABLE = """
<table><tr><th>주택형</th><th>전용면적(㎡)</th><th>세대수</th>
<th>금회공급 세대수 (예비자 포함)</th><th>임대보증금(원)</th>
<th>월임대료(원)</th><th>인터넷청약</th></tr>
<tr><td>51형</td><td>51.37</td><td>284</td><td>30</td>
<td>201,430,000</td><td>0</td><td>청약신청전</td></tr>
<tr><td>59.6300A</td><td>59.63</td><td>90</td><td>90</td>
<td>공고문 확인</td><td>공고문 확인</td><td>청약신청전</td></tr></table>
"""

AH_TABLE = """
<table><tr><th>주택형</th><th>공급금액(최고가 기준)</th><th>2순위 청약금</th></tr>
<tr><td>051.0000A</td><td>40,534</td><td>청약통장</td></tr>
<tr><td>059.0000A</td><td>46,665</td><td></td></tr></table>
"""


class TestDetail(unittest.TestCase):
    def test_lh_table(self):
        n = crawler.notice("LH", "장기전세", "공고", "경기", "", "", "", "")
        crawler.summarize_units(n, crawler.units_from_tables(LH_TABLE))
        self.assertIn("51형(전용 51.37㎡)", n["평형"])
        self.assertIn("59A형(전용 59.63㎡)", n["평형"])
        self.assertIn("보증금 2억 143만원", n["가격"])

    def test_applyhome_manwon(self):
        units = crawler.units_from_tables(AH_TABLE)
        self.assertEqual(units[0]["주택형"], "51A형")
        self.assertIn("분양가 4억 534만원", units[0]["가격"])

    def test_lh_sale_cheonwon(self):
        # LH 평균분양가격(원) 표에 천원 값(502,000)이 들어간 경우:
        # 만원으로 읽으면 50억이 되므로 면적당 가격으로 천원 판정
        table = """
        <table><tr><th>주택형</th><th>전용면적(㎡)</th><th>세대수</th>
        <th>평균분양가격(원)</th></tr>
        <tr><td>59.0000A</td><td>59.98</td><td>146</td><td>502,000</td></tr>
        <tr><td>84.0000A</td><td>84.77</td><td>98</td><td>700,000</td></tr>
        </table>"""
        units = crawler.units_from_tables(table)
        self.assertEqual(units[0]["가격"], "분양가 5억 200만원")
        self.assertEqual(units[1]["가격"], "분양가 7억원")

    def test_sale_unit_inference(self):
        infer = crawler._infer_sale_won
        self.assertEqual(infer(502_000_000, 59.98), 502_000_000)  # 원
        self.assertEqual(infer(502_000, 59.98), 502_000_000)      # 천원
        self.assertEqual(infer(50_200, 59.98), 502_000_000)       # 만원
        self.assertEqual(infer(138_000, 84.0), 1_380_000_000)     # 서울 만원
        # 영등포자이 디그니티 59형 183,400만원: 천원으로 오판하면
        # 1억 8,340만원으로 표시되던 오류 (2026-12-28 지적)
        self.assertEqual(infer(183_400, 59.0), 1_834_000_000)
        self.assertEqual(infer(239_400, 84.0), 2_394_000_000)
        # 디에이치 반포124 59형 244,760만원도 같은 오류였다
        self.assertEqual(infer(244_760, 59.0), 2_447_600_000)
        self.assertEqual(infer(502_000, None), 502_000_000)
        self.assertEqual(infer(50_200, None), 502_000_000)
        self.assertIsNone(infer(0, 59.98))

    def test_text_fallback(self):
        n = crawler.notice("GH", "임대·분양", "(구리)장기전세 모집", "경기",
                           "", "", "", "")
        crawler.detail_from_text(
            n, "모집 단지 안내 첨부파일 대곡역두산위브(34형)_모집공고.hwp "
               "임대보증금 308,935,000원 월임대료 없음")
        self.assertIn("34형", n["평형"])
        self.assertIn("보증금 3억 893만원", n["가격"])

    def test_myhome_fields(self):
        from datetime import date, timedelta
        future = (date.today() + timedelta(days=10)).strftime("%Y%m%d")
        payload = {"response": {"header": {"resultCode": "00"}, "body": {
            "item": [{"pblancNm": "서울 행복주택 공고", "suplyTyNm": "행복주택",
                      "houseTyNm": "아파트", "endDe": future,
                      "bassRentGtn": "39600000", "bassMtRntchrg": "165000",
                      "prvuseAr": "16.98"}],
            "totalCount": 1}}}
        out = crawler.parse_myhome(payload, "서울")
        self.assertIn("전용 16.98㎡", out[0]["평형"])
        self.assertIn("보증금 3,960만원", out[0]["가격"])
        self.assertIn("월 16만원", out[0]["가격"])


if __name__ == "__main__":
    unittest.main()
