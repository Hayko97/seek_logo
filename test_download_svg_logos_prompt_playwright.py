from __future__ import annotations

import unittest

import download_svg_logos_prompt_playwright as logo_prompt


class SearchQueryTests(unittest.TestCase):
    def test_build_search_queries_use_brand_logo_patterns_only(self) -> None:
        queries = logo_prompt.build_search_queries("Acme", "tech")

        self.assertTrue(queries)
        self.assertTrue(all("logo" in query.lower() for query in queries))
        self.assertTrue(all(".svg" not in query.lower() for query in queries))
        self.assertTrue(all(".eps" not in query.lower() for query in queries))
        self.assertTrue(all("filetype:svg" not in query.lower() for query in queries))
        self.assertTrue(all("filetype:eps" not in query.lower() for query in queries))


class BrandLogoIntentTests(unittest.TestCase):
    def test_exact_brand_logo_phrase_is_detected(self) -> None:
        self.assertTrue(logo_prompt.has_brand_logo_intent("Download Acme logo SVG", "Acme"))

    def test_brand_without_logo_keyword_is_not_enough(self) -> None:
        self.assertFalse(logo_prompt.has_brand_logo_intent("Acme vector library", "Acme"))

    def test_other_brand_logo_is_rejected(self) -> None:
        self.assertFalse(logo_prompt.has_brand_logo_intent("Shutterstock logo download", "Acme"))


class CandidateFilteringTests(unittest.TestCase):
    def test_listing_page_rejects_direct_svg_without_exact_brand_logo_intent(self) -> None:
        self.assertFalse(
            logo_prompt.should_consider_candidate_on_page(
                page_url="https://seeklogo.com/search?q=acme",
                candidate_url="https://cdn.example.com/site-logo.svg",
                brand="Acme",
                candidate_text="Download SVG",
            )
        )

    def test_listing_page_accepts_brand_logo_detail_page(self) -> None:
        self.assertTrue(
            logo_prompt.should_consider_candidate_on_page(
                page_url="https://seeklogo.com/search?q=acme",
                candidate_url="https://seeklogo.com/vector-logo/12345/acme-logo",
                brand="Acme",
                candidate_text="Acme logo",
            )
        )

    def test_detail_page_direct_svg_requires_strict_brand_logo_context(self) -> None:
        self.assertFalse(
            logo_prompt.should_consider_candidate_on_page(
                page_url="https://seeklogo.com/vector-logo/12345/acme-logo",
                candidate_url="https://cdn.example.com/download.svg",
                brand="Acme",
                candidate_text="Download SVG",
            )
        )
        self.assertTrue(
            logo_prompt.should_consider_candidate_on_page(
                page_url="https://seeklogo.com/vector-logo/12345/acme-logo",
                candidate_url="https://cdn.example.com/acme-logo-download.svg",
                brand="Acme",
                candidate_text="Download Acme logo SVG",
            )
        )


class PlannerInstructionTests(unittest.TestCase):
    def test_model_instructions_forbid_raw_svg_lookup(self) -> None:
        instructions = logo_prompt.PLANNER_INSTRUCTIONS.lower()

        self.assertIn("exact brand + logo matches", instructions)
        self.assertIn("never hunt for raw .svg", instructions)
        self.assertIn("click into a relevant result/detail page first", instructions)


if __name__ == "__main__":
    unittest.main()