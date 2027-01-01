import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from crawler import (_sh_board_is_housing, housing_type_verdict,
                     is_ineligible_only_title, is_newlywed_only_title,
                     is_non_apartment_only, is_villa, newlywed_only_verdict,
                     parse_myhome)


def n(title, kind="임대"):
    return {"공고명": title, "유형": kind}


class VillaFilterTest(unittest.TestCase):
    def test_title_terms(self):
        self.assertTrue(is_villa(n("행복빌라 입주자 모집공고")))
        self.assertTrue(is_villa(n("○○연립주택 예비입주자 모집")))
        self.assertTrue(is_villa(n("다세대주택 매입임대 입주자 모집")))
        self.assertTrue(is_villa(n("[다세대] 청년 매입임대 모집")))

    def test_kind_terms(self):
        self.assertTrue(is_villa(n("청년 매입임대 모집", "매입임대·다세대")))
        self.assertTrue(is_villa(n("입주자 모집", "연립주택")))

    def test_officetel_only_excluded(self):
        self.assertTrue(is_non_apartment_only(
            n("화성동탄2 C-27블록 오피스텔 분양광고", "분양주택")))
        self.assertTrue(is_non_apartment_only(
            n("입주자 모집", "오피스텔")))
        self.assertTrue(is_non_apartment_only(
            n("청년 임대 모집", "임대·오피스텔")))

    def test_mixed_apartment_kept(self):
        self.assertFalse(is_non_apartment_only(
            n("아파트·오피스텔 분양공고", "분양주택")))
        self.assertFalse(is_non_apartment_only(
            n("분양공고", "아파트·오피스텔")))
        self.assertFalse(is_villa(n("아파트·빌라 매입임대 입주자 모집")))
        self.assertFalse(is_villa(n("아파트 및 연립주택 입주자 모집")))
        self.assertFalse(is_villa(n("매입임대 모집", "매입임대·아파트·다세대")))

    def test_apartment_names_kept(self):
        self.assertFalse(is_villa(n("힐스테이트 빌리지 입주자 모집")))
        self.assertFalse(is_villa(n("더샵 빌라트 분양공고")))
        self.assertFalse(is_villa(n("과천주암 행복주택 입주자 모집", "행복주택")))

    def test_myhome_house_type(self):
        payload = {"response": {"header": {"resultCode": "00"},
                                "body": {"item": [
            {"pblancNm": "청년 매입임대 모집", "suplyTyNm": "매입임대",
             "houseTyNm": "다세대", "pcUrl": "https://example.com/1"},
            {"pblancNm": "행복주택 모집", "suplyTyNm": "행복주택",
             "houseTyNm": "아파트", "pcUrl": "https://example.com/2"},
        ]}}}
        items = parse_myhome(payload, "서울")
        self.assertEqual([is_villa(i) for i in items], [True, False])


class DocHousingTypeTest(unittest.TestCase):
    def test_villa_only_from_doc(self):
        # GH 기존주택 매입임대 공고문의 실제 문장
        text = ("공사가 다세대 ․ 다가구주택 등을 매입하여 개보수 후 "
                "시세보다 저렴하게 임대하는 제도입니다.")
        self.assertEqual(housing_type_verdict(text), "비아파트전용")

    def test_mixed_apartment_kept(self):
        text = "공사가 다세대·다가구 및 아파트 등을 매입하여 임대합니다."
        self.assertEqual(housing_type_verdict(text), "아파트포함")

    def test_eligibility_mention_ignored(self):
        text = ("※ 단, 다가구 등 매입임대주택 기 입주자는 신청대상에서 "
                "제외됩니다. 행복주택 입주자를 모집합니다.")
        self.assertEqual(housing_type_verdict(text), "")

    def test_supply_table_row(self):
        self.assertEqual(
            housing_type_verdict("공급대상 주택은 연립주택 30세대입니다."),
            "비아파트전용")
        self.assertEqual(
            housing_type_verdict("주택유형 : 아파트"), "아파트포함")

    def test_officetel_only_from_doc(self):
        self.assertEqual(
            housing_type_verdict("공급대상은 오피스텔 120실입니다."),
            "비아파트전용")
        self.assertEqual(
            housing_type_verdict("주택유형 : 오피스텔"), "비아파트전용")

    def test_officetel_mixed_apartment_kept(self):
        self.assertEqual(
            housing_type_verdict("아파트 500세대와 오피스텔 100실을 공급합니다."),
            "아파트포함")
        self.assertEqual(
            housing_type_verdict(
                "오피스텔 100실을 분양합니다.\n아파트 500세대를 공급합니다."),
            "아파트포함")

    def test_unknown_kept(self):
        self.assertEqual(housing_type_verdict("입주자 모집공고입니다."), "")


class NewlywedOnlyTest(unittest.TestCase):
    def test_title(self):
        self.assertTrue(is_newlywed_only_title(
            n("과천주암 C2블록 신혼희망타운 행복주택 입주자 모집공고",
              "행복주택(신혼희망)")))
        self.assertTrue(is_newlywed_only_title(
            n("동작구 신혼부부(수요자맞춤형)주택 잔여세대 입주자 모집 공고")))
        self.assertFalse(is_newlywed_only_title(
            n("청년·신혼부부 행복주택 입주자 모집")))
        self.assertFalse(is_newlywed_only_title(
            n("부천시 행복주택 예비입주자 모집공고", "행복주택")))

    def test_title_myhome_excluded_layers(self):
        # 마이홈 전세임대 수시모집 3건 (미혼인 사용자는 해당 없음)
        for title in ("2026 다자녀 전세임대 입주자 수시모집 공고",
                      "2026년 신혼·신생아 전세임대 I 입주자 수시모집 공고",
                      "2026년 신혼·신생아 전세임대Ⅱ 입주자 수시모집 공고"):
            self.assertTrue(is_newlywed_only_title(n(title, "전세임대")),
                            title)

    def test_title_priority_mention_kept(self):
        # 일반 분양 공고 안의 특별공급·우선공급 언급은 제외하지 않는다
        self.assertFalse(is_newlywed_only_title(
            n("○○아파트 입주자모집공고(다자녀 특별공급 포함)", "민영 분양주택")))
        self.assertFalse(is_newlywed_only_title(
            n("○○아파트 신혼부부 특별공급 입주자모집공고", "민영 분양주택")))
        self.assertFalse(is_newlywed_only_title(
            n("국민임대주택 입주자 모집공고(다자녀 우선공급)", "국민임대")))

    def test_title_mixed_layers_kept(self):
        self.assertFalse(is_newlywed_only_title(
            n("청년·다자녀 전세임대 입주자 모집", "전세임대")))
        self.assertFalse(is_newlywed_only_title(
            n("일반·신혼 전세임대 입주자 모집", "전세임대")))

    def test_doc_newlywed_only(self):
        # 과천주암 공고문의 공급 계층 문장 구조
        text = ("이 주택은 다음 중 하나에 해당하는 사람에게 공급됩니다.\n"
                "1) 신혼부부 : 혼인기간이 7년 이내인 사람\n"
                "2) 예비신혼부부 : 입주 전까지 혼인사실을 증명할 수 있는 사람\n"
                "3) 한부모가족 : 6세이하 자녀를 둔 한부모인 사람\n"
                "신청자격은 신혼부부·한부모가족 계층 요건을 모두 갖춘 자")
        self.assertEqual(newlywed_only_verdict(text), "신혼전용")

    def test_doc_mixed_layers_kept(self):
        text = ("행복주택은 청년·신혼부부·한부모가족·고령자 계층에게 "
                "공급됩니다. 청년 계층 신청자격은 만 19세 이상 39세 이하")
        self.assertEqual(newlywed_only_verdict(text), "타계층포함")

    def test_doc_priority_mention_kept(self):
        # 분양: 신혼부부 특별공급이 있어도 일반공급이 있으면 유지
        text = ("신혼부부 특별공급 신청자격은 혼인기간 7년 이내입니다.\n"
                "일반공급 신청자격은 무주택세대구성원입니다.")
        self.assertEqual(newlywed_only_verdict(text), "타계층포함")

    def test_doc_unknown(self):
        self.assertEqual(newlywed_only_verdict("입주자 모집공고입니다."), "")


