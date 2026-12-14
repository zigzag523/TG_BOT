from __future__ import annotations

import unittest

from modules.card_advisor import build_description_draft, review_card


class CardAdvisorStage84Tests(unittest.TestCase):
    def test_review_reports_structure_and_does_not_claim_external_ai(self):
        result = review_card({"id": "item-1", "name": "TEST", "price": 100, "status": "EXPIRED", "description": ""})
        codes = {issue["code"] for issue in result["issues"]}
        self.assertIn("title_caps", codes)
        self.assertIn("description_empty", codes)
        self.assertIn("status_attention", codes)
        self.assertEqual(result["engine"], "local_rules_v2")
        self.assertIn("Внешняя AI-модель не используется", result["disclaimer"])

    def test_review_scores_substantive_content_not_only_description_length(self):
        generic = review_card({"id": "a", "name": "Полезный игровой предмет для аккаунта", "price": 100,
                               "description": "Отличный вариант для каждого покупателя. " * 8})
        informative = review_card({"id": "b", "name": "Игровой аккаунт с набором предметов", "price": 100,
                                   "description": "В комплект входит игровой аккаунт с указанными предметами. "
                                                  "Передача выполняется после оплаты в течение 10 минут. "
                                                  "Совместимость зависит от региона и версии игры. "
                                                  "По вопросам использования доступна поддержка."})
        self.assertIn("description_no_content_coverage", {issue["code"] for issue in generic["issues"]})
        self.assertGreater(informative["content_coverage_count"], generic["content_coverage_count"])
        self.assertGreater(informative["score"], generic["score"])

    def test_generic_marketing_cannot_receive_a_high_content_score(self):
        result = review_card({
            "id": "generic", "name": "Лучший товар для каждого покупателя", "price": 100,
            "description": ("Отличный вариант, лучший выбор. Высокое качество, без проблем. "
                            "Пишите в ЛС, не пожалеете. Быстро и качественно. " * 5),
        })
        codes = {issue["code"] for issue in result["issues"]}
        self.assertIn("description_generic_marketing", codes)
        self.assertIn("description_no_concrete_facts", codes)
        self.assertLessEqual(result["score"], 55)
        self.assertEqual(result["fact_signal_count"], 0)

    def test_fact_signals_count_real_details_and_match_title_to_description(self):
        result = review_card({
            "id": "specific", "name": "Игровой аккаунт с набором предметов", "price": 100,
            "description": (
                "В комплект входит игровой аккаунт с указанными предметами. "
                "Передача выполняется после оплаты в течение 10 минут. "
                "Совместимость зависит от региона Европа и версии 2.4. "
                "По вопросам использования доступна поддержка."
            ),
        })
        self.assertGreaterEqual(result["fact_signal_count"], 3)
        self.assertGreater(result["title_description_overlap"], 0)
        self.assertGreater(result["score"], 55)

    def test_description_draft_contains_only_existing_and_seller_facts(self):
        draft = build_description_draft("Первоначальное описание.", "Передача происходит автоматически.\nПоддержка 24 часа.")
        self.assertIn("Первоначальное описание.", draft)
        self.assertIn("Передача происходит автоматически.", draft)
        self.assertIn("Поддержка 24 часа.", draft)
        self.assertNotIn("гарантия 100%", draft.lower())

    def test_description_draft_rejects_missing_or_duplicate_facts(self):
        with self.assertRaises(ValueError):
            build_description_draft("", " ")
        with self.assertRaises(ValueError):
            build_description_draft("Есть доставка", "Есть доставка")


if __name__ == "__main__":
    unittest.main()