class IneligibleOnlyTest(unittest.TestCase):
    """2026-12-17 공고문 확인 후 추가한 신청불가·비아파트 전용 규칙."""

    def test_title_dedicated_types(self):
        self.assertTrue(is_ineligible_only_title(
            n("마곡 이음스테이(도전숙) 입주자 모집 공고", "임대")))
        self.assertTrue(is_ineligible_only_title(
            n("[토지임대부 사회주택] 옥류서원 입주자 모집 공고문", "임대")))
        self.assertTrue(is_ineligible_only_title(
            n("(유니버설하우징협동조합) 토지임대부 사회주택 화곡 입주자 모집",
              "임대")))
        self.assertTrue(is_ineligible_only_title(
            n("2026-2차 신내의료안심주택 잔여세대 모집공고", "임대")))

    def test_title_local_youth_priority(self):
        # 안양 연고 필수라 서울 거주·과천 직장인 사용자는 신청 불가
        self.assertTrue(is_ineligible_only_title(n(
            "안양시 청년임대주택(행복주택) 예비입주자(우선공급) 모집공고"
            "(삼신6차,비산초교)", "행복주택·아파트")))
        self.assertFalse(is_ineligible_only_title(n(
            "과천시 청년임대주택(행복주택) 예비입주자(우선공급) 모집공고",
            "행복주택·아파트")))
        self.assertFalse(is_ineligible_only_title(n(
            "20261207_부천시 행복주택 예비입주자 모집공고", "행복주택")))

    def test_doc_detached_house_use(self):
        text = "○ 용  도 : 단독주택(다가구주택 – 9호), 근린생활시설"
        self.assertEqual(housing_type_verdict(text), "비아파트전용")

    def test_doc_existing_small_housing(self):
        # 집주인임대: 민간소유주택 위탁 + 아파트 언급 없음 + 전용 40㎡ 미만
        text = ("집주인 임대주택은 민간소유주택을 LH에 위탁하여 "
                "재임대하는 유형입니다.")
        units = [{"주택형": "", "전용면적": "18.07~36.11", "가격": ""}]
        self.assertEqual(housing_type_verdict(text, units), "비아파트전용")
        # 전용면적이 크거나 아파트가 언급되면 제외하지 않는다
        big = [{"주택형": "", "전용면적": "59.9", "가격": ""}]
        self.assertEqual(housing_type_verdict(text, big), "")
        self.assertEqual(
            housing_type_verdict(text + " 아파트 단지를 공급합니다.", units),
            "아파트포함")

    def test_doc_specialized_youth_oneroom(self):
        text = "특화형 매입임대주택[청년] 입주자 모집공고 204호 원룸"
        units = [{"주택형": "", "전용면적": "31.14~37.68", "가격": ""}]
        self.assertEqual(housing_type_verdict(text, units), "비아파트전용")

    def test_doc_zero_supply_for_single_household(self):
        # 김포 여기家 6차: 장애인 1호·아동양육 1호·1인가구 0호
        text = ("장애인가구 [공급호수] 1호\n아동양육가구 [공급호수] 1호\n"
                "1인 가구 [공급호수] 0호")
        self.assertEqual(newlywed_only_verdict(text), "전용계층")
        text2 = text.replace("0호", "2호")
        self.assertNotEqual(newlywed_only_verdict(text2), "전용계층")


class ShBoardHousingTest(unittest.TestCase):
    def test_non_housing_board_notice_excluded(self):
        # 2027-01-01 수집본에 섞인 SH 비주택 모집공고
        self.assertFalse(_sh_board_is_housing(
            "2027년 매력일자리(홈코디 주거상담가 인큐베이팅) "
            "신규 참여자 모집공고"))

    def test_housing_board_notices_kept(self):
        for title in (
                "[청년형] 특화형 매입임대주택 입주자 모집 공고",
                "제9차 장기전세주택2(미리내집) 입주자 모집 공고",
                "[토지지원 사회주택]유니버설디자인하우스_창동 "
                "입주자 모집 공고"):
            self.assertTrue(_sh_board_is_housing(title), title)


if __name__ == "__main__":
    unittest.main()
