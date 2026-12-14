from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from fesocials.content.classify import classify_pending, cluster_pending, prescrub, postscrub
from fesocials.content.deliver import day_messages, week_messages
from fesocials.content.generate import Generator, plan_week
from fesocials.content.llm import LLMError, make_llm, parse_json
from fesocials.content.planner import (
    Planner,
    cluster_eligible,
    cycle_week,
    slots_for_week,
    week_start,
)
from fesocials.content.schema import validate_schema
from fesocials.content.settings import load_content
from fesocials.content.store import Analysis, ContentStore, NewsItem
from fesocials.content.validators import (
    SOFT_CTA,
    ValidationContext,
    blocking,
    validate_draft,
)
from fesocials.errors import ConfigError
from fesocials.models import Signal
from fesocials.store import Store

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = load_content(ROOT)
PLAN = SETTINGS.plan
FACTS = SETTINGS.facts


def d(value: str) -> date:
    return date.fromisoformat(value)


class FakeLLM:
    """Antwoordt per prompt. Geen netwerk."""

    def __init__(self, handlers):
        self.handlers = handlers
        self.calls: list[tuple[str, str]] = []

    def complete(self, system: str, user: str, *, max_tokens=None) -> str:
        self.calls.append((system, user))
        for marker, handler in self.handlers:
            if marker in system:
                result = handler(user)
                return result if isinstance(result, str) else json.dumps(result)
        raise AssertionError("onverwachte prompt: " + system[:60])


def make_env():
    tmp = tempfile.TemporaryDirectory()
    store = Store(Path(tmp.name) / "signals.db")
    return tmp, store, ContentStore(store.conn)


def seed_cluster(store, content, *, phase, theme, label, n=3, pain=2, evidence=False, segment="landbouw", source="reddit"):
    """Maakt een cluster met n items, zonder LLM."""
    cluster_id = content.create_cluster(phase, theme, label)
    for index in range(n):
        signal = Signal(
            source=source if index % 2 == 0 else "linkedin",
            topic_ids=(),
            title=f"{label} {index}",
            body=f"Een geparafraseerde uitspraak over {label} nummer {index}.",
            url=f"https://example.test/{cluster_id}/{index}",
            author="Pietje Bel",
        )
        store.ingest([signal])
        row = store.conn.execute("SELECT id FROM signals WHERE url = ?", (signal.url,)).fetchone()
        content.save_analysis(
            int(row["id"]),
            Analysis(True, signal.body, segment, "eigenaar", phase, theme, "zorg", pain, evidence, (f"{label} phrase",)),
        )
        content.assign(int(row["id"]), cluster_id)
    return cluster_id


class CycleTests(unittest.TestCase):
    def test_cycle_week_counts_from_start_date(self):
        self.assertEqual(cycle_week(PLAN, d("2026-12-01")), 1)
        self.assertEqual(cycle_week(PLAN, d("2026-12-04")), 1)
        self.assertEqual(cycle_week(PLAN, d("2026-12-08")), 2)
        self.assertEqual(cycle_week(PLAN, d("2026-12-15")), 3)
        self.assertEqual(cycle_week(PLAN, d("2026-12-22")), 4)
        self.assertEqual(cycle_week(PLAN, d("2026-12-29")), 1)
        self.assertEqual(cycle_week(PLAN, d("2026-11-24")), 4)

    def test_week_start_is_the_tuesday_and_monday_looks_ahead(self):
        self.assertEqual(week_start(d("2026-12-01")), d("2026-12-01"))
        self.assertEqual(week_start(d("2026-12-04")), d("2026-12-01"))
        self.assertEqual(week_start(d("2026-12-06")), d("2026-12-01"))
        self.assertEqual(week_start(d("2026-12-07")), d("2026-12-08"))  # maandag: overzicht voor de week erna

    def test_slots_map_to_phases_per_cycle_week(self):
        week1 = slots_for_week(PLAN, d("2026-12-01"))
        self.assertEqual([(s.weekday, s.phase) for s in week1], [("tue", "discover"), ("thu", "trust"), ("fri", "buy")])
        self.assertEqual([s.date for s in week1], [d("2026-12-01"), d("2026-12-03"), d("2026-12-04")])
        week3 = slots_for_week(PLAN, d("2026-12-15"))
        self.assertEqual([s.phase for s in week3], ["discover", "trust", "discover"])  # vrijdag volgt het patroon

    def test_a_cycle_has_the_target_mix(self):
        phases = []
        for week in range(4):
            phases += [s.phase for s in slots_for_week(PLAN, d("2026-12-01") + timedelta(days=7 * week))]
        self.assertEqual(
            {p: phases.count(p) for p in ("discover", "trust", "buy")},
            {"discover": 5, "trust": 4, "buy": 3},
        )

    def test_two_per_week_turns_thursday_into_buy_in_week_four(self):
        two = replace(PLAN, posts_per_week=2)
        week2 = slots_for_week(two, d("2026-12-08"))
        self.assertEqual([(s.weekday, s.phase) for s in week2], [("tue", "discover"), ("thu", "trust")])
        week4 = slots_for_week(two, d("2026-12-22"))
        self.assertEqual([(s.weekday, s.phase) for s in week4], [("tue", "discover"), ("thu", "buy")])


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.tmp, self.store, self.content = make_env()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def friday(self):
        return slots_for_week(PLAN, d("2026-12-01"))[2]

    def test_buy_slot_uses_news_first_then_cases_and_offers(self):
        news_id = self.content.add_news("Flex stuurt nu ook op onbalans", "landbouw", "lagere kosten", "", "gesprek aanvragen")
        planner = Planner(PLAN, FACTS, self.content)
        first = planner.select(self.friday())
        self.assertEqual((first.phase, first.buy.kind, first.buy.id), ("buy", "news", str(news_id)))
        self.assertEqual(first.rubric, "Friday Update")
        self.assertFalse(first.fallback)
        self.content.save_draft(
            slot_date=d("2026-12-04"), phase="buy", fmt="text", persona="bedrijfspagina", fallback=False,
            review_passed=True, payload={}, selection={"buy": {"kind": "news", "id": str(news_id)}},
            usage=first.usage(),
        )
        second = planner.select(slots_for_week(PLAN, d("2026-12-08"))[2])
        self.assertEqual(second.buy.kind, "case")  # nieuws is op, nu komt de case-pool

    def test_a_case_does_not_return_to_buy_within_eight_weeks(self):
        only = replace(FACTS, cases=FACTS.cases[:1], offers=())
        planner = Planner(PLAN, only, self.content)
        first = planner.select(self.friday())
        self.assertEqual((first.buy.kind, first.buy.id), ("case", only.cases[0].id))
        self.content.save_draft(
            slot_date=d("2026-12-04"), phase="buy", fmt="text", persona="bedrijfspagina", fallback=False,
            review_passed=True, payload={}, selection={}, usage=first.usage(),
        )
        seed_cluster(self.store, self.content, phase="discover", theme="markt_context", label="a")
        seed_cluster(self.store, self.content, phase="trust", theme="controle", label="b")
        week2_friday = slots_for_week(PLAN, d("2026-12-08"))[2]
        self.assertEqual(week2_friday.phase, "buy")
        again = planner.select(week2_friday)
        self.assertTrue(again.fallback)  # pool leeg binnen acht weken
        # na acht weken is de case weer vrij
        later = slots_for_week(PLAN, d("2026-12-01") + timedelta(days=7 * 9))[2]
        self.assertEqual(later.phase, "buy")
        self.assertEqual(planner.select(later).buy.id, only.cases[0].id)

    def test_empty_pool_falls_back_to_trust_before_discover_and_says_so(self):
        empty = replace(FACTS, cases=(), offers=())
        seed_cluster(self.store, self.content, phase="discover", theme="markt_context", label="uitleg")
        seed_cluster(self.store, self.content, phase="trust", theme="rendement_risico", label="twijfel", evidence=True)
        selection = Planner(PLAN, empty, self.content).select(self.friday())
        self.assertTrue(selection.fallback)
        self.assertEqual(selection.phase, "trust")
        self.assertTrue(any("fallback" in note.lower() for note in selection.notes))
        self.assertIsNotNone(selection.cluster)

    def test_fallback_picks_the_phase_furthest_under_target(self):
        empty = replace(FACTS, cases=(), offers=())
        seed_cluster(self.store, self.content, phase="discover", theme="markt_context", label="uitleg")
        seed_cluster(self.store, self.content, phase="trust", theme="rendement_risico", label="twijfel", evidence=True)
        for offset, phase in ((0, "trust"), (2, "trust")):
            self.content.save_draft(
                slot_date=d("2026-12-01") + timedelta(days=offset), phase=phase, fmt="text", persona="sales_partner",
                fallback=False, review_passed=True, payload={}, selection={}, usage=[],
            )
        selection = Planner(PLAN, empty, self.content).select(self.friday())
        self.assertEqual(selection.phase, "discover")

    def test_highest_priority_cluster_wins_and_frequency_times_pain_is_the_priority(self):
        low = seed_cluster(self.store, self.content, phase="trust", theme="controle", label="laag", n=2, pain=1)
        high = seed_cluster(self.store, self.content, phase="trust", theme="proces", label="hoog", n=3, pain=3, evidence=True)
        self.assertEqual(self.content.cluster(high).priority, 9)
        self.assertEqual(self.content.cluster(low).priority, 2)
        thursday = slots_for_week(PLAN, d("2026-12-01"))[1]
        self.assertEqual(Planner(PLAN, FACTS, self.content).select(thursday).cluster.id, high)

    def test_used_cluster_is_blocked_for_six_weeks_unless_frequency_jumped(self):
        cluster_id = seed_cluster(self.store, self.content, phase="trust", theme="proces", label="x", n=2, evidence=True)
        cluster = self.content.cluster(cluster_id)
        usage = mock.Mock(used_on=d("2026-12-01"), frequency=2)
        rotation = PLAN.rotation
        self.assertFalse(cluster_eligible(cluster, usage, d("2026-12-15"), rotation))
        self.assertTrue(cluster_eligible(cluster, usage, d("2027-01-12"), rotation))  # zes weken later
        bigger = replace(cluster, frequency=6)
        self.assertFalse(cluster_eligible(bigger, usage, d("2026-12-08"), rotation))  # een week later: nooit
        self.assertFalse(cluster_eligible(bigger, usage, d("2026-12-15"), rotation))  # twee weken: ook niet
        self.assertTrue(cluster_eligible(bigger, usage, d("2026-12-29"), rotation))  # na drie weken wel, als hij sterk groeide
        self.assertFalse(cluster_eligible(cluster, usage, d("2026-12-29"), rotation))  # zonder groei pas na zes weken
        self.assertTrue(cluster_eligible(cluster, None, d("2026-12-15"), rotation))

    def test_themes_are_spread_over_consecutive_posts(self):
        self.content.save_draft(
            slot_date=d("2026-11-26"), phase="trust", fmt="text", persona="sales_partner", fallback=False,
            review_passed=True, payload={}, selection={"theme": "rendement_risico", "segment": "landbouw"}, usage=[],
        )
        same = seed_cluster(self.store, self.content, phase="trust", theme="rendement_risico", label="zelfde", n=4, pain=3, evidence=True)
        other = seed_cluster(self.store, self.content, phase="trust", theme="controle", label="ander", n=2, pain=1, evidence=True, segment="industrie")
        thursday = slots_for_week(PLAN, d("2026-12-01"))[1]
        selection = Planner(PLAN, FACTS, self.content).select(thursday)
        self.assertEqual(selection.cluster.id, other)
        self.assertNotEqual(selection.cluster.id, same)

    def test_same_sector_is_avoided_when_another_is_available(self):
        self.content.save_draft(
            slot_date=d("2026-11-26"), phase="trust", fmt="text", persona="sales_partner", fallback=False,
            review_passed=True, payload={}, selection={"theme": "controle", "segment": "landbouw"}, usage=[],
        )
        seed_cluster(self.store, self.content, phase="trust", theme="proces", label="landbouw", n=4, pain=3, evidence=True, segment="landbouw")
        other = seed_cluster(self.store, self.content, phase="trust", theme="bewijs", label="industrie", n=2, pain=1, evidence=True, segment="industrie")
        thursday = slots_for_week(PLAN, d("2026-12-01"))[1]
        self.assertEqual(Planner(PLAN, FACTS, self.content).select(thursday).cluster.id, other)

    def test_trust_cluster_without_evidence_becomes_a_question_and_a_poll_only_if_allowed(self):
        seed_cluster(self.store, self.content, phase="trust", theme="rendement_risico", label="zorg", evidence=False)
        thursday = slots_for_week(PLAN, d("2026-12-01"))[1]
        selection = Planner(PLAN, FACTS, self.content).select(thursday)
        self.assertEqual(selection.format, "text")
        self.assertTrue(any("open vraag" in note for note in selection.notes))
        with_polls = replace(PLAN, formats={**PLAN.formats, "trust": ["text", "poll"]})
        self.assertEqual(Planner(with_polls, FACTS, self.content).select(thursday).format, "poll")

    def test_dry_run_copy_leaves_the_real_database_alone(self):
        seed_cluster(self.store, self.content, phase="trust", theme="proces", label="x", evidence=True)
        copy = self.content.clone_in_memory()
        copy.save_draft(
            slot_date=d("2026-12-03"), phase="trust", fmt="text", persona="sales_partner", fallback=False,
            review_passed=True, payload={}, selection={}, usage=[],
        )
        self.assertIsNotNone(copy.draft(d("2026-12-03")))
        self.assertIsNone(self.content.draft(d("2026-12-03")))
        copy.conn.close()


# --- validators --------------------------------------------------------------------------


def good_text(phase="trust", **override):
    posts = {
        "discover": "Je uitbreiding ligt klaar, maar je aansluiting zegt nee.\n\nDat is netcongestie, gewoon uitgelegd.\n\nWaar loop jij tegenaan?",
        "trust": "Wat als de prijzen tegenvallen en een bedrijf vastzit?\n\nEen eerlijk antwoord: een batterij is geen garantie.",
        "buy": "Wachten op je aansluiting kost je tijd.\n\nBij een klant ging het zo. Plan een gesprek.",
    }
    hook = posts[phase].split("\n")[0]
    draft = {
        "slot_date": "2026-12-03",
        "phase": phase,
        "format": "text",
        "author_persona": "sales_partner",
        "hook": hook,
        "post_text": posts[phase],
        "carousel_slides": [],
        "poll": None,
        "chart": None,
        "cta": {"discover": "", "trust": "", "buy": "gesprek aanvragen"}[phase],
        "first_comment": None,
        "suggested_replies": ["a", "b", "c"],
        "source_cluster_ids": ["c0001"],
        "facts_used": ["claim.1"],
        "placeholders": [],
        "review": {"passed": True, "issues": []},
    }
    draft.update(override)
    return draft


def context(phase="trust", **override):
    ctx = ValidationContext(
        facts=FACTS,
        phase=phase,
        format="text",
        slot_year=2026,
        known_cluster_ids={"c0001"},
        source_texts=["Een ondernemer maakt zich zorgen over de prijzen."],
        raw_texts=["Ik maak me enorme zorgen dat de stroomprijzen straks tegenvallen voor mijn bedrijf in Brabant."],
        length=(0, 5000),
    )
    for key, value in override.items():
        setattr(ctx, key, value)
    return ctx


def codes(draft, ctx):
    return {issue.code for issue in blocking(validate_draft(draft, ctx))}


class ValidatorTests(unittest.TestCase):
    def test_clean_drafts_pass_in_every_phase(self):
        for phase in ("discover", "trust", "buy"):
            self.assertEqual(codes(good_text(phase), context(phase)), set(), phase)

    def test_invented_number_is_caught(self):
        bad = good_text("trust")
        bad["post_text"] = bad["post_text"].replace("geen garantie", "geen garantie, het scheelt 37 procent")
        self.assertIn("number", codes(bad, context("trust")))

    def test_number_from_the_fact_sheet_is_allowed_and_placeholder_numbers_are_ignored(self):
        ok = good_text("trust")
        ok["post_text"] = ok["post_text"].replace("geen garantie", "geen garantie, zoals bij Stamhuis in 2026 met 3,5 MWh")
        ok["facts_used"] = ["case.stamhuis"]
        self.assertNotIn("number", codes(ok, context("trust")))
        placeholder = good_text("trust")
        placeholder["post_text"] = placeholder["post_text"].replace("geen garantie", "geen garantie, het scheelt [INVULLEN: 12 procent uit de case]")
        self.assertNotIn("number", codes(placeholder, context("trust")))

    def test_no_return_figures_without_public_numbers(self):
        draft = good_text("trust")
        draft["post_text"] = draft["post_text"].replace("geen garantie", "geen garantie. Het rendement ligt rond 9 procent")
        ctx = context("trust", source_texts=["Iemand noemt een rendement van 9 procent."])
        found = codes(draft, ctx)
        self.assertIn("rendement_number", found)
        self.assertNotIn("number", found)  # het getal staat in de bron, maar rendement vraagt een publieke bron

    def test_link_markdown_emoji_and_hashtags_fail(self):
        for needle, code in (
            (" Kijk op https://fridayenergy.nl", "link"),
            (" Meer op fridayenergy.nl", "link"),
            (" Dit is **belangrijk**", "markdown"),
            ("\n\n# Kop", "markdown"),
            (" Top \U0001F680", "emoji"),
            (" #a #b #c #d", "hashtags"),
        ):
            draft = good_text("discover")
            draft["post_text"] = draft["post_text"].replace("gewoon uitgelegd.", "gewoon uitgelegd." + needle)
            self.assertIn(code, codes(draft, context("discover")), needle)

    def test_case_that_is_not_in_the_case_file_is_caught(self):
        draft = good_text("buy")
        draft["facts_used"] = ["case.zonnebloem"]
        self.assertIn("unknown_case", codes(draft, context("buy")))
        named = good_text("buy")
        named["post_text"] = named["post_text"].replace("een klant", "Tuinbouwbedrijf Zonnebloem B.V.")
        self.assertIn("unknown_name", codes(named, context("buy")))
        known = good_text("buy")
        known["post_text"] = known["post_text"].replace("een klant", "Kaasboerderij De Deelen")
        self.assertNotIn("unknown_name", codes(known, context("buy")))

    def test_missing_source_cluster_fails_for_discover_and_trust(self):
        for phase in ("discover", "trust"):
            missing = good_text(phase, source_cluster_ids=[])
            self.assertIn("source", codes(missing, context(phase)))
            unknown = good_text(phase, source_cluster_ids=["c9999"])
            self.assertIn("source", codes(unknown, context(phase)))

    def test_actions_must_fit_the_phase(self):
        self.assertIn("cta", codes(good_text("discover", cta="Neem contact op"), context("discover")))
        discover = good_text("discover")
        discover["post_text"] += "\nPlan een gesprek."
        self.assertIn("cta", codes(discover, context("discover")))
        trust = good_text("trust")
        trust["post_text"] += "\nPlan een gesprek."
        self.assertIn("cta", codes(trust, context("trust")))
        soft = good_text("trust")
        soft["post_text"] += "\n" + SOFT_CTA  # ook de oude zachte actie: een bezwaar-post sluit op betekenis
        self.assertIn("cta", codes(soft, context("trust")))
        none = good_text("buy")
        none["post_text"] = none["post_text"].replace(" Plan een gesprek.", "")
        self.assertIn("cta", codes(none, context("buy")))
        two = good_text("buy")
        two["post_text"] += " Of word partner worden? Nee: partner worden kan ook."
        self.assertIn("cta", codes(two, context("buy")))

    def test_hook_must_be_in_the_first_two_lines_and_no_product_in_the_first_paragraph(self):
        draft = good_text("trust", hook="Een totaal andere zin")
        self.assertIn("hook", codes(draft, context("trust")))
        product = good_text("discover")
        product["post_text"] = "Friday Battery lost dit op.\n\n" + product["post_text"]
        self.assertIn("product_first", codes(product, context("discover")))

    def test_friday_buy_post_starts_with_the_rubric(self):
        draft = good_text("buy")
        self.assertIn("rubric", codes(draft, context("buy", rubric="Friday Update")))
        draft["post_text"] = "Friday Update: " + draft["post_text"]
        draft["hook"] = "Friday Update: wachten op je aansluiting kost je tijd."
        draft["post_text"] = draft["post_text"].replace("Friday Update: Wachten", "Friday Update: wachten")
        self.assertNotIn("rubric", codes(draft, context("buy", rubric="Friday Update")))

    def test_privacy_quotes_names_and_handles(self):
        copied = good_text("trust")
        copied["post_text"] = copied["post_text"].replace(
            "Een eerlijk antwoord",
            "Ik maak me enorme zorgen dat de stroomprijzen straks tegenvallen voor mijn bedrijf",
        )
        self.assertIn("quote", codes(copied, context("trust")))
        handle = good_text("trust")
        handle["post_text"] += " zei u/pietje"
        self.assertIn("handle", codes(handle, context("trust")))
        named = good_text("trust")
        named["post_text"] = named["post_text"].replace("een batterij", "volgens Pietje een batterij")
        self.assertIn("author_name", codes(named, context("trust", author_names=["Pietje Bel"])))

    def test_delivery_and_algorithm_claims_need_a_source(self):
        draft = good_text("trust")
        draft["post_text"] = draft["post_text"].replace("geen garantie", "geen garantie, onze levertijd is kort")
        self.assertIn("delivery", codes(draft, context("trust")))
        algo = good_text("trust")
        algo["post_text"] = algo["post_text"].replace("geen garantie", "geen garantie, ons algoritme rekent slim")
        self.assertIn("algorithm", codes(algo, context("trust")))
        news = NewsItem(1, "Nieuwe levertijd", "", "", "", "")
        self.assertNotIn("delivery", codes(draft, context("trust", news=news, news_ids={"news.1"})))

    def test_first_comment_may_only_link_to_the_own_site_with_utm(self):
        draft = good_text("trust", first_comment="Meer: https://example.com/x")
        self.assertIn("first_comment", codes(draft, context("trust")))
        ok = good_text("trust", first_comment="Meer: https://fridayenergy.nl/?utm_source=linkedin&utm_medium=organic")
        self.assertNotIn("first_comment", codes(ok, context("trust")))

    def test_length_is_only_a_warning(self):
        issues = validate_draft(good_text("trust"), context("trust", length=(800, 1500)))
        self.assertTrue(any(i.code == "length" and i.severity == "warning" for i in issues))
        self.assertNotIn("length", {i.code for i in blocking(issues)})

    def test_schema_accepts_a_good_draft_and_rejects_bad_ones(self):
        good = good_text("trust")
        self.assertEqual(validate_schema(good), [])
        for broken in (
            {**good, "phase": "awareness"},
            {**good, "format": "video"},
            {**good, "slot_date": "morgen"},
            {**good, "poll": {"question": "x", "options": ["een"]}},
            {k: v for k, v in good.items() if k != "post_text"},
        ):
            self.assertTrue(validate_schema(broken))


# --- classificatie, clustering en het hele concept -------------------------------------------


def classify_answer(user: str):
    return {
        "relevant": True,
        "text_anonymized": "Een ondernemer vreest dat de stroomprijzen tegenvallen en vraagt zich af wie dan betaalt.",
        "segment": "landbouw",
        "role": "eigenaar",
        "phase": "trust",
        "theme": "rendement_risico",
        "emotion": "zorg",
        "pain": 5,
        "evidence_available": "nee",
        "prospect_phrases": ["prijzen vallen tegen"],
    }


class ClassifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp, self.store, self.content = make_env()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def ingest(self, n=3):
        for index in range(n):
            self.store.ingest(
                [
                    Signal(
                        source="reddit",
                        topic_ids=(),
                        title=f"Batterij twijfel {index}",
                        body="Mijn mail is jan@example.nl en bel 06 12345678. Wat als de prijzen tegenvallen met zo'n batterij?",
                        url=f"https://reddit.test/{index}",
                        author="PietjeBel",
                    )
                ]
            )

    def test_prescrub_removes_contact_details_and_handles(self):
        text = prescrub("Mail jan@example.nl of bel 06 12345678, zie https://x.nl en u/pietje of @jan")
        for needle in ("@", "example", "12345678", "https", "pietje"):
            self.assertNotIn(needle, text)
        self.assertNotIn("Pietje", postscrub("Pietje zei dit", ["Pietje Bel"]))

    def test_classification_stores_clean_validated_fields(self):
        self.ingest()
        llm = FakeLLM([("Je classificeert", classify_answer)])
        report = classify_pending(self.content, llm, "Je classificeert", FACTS, limit=10)
        self.assertEqual(report.done, 3)
        rows = self.content.conn.execute("SELECT * FROM item_analysis").fetchall()
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row["pain"] == 3 for row in rows))  # 5 wordt naar 1 tot 3 teruggebracht
        self.assertTrue(all(row["phase"] == "trust" for row in rows))
        for _system, user in llm.calls:
            for needle in ("jan@example.nl", "12345678"):
                self.assertNotIn(needle, user)  # contactgegevens gaan niet naar het model

    def test_failed_items_are_retried_next_time_and_phase_garbage_is_not_stored(self):
        self.ingest(1)
        llm = FakeLLM([("Je classificeert", lambda user: {**classify_answer(user), "phase": "awareness"})])
        report = classify_pending(self.content, llm, "Je classificeert", FACTS, limit=10)
        self.assertEqual((report.done, report.failed), (0, 1))
        self.assertEqual(len(self.content.unclassified(10)), 1)

    def test_clustering_groups_items_and_keeps_existing_ids(self):
        self.ingest(4)
        classify_pending(self.content, FakeLLM([("Je classificeert", classify_answer)]), "Je classificeert", FACTS, limit=10)

        def grouping(user):
            ids = [int(line.split(":")[0].lstrip("- ")) for line in user.split("Nieuwe items:")[1].strip().splitlines()]
            return {"assignments": [{"item_id": i, "cluster_id": None, "new_label": "prijzen vallen tegen"} for i in ids]}

        cluster_pending(self.content, FakeLLM([("Je groepeert", grouping)]), "Je groepeert")
        clusters = self.content.clusters("trust")
        self.assertEqual(len(clusters), 1)
        self.assertEqual(clusters[0].frequency, 4)
        self.assertEqual(clusters[0].priority, 4 * 3)
        first_id = clusters[0].id
        self.ingest(5)  # nieuwe items komen in hetzelfde cluster
        classify_pending(self.content, FakeLLM([("Je classificeert", classify_answer)]), "Je classificeert", FACTS, limit=10)

        def join_existing(user):
            ids = [int(line.split(":")[0].lstrip("- ")) for line in user.split("Nieuwe items:")[1].strip().splitlines()]
            return {"assignments": [{"item_id": i, "cluster_id": first_id} for i in ids]}

        cluster_pending(self.content, FakeLLM([("Je groepeert", join_existing)]), "Je groepeert")
        merged = self.content.clusters("trust")
        self.assertEqual([c.id for c in merged], [first_id])
        self.assertEqual(merged[0].frequency, 5)


def raw_for(phase):
    if phase == "discover":
        return {
            "hook": "Je uitbreiding ligt klaar, maar je aansluiting zegt nee.",
            "post_text": "Je uitbreiding ligt klaar, maar je aansluiting zegt nee.\n\nDat is netcongestie, gewoon uitgelegd.\n\nWaar loop jij tegenaan?",
            "carousel_slides": [{"title": f"Slide {i}", "text": "Een korte regel."} for i in range(7)],
            "cta": "",
            "first_comment": "Meer uitleg: {LINK}",
            "suggested_replies": ["Dank, goede vraag.", "Hoe lang wacht je al?", "Wat heb je uitgesteld?"],
            "facts_used": ["claim.1"],
        }
    if phase == "trust":
        return {
            "hook": "Wat als de prijzen tegenvallen en een bedrijf vastzit?",
            "post_text": "Wat als de prijzen tegenvallen en een bedrijf vastzit?\n\nEen eerlijk antwoord: een batterij is geen garantie.",
            "cta": "",
            "first_comment": None,
            "suggested_replies": ["a", "b", "c"],
            "facts_used": ["claim.2"],
        }
    return {
        "hook": "Wachten op je aansluiting kost je tijd.",
        "post_text": "Friday Update: wachten op je aansluiting kost je tijd.\n\nBij een klant met een volle aansluiting ging het zo: de batterij vangt de pieken op.\n\nPlan een gesprek.",
        "cta": "gesprek aanvragen",
        "first_comment": "Scan aanvragen: {LINK}",
        "suggested_replies": ["a", "b", "c"],
        "facts_used": [],
    }


VARIANTS = [
    ("Je planning schuift omdat het net vol zit.", "Een uitbreiding staat klaar, de aansluiting niet."),
    ("Een volle aansluiting remt je groei af.", "Meer machines betekent meer piekvraag op hetzelfde moment."),
    ("Wachten op capaciteit kost meer dan geduld.", "Elke maand uitstel schuift een investering op."),
    ("Laden lukt niet als alles tegelijk moet.", "Een wagenpark vraagt zijn vermogen vooral aan het eind van de dag."),
    ("Zonnestroom die je niet kwijt kunt, levert niets op.", "Middagpieken vallen samen met lage prijzen."),
    ("Een batterij vraagt om een duidelijk doel.", "Zonder doel stuurt hij op het verkeerde moment."),
]


def varied(phase: str, n: int) -> dict:
    """Het zoveelste concept van een fase: een andere hook en tekst, zodat het niet als herhaling geldt."""
    raw = raw_for(phase)
    if n == 0 or phase == "buy":
        return raw
    hook, body = VARIANTS[(n - 1) % len(VARIANTS)]
    ending = "Dat hoort een ondernemer vooraf te weten." if phase == "trust" else "Dat is het mechanisme erachter."
    raw["hook"] = hook
    raw["post_text"] = f"{hook}\n\n{body}\n\n{ending}"
    return raw


def phase_of(system: str) -> str:
    for phase in ("Discover", "Trust", "Buy"):
        if f"Deze post is een {phase}-post" in system:
            return phase.lower()
    raise AssertionError("geen draft-prompt")


class GenerationTests(unittest.TestCase):
    def setUp(self):
        self.tmp, self.store, self.content = make_env()
        seed_cluster(self.store, self.content, phase="discover", theme="markt_context", label="uitleg netcongestie", n=3, evidence=False)
        seed_cluster(self.store, self.content, phase="trust", theme="rendement_risico", label="prijzen vallen tegen", n=4, pain=3, evidence=True)
        self.drafts_seen: list[str] = []

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def llm(self, draft_handler=None):
        counts: dict[str, int] = {}

        def default(phase, user):
            n = counts.get(phase, 0)
            counts[phase] = n + 1
            return varied(phase, n // 3)  # tot 3 pogingen per concept tellen als hetzelfde concept

        def draft(user, system_phase):
            return (draft_handler or default)(system_phase, user)

        class Router(FakeLLM):
            def complete(inner, system, user, *, max_tokens=None):
                inner.calls.append((system, user))
                if "Je bent de eindredacteur" in system:
                    return json.dumps({"passed": True, "issues": []})
                return json.dumps(draft(user, phase_of(system)))

        return Router([])

    def generator(self, llm, facts=FACTS):
        settings = replace(SETTINGS, facts=facts)
        return Generator(ROOT, settings, self.content, llm)

    def test_a_week_gives_three_drafts_with_the_right_mix_sources_and_review(self):
        results = plan_week(self.generator(self.llm()), d("2026-12-01"))
        self.assertEqual([r.slot.phase for r in results], ["discover", "trust", "buy"])
        for result in results:
            row = result.draft
            self.assertIsNotNone(row, result.selection.problem)
            self.assertEqual(validate_schema(row.payload), [], row.payload)
            self.assertIn("passed", row.payload["review"])
            self.assertTrue(row.payload["facts_used"])
            self.assertTrue(row.payload["review"]["passed"], row.payload["review"])
        discover, trust, buy = (r.draft for r in results)
        self.assertEqual([r.draft.payload["format"] for r in results], ["text", "text", "text"])
        self.assertTrue(discover.payload["source_cluster_ids"])
        self.assertTrue(trust.payload["source_cluster_ids"])
        self.assertIsNone(discover.payload["first_comment"])  # geen link en geen eerste reactie
        self.assertEqual(buy.payload["placeholders"], [])
        self.assertTrue(buy.payload["post_text"].startswith("Friday Update"))
        self.assertTrue(any(f.startswith("case.") for f in buy.payload["facts_used"]))

    def test_used_clusters_and_pool_items_are_registered(self):
        plan_week(self.generator(self.llm()), d("2026-12-01"))
        used = [c for c in self.content.clusters() if self.content.last_usage("cluster", c.id)]
        self.assertEqual(len(used), 2)
        case_use = self.content.conn.execute("SELECT COUNT(*) AS n FROM usage WHERE kind = 'case'").fetchone()["n"]
        self.assertEqual(case_use, 1)

    def test_existing_drafts_are_reused_unless_forced(self):
        gen = self.generator(self.llm())
        plan_week(gen, d("2026-12-01"))
        before = len(gen.llm.calls)
        again = plan_week(gen, d("2026-12-01"))
        self.assertTrue(all(r.reused for r in again))
        self.assertEqual(len(gen.llm.calls), before)

    def test_a_bad_draft_is_regenerated_once_with_the_problems_as_instruction(self):
        attempts: dict[str, int] = {}

        def handler(phase, user):
            attempts[phase] = attempts.get(phase, 0) + 1
            raw = raw_for(phase)
            if phase == "trust" and attempts[phase] == 1:
                raw["post_text"] = raw["post_text"].replace("geen garantie", "geen garantie, het scheelt 37 procent")
            return raw

        gen = self.generator(self.llm(handler))
        results = plan_week(gen, d("2026-12-01"))
        trust = results[1].draft
        self.assertEqual(attempts["trust"], 2)
        self.assertTrue(trust.payload["review"]["passed"])
        retry_prompt = [user for system, user in gen.llm.calls if phase_of_safe(system) == "trust"][1]
        self.assertIn("De vorige versie werd afgekeurd", retry_prompt)
        self.assertIn("37", retry_prompt)

    def test_a_draft_that_keeps_failing_is_never_delivered_and_the_next_source_is_tried(self):
        seed_cluster(self.store, self.content, phase="trust", theme="proces", label="uitbetaling", n=2, evidence=True, segment="industrie")

        def handler(phase, user):
            raw = raw_for(phase)
            if phase == "trust" and "prijzen vallen tegen" in user:
                raw["post_text"] = raw["post_text"].replace("geen garantie", "geen garantie, het scheelt 37 procent")
            return raw

        results = plan_week(self.generator(self.llm(handler)), d("2026-12-01"))
        thursday = results[1].draft
        self.assertTrue(thursday.payload["review"]["passed"])
        self.assertNotIn("37", thursday.payload["post_text"])  # de afgekeurde kandidaat komt nergens terecht
        self.assertIn("uitbetaling", thursday.selection["summary"])

    def test_a_post_that_still_needs_filling_in_is_not_delivered(self):
        def handler(phase, user):
            raw = raw_for(phase)
            if phase == "buy" and "stamhuis" in user.split("Buy-bron:")[-1][:80].lower():
                raw["post_text"] = raw["post_text"].replace("een klant met een volle aansluiting", "[INVULLEN: klant uit de case]")
            return raw

        results = plan_week(self.generator(self.llm(handler)), d("2026-12-01"))
        friday = results[2].draft
        self.assertIsNotNone(friday)
        self.assertEqual(friday.payload["placeholders"], [])
        self.assertNotIn("INVULLEN", friday.payload["post_text"])

    def test_when_no_candidate_passes_the_slot_stays_empty_and_slack_says_so(self):
        from fesocials.content.deliver import posts_messages

        def handler(phase, user):
            raw = raw_for(phase)
            if phase == "trust":
                raw["post_text"] = raw["post_text"].replace("geen garantie", "geen garantie, het scheelt 37 procent")
            return raw

        results = plan_week(self.generator(self.llm(handler)), d("2026-12-01"))
        self.assertIsNone(results[1].draft)
        self.assertIn("geen goedgekeurde post", results[1].selection.problem)
        text = "\n".join(m["text"] for m in posts_messages(results))
        self.assertNotIn("37", text)
        self.assertIn("ontbreekt", text)

    def test_a_style_remark_from_the_review_does_not_block_but_a_fact_problem_does(self):
        def reviewer(issue):
            class Reviewer(FakeLLM):
                def complete(inner, system, user, *, max_tokens=None):
                    if "Je bent de eindredacteur" in system:
                        return json.dumps({"passed": False, "issues": [issue]})
                    return json.dumps(raw_for(phase_of(system)))

            return Reviewer([])

        soft = plan_week(self.generator(reviewer("8. Klinkt als een brochure.")), d("2026-12-01"))
        self.assertIsNotNone(soft[0].draft)  # stijl: de redactie leest zelf na
        self.assertTrue(soft[0].draft.payload["review"]["passed"])
        self.assertIn("8. Klinkt als een brochure.", soft[0].draft.payload["review"]["issues"])

        self.content.conn.execute("DELETE FROM drafts")
        self.content.conn.execute("DELETE FROM usage")
        self.content.conn.commit()
        hard = plan_week(self.generator(reviewer("5. Het getal 37 staat nergens in de bronnen.")), d("2026-12-01"))
        self.assertIsNone(hard[0].draft)  # feiten: nooit leveren
        self.assertIn("geen goedgekeurde post", hard[0].selection.problem)

    def test_soft_validator_points_do_not_block(self):
        def handler(phase, user):
            raw = raw_for(phase)
            if phase == "discover":
                raw["post_text"] = raw["post_text"] + " #een #twee #drie #vier"  # te veel hashtags: zacht
            return raw

        row = plan_week(self.generator(self.llm(handler)), d("2026-12-01"))[0].draft
        self.assertIsNotNone(row)
        self.assertTrue(row.payload["review"]["passed"])

    def test_empty_buy_pool_falls_back_and_reports_it(self):
        seed_cluster(self.store, self.content, phase="trust", theme="proces", label="uitbetaling", n=2, evidence=True, segment="industrie")
        empty = replace(FACTS, cases=(), offers=())
        results = plan_week(self.generator(self.llm(), empty), d("2026-12-01"))
        friday = results[2]
        self.assertTrue(friday.draft.fallback)
        self.assertEqual(friday.draft.phase, "trust")
        self.assertIn("FALLBACK", "\n".join(m["text"] for m in day_messages(friday.draft)))
        self.assertIn("fallback", week_messages(results)[0]["text"].lower())

    def test_slack_messages_keep_the_post_text_plain_and_in_its_own_message(self):
        row = plan_week(self.generator(self.llm()), d("2026-12-01"))[0].draft
        messages = day_messages(row)
        self.assertEqual(messages[1]["text"], row.payload["post_text"])
        self.assertIs(messages[1]["mrkdwn"], False)
        self.assertIn("Bron: Discover", messages[0]["text"])
        self.assertIn("keer gehoord in", messages[0]["text"])
        self.assertEqual(len(messages), 2)  # geen slides, link of voorbereide antwoorden meer

    def test_week_overview_lists_each_slot_with_source_and_hook(self):
        results = plan_week(self.generator(self.llm()), d("2026-12-01"))
        text = week_messages(results)[0]["text"]
        for fragment in ("dinsdag 1 dec", "donderdag 3 dec", "vrijdag 4 dec", "Hook:", "Bron:"):
            self.assertIn(fragment, text)

    def test_a_slot_without_a_free_cluster_is_reported_and_nothing_is_invented(self):
        only_discover = Generator(ROOT, SETTINGS, self.content, self.llm())
        self.content.conn.execute("DELETE FROM clusters WHERE phase = 'trust'")
        self.content.conn.commit()
        results = plan_week(only_discover, d("2026-12-01"))
        trust = results[1]
        self.assertIsNone(trust.draft)
        self.assertIn("geen vrij", trust.selection.problem)  # ook uitwijken naar discover lukt niet: dat cluster is dinsdag gebruikt
        self.assertIn("Geen concept", week_messages(results)[0]["text"])

    # Het model zet de eigen bron soms als feit-id in facts_used; dat mag een post niet laten afkeuren.
    def test_the_source_cluster_in_facts_used_is_not_an_unknown_fact(self):
        import re

        def handler(phase, user):
            draft = varied(phase, 0)
            ids = sorted(set(re.findall(r"\bc\d{4}\b", user)))
            self.assertTrue(ids or phase == "buy")
            refs = [f"{prefix}{cid}" for cid in ids for prefix in ("", "cluster.", "bron.")]
            draft["facts_used"] = [*draft.get("facts_used", []), *refs]
            return draft

        results = plan_week(self.generator(self.llm(handler)), d("2026-12-01"))
        discover, trust = results[0].draft, results[1].draft
        for row in (discover, trust):
            self.assertIsNotNone(row)
            self.assertFalse(any(re.search(r"c\d{4}$", f) for f in row.payload["facts_used"]), row.payload["facts_used"])
            self.assertTrue(row.payload["source_cluster_ids"])

    def test_only_the_selected_clusters_are_stripped(self):
        from fesocials.content.generate import _is_cluster_ref

        self.assertTrue(_is_cluster_ref("cluster.c0069", ["c0069"]))
        self.assertTrue(_is_cluster_ref("bron.c0069", ["c0069"]))
        self.assertTrue(_is_cluster_ref("c0069", ["c0069"]))
        self.assertFalse(_is_cluster_ref("c0070", ["c0069"]))
        self.assertFalse(_is_cluster_ref("claim.1", ["c0069"]))


def phase_of_safe(system: str):
    try:
        return phase_of(system)
    except AssertionError:
        return None


class LLMTests(unittest.TestCase):
    def test_json_is_found_inside_chatty_answers(self):
        self.assertEqual(parse_json('Hier: ```json\n{"a": 1}\n``` klaar'), {"a": 1})
        with self.assertRaises(LLMError):
            parse_json("geen json")

    def test_keys_come_from_the_environment_or_data_and_never_from_the_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ConfigError):
                    make_llm(root, {"provider": "anthropic", "model": "m"})
                (root / "data").mkdir()
                (root / "data" / "anthropic_key.txt").write_text("# sleutel\nsk-test\n")
                with self.assertRaises(ConfigError):
                    make_llm(root, {"provider": "anthropic", "model": ""})  # model ontbreekt
                self.assertEqual(make_llm(root, {"provider": "anthropic", "model": "m"}).model, "m")
            with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-env", "LLM_MODEL": "env-model"}, clear=True):
                self.assertEqual(make_llm(root, {"provider": "anthropic", "model": "m"}).model, "env-model")

    def test_no_secrets_or_personal_data_are_committed(self):
        for path in list((ROOT / "config").glob("*.yaml")) + list((ROOT / "prompts").glob("*.md")):
            text = path.read_text(encoding="utf-8")
            for needle in ("sk-ant", "hooks.slack.com/services/T", "li_at"):
                self.assertNotIn(needle, text, path.name)


if __name__ == "__main__":
    unittest.main()


class FeedbackTests(unittest.TestCase):
    """Terugkoppeling uit Slack en lessen. Geen netwerk: Slack en het model zijn nep."""

    def setUp(self):
        self.tmp, self.store, self.content = make_env()
        seed_cluster(self.store, self.content, phase="discover", theme="markt_context", label="uitleg netcongestie", n=3)
        seed_cluster(self.store, self.content, phase="trust", theme="rendement_risico", label="prijzen vallen tegen", n=4, pain=3, evidence=True)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def week(self, llm=None):
        llm = llm or GenerationTests.llm(self)
        return plan_week(Generator(ROOT, SETTINGS, self.content, llm), d("2026-12-01"))

    def test_metrics_are_read_from_free_text(self):
        from fesocials.content.feedback import parse_metrics

        self.assertEqual(
            parse_metrics("1.200 vertoningen, 34 likes en 5 reacties, 2 reposts"),
            {"impressions": 1200, "likes": 34, "comments": 5, "reposts": 2},
        )
        self.assertEqual(parse_metrics("impressions: 800, comments 3"), {"impressions": 800, "comments": 3})
        self.assertEqual(parse_metrics("Mooie post, dank!"), {})

    def test_reactions_decide_the_status_and_edits_win(self):
        from fesocials.content.feedback import status_from_reactions

        self.assertEqual(status_from_reactions({"white_check_mark"}), "geplaatst")
        self.assertEqual(status_from_reactions({"white_check_mark", "pencil2"}), "aangepast")
        self.assertEqual(status_from_reactions({"x"}), "afgewezen")
        self.assertEqual(status_from_reactions({"tada"}), "")

    def test_day_message_carries_the_concept_id_and_the_instruction(self):
        row = self.week()[0].draft
        head = day_messages(row)[0]["text"]
        self.assertIn("Concept-ID: 2026-12-01", head)
        self.assertIn("✅", head)

    def test_sync_links_slack_messages_to_drafts_and_stores_text_and_numbers(self):
        from fesocials.content.feedback import sync_feedback

        rows = [r.draft for r in self.week()]
        edited = "Een herschreven versie van de post, zoals hij echt op LinkedIn kwam te staan. " * 3

        def bot(ts, text, **extra):
            return {"ts": f"{ts}.000100", "text": text, "bot_id": "B1", **extra}

        history = [
            bot(1000, day_messages(rows[0])[0]["text"], reactions=[{"name": "pencil2"}], reply_count=2),
            bot(1001, rows[0].payload["post_text"]),
            {"ts": "1500.000100", "text": "losse chat in het kanaal", "user": "U1"},
            bot(2000, day_messages(rows[1])[0]["text"], reactions=[{"name": "x"}], reply_count=1),
            bot(3000, day_messages(rows[2])[0]["text"]),
        ]
        replies = {
            "1000.000100": [
                {"ts": "1100.1", "text": edited, "user": "U1"},
                {"ts": "1200.1", "text": "1.500 vertoningen, 40 likes, 6 reacties", "user": "U1"},
            ],
            "2000.000100": [{"ts": "2100.1", "text": "Te veel jargon voor de doelgroep.", "user": "U1"}],
        }

        class Reader:
            def history(self, oldest):
                return history

            def replies(self, ts):
                return replies.get(ts, [])

        report = sync_feedback(self.content, Reader(), now=datetime_utc("2026-12-10"))
        self.assertEqual(report.concepts, 3)
        self.assertEqual(report.with_feedback, 2)
        items = {f.slot_date: f for f in self.content.feedback()}
        first = items[d("2026-12-01")]
        self.assertEqual(first.status, "aangepast")
        self.assertEqual(first.final_text, edited.strip())
        self.assertEqual((first.impressions, first.likes, first.comments), (1500, 40, 6))
        self.assertEqual(first.phase, "discover")
        self.assertTrue(first.draft_text)
        second = items[d("2026-12-03")]
        self.assertEqual(second.status, "afgewezen")
        self.assertIn("jargon", second.note)
        self.assertNotIn(d("2026-12-04"), items)

        # Een tweede sync werkt bij in plaats van dubbel te tellen.
        sync_feedback(self.content, Reader(), now=datetime_utc("2026-12-10"))
        self.assertEqual(len(self.content.feedback()), 2)

    def test_learning_needs_enough_feedback_and_stores_the_lessons(self):
        from fesocials.content.feedback import learn
        from fesocials.content.store import Feedback

        llm = FakeLLM([("redactiechef", lambda user: {"lessons": ["Open met de situatie van de lezer.", "Korter dan 1000 tekens."]})])
        prompt = "Je bent de redactiechef van Friday Energy."
        self.content.save_feedback(Feedback(d("2026-12-01"), "geplaatst", "discover", "text", "markt_context", "hook"))
        self.assertEqual(learn(self.content, llm, prompt, today=d("2026-12-20")), [])
        self.assertEqual(llm.calls, [])
        for day, status in (("2026-12-03", "aangepast"), ("2026-12-04", "afgewezen")):
            self.content.save_feedback(Feedback(d(day), status, "trust", "text", "proces", "hook", "concept", note="te lang", impressions=900, likes=9))
        lessons = learn(self.content, llm, prompt, today=d("2026-12-20"))
        self.assertEqual(lessons, ["Open met de situatie van de lezer.", "Korter dan 1000 tekens."])
        self.assertEqual(self.content.latest_lessons(), lessons)
        self.assertIn("fase trust: 2 concepten, 1 geplaatst (waarvan 1 aangepast), 1 afgewezen", llm.calls[0][1])

    def test_lessons_and_earlier_posts_go_into_the_next_prompt(self):
        llm = GenerationTests.llm(self)
        self.week(llm)
        self.content.save_lessons(["Open met de situatie van de lezer."], 3)
        plan_week(Generator(ROOT, SETTINGS, self.content, llm), d("2026-12-08"))
        prompts = [user for system, user in llm.calls if "Je bent de eindredacteur" not in system]
        last = prompts[-1]
        self.assertIn("Lessen uit de feedback", last)
        self.assertIn("Open met de situatie van de lezer.", last)
        self.assertIn("Eerdere posts", last)
        self.assertIn("2026-12-01 discover", last)

    def test_a_repeated_hook_or_passage_is_rejected(self):
        draft = good_text("trust")
        self.assertIn("repeat", codes(draft, context("trust", previous_hooks=[draft["hook"]])))
        self.assertIn("repeat", codes(draft, context("trust", previous_texts=[draft["post_text"]])))
        earlier_trust = f"Een heel andere opening over laadpalen.\n\nMet een eigen verhaal erbij.\n\n{SOFT_CTA}"
        other = context("trust", previous_hooks=["Een heel andere opening over laadpalen."], previous_texts=[earlier_trust])
        self.assertNotIn("repeat", codes(draft, other))  # de vaste zachte actie telt niet als herhaling


def datetime_utc(day: str):
    from datetime import datetime, timezone

    return datetime.fromisoformat(day).replace(tzinfo=timezone.utc)


class FreshnessTests(unittest.TestCase):
    def test_a_cluster_with_recent_items_gets_priority(self):
        from fesocials.content.planner import is_fresh

        tmp, store, content = make_env()
        try:
            seed_cluster(store, content, phase="discover", theme="markt_context", label="oud onderwerp", n=4)
            seed_cluster(store, content, phase="discover", theme="product", label="nieuw onderwerp", n=3)
            store.conn.execute("UPDATE signals SET published_at = '2026-09-01T08:00:00+00:00' WHERE title LIKE 'oud%'")
            store.conn.execute("UPDATE signals SET published_at = '2026-11-28T08:00:00+00:00' WHERE title LIKE 'nieuw%'")
            store.conn.commit()
            old, new = sorted(content.clusters("discover"), key=lambda c: c.label != "oud onderwerp")
            self.assertEqual(new.latest, d("2026-11-28"))
            self.assertTrue(is_fresh(new, d("2026-12-01"), PLAN.rotation))
            self.assertFalse(is_fresh(old, d("2026-12-01"), PLAN.rotation))
            self.assertGreater(old.priority, new.priority)  # zonder voorrang zou het oude onderwerp winnen
            selection = Planner(PLAN, FACTS, content).select(slots_for_week(PLAN, d("2026-12-01"))[0])
            self.assertEqual(selection.cluster.label, "nieuw onderwerp")
        finally:
            store.close()
            tmp.cleanup()


class WeeklyPostsTests(unittest.TestCase):
    def test_three_ready_posts_each_with_a_short_head_line_and_the_text_alone(self):
        from fesocials.content.deliver import posts_messages
        from fesocials.content.feedback import group_concepts

        tmp, store, content = make_env()
        try:
            seed_cluster(store, content, phase="discover", theme="markt_context", label="uitleg netcongestie", n=3)
            seed_cluster(store, content, phase="trust", theme="rendement_risico", label="prijzen vallen tegen", n=4, pain=3, evidence=True)
            results = plan_week(Generator(ROOT, SETTINGS, content, GenerationTests.llm(self)), d("2026-12-01"))
            messages = posts_messages(results)
            self.assertEqual(len(messages), 1 + 3 * 2)
            self.assertIn("3 LinkedIn-posts", messages[0]["text"])
            for index, row in enumerate(r.draft for r in results):
                head, body = messages[1 + 2 * index]["text"], messages[2 + 2 * index]["text"]
                self.assertTrue(head.startswith(f"Post {index + 1} van 3"))
                self.assertIn(f"Concept-ID: {row.slot_date.isoformat()}", head)
                self.assertEqual(body, row.payload["post_text"])
            self.assertNotIn("REVIEW", "".join(m["text"] for m in messages))

            # Feedback op de kopregel of op de tekst komt bij het goede concept terecht.
            slack = [{"ts": f"{100 + i}.0", "text": m["text"], "bot_id": "B1"} for i, m in enumerate(messages)]
            groups = group_concepts(slack)
            self.assertEqual(sorted(groups), [r.draft.slot_date for r in results])
            self.assertEqual([m["text"] for m in groups[d("2026-12-03")]][1], results[1].draft.payload["post_text"])
        finally:
            store.close()
            tmp.cleanup()


class ModelSplitTests(unittest.TestCase):
    def test_classify_uses_the_cheap_model_and_writing_uses_the_writer_model(self):
        from fesocials.content.llm import make_llm

        plan_llm = dict(PLAN.llm)
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test", "LLM_MODEL": "", "WRITER_MODEL": ""}):
            classify = make_llm(ROOT, plan_llm)
            writer = make_llm(ROOT, plan_llm, role="writer")
        self.assertEqual(classify.model, "claude-haiku-5-5")
        self.assertEqual(writer.model, "claude-sonnet-5-5")
        self.assertGreaterEqual(writer._min_tokens, 16000)
        self.assertEqual(writer._timeout, 300)
        without = {k: v for k, v in plan_llm.items() if k != "writer_model"}
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test", "LLM_MODEL": "", "WRITER_MODEL": ""}):
            self.assertEqual(make_llm(ROOT, without, role="writer").model, "claude-haiku-5-5")

    def test_drafts_and_review_go_to_the_writer_and_never_to_the_classifier(self):
        tmp, store, content = make_env()
        try:
            seed_cluster(store, content, phase="discover", theme="markt_context", label="uitleg netcongestie", n=3)
            seed_cluster(store, content, phase="trust", theme="rendement_risico", label="prijzen vallen tegen", n=4, pain=3, evidence=True)
            writer = GenerationTests.llm(self)
            classifier = FakeLLM([])  # elke aanroep hierop zou een AssertionError geven
            results = plan_week(Generator(ROOT, SETTINGS, content, classifier, writer), d("2026-12-01"))
            self.assertTrue(all(r.draft for r in results))
            self.assertEqual(classifier.calls, [])
            self.assertTrue(writer.calls)
        finally:
            store.close()
            tmp.cleanup()
class VoiceTests(unittest.TestCase):
    """De post van 1 december: particulier, praat over zijn bron, en gebruikt labels. Moet afgekeurd worden."""

    BAD = (
        "Na 2027 stopt de saldering.\n\n"
        "Wat ik lees: de markt krimpt, terwijl steeds meer huishoudens investeren in batterijopslag. "
        "Het artikel waar ik dat in las, was afgekapt.\n\n"
        "Mijn standpunt: een goed ingestelde thuisbatterij kan helpen.\n\n"
        "Waar loop jij tegenaan?"
    )

    def test_the_post_from_december_first_is_rejected_on_all_three_points(self):
        draft = good_text("discover", post_text=self.BAD, hook="Na 2027 stopt de saldering.")
        found = codes(draft, context("discover"))
        self.assertTrue({"consumer", "meta", "label"} <= found, found)

    def test_a_business_post_without_source_talk_passes(self):
        self.assertFalse({"consumer", "meta", "label"} & codes(good_text("discover"), context("discover")))

    def test_every_draft_prompt_carries_the_hard_rules(self):
        for phase in ("discover", "trust", "buy"):
            text = (ROOT / "prompts" / f"draft_{phase}.md").read_text(encoding="utf-8")
            self.assertIn("## Harde regels", text, phase)
            self.assertIn("thuisbatterijen", text, phase)
            self.assertIn("afgekapt", text, phase)


class NonexistentOfferTests(unittest.TestCase):
    def test_a_scan_or_other_offer_that_does_not_exist_is_rejected_in_every_phase(self):
        for phase in ("discover", "trust", "buy"):
            draft = good_text(phase)
            draft["post_text"] = draft["post_text"].replace("\n\n", "\n\nDoe de battery control scan.\n\n", 1)
            self.assertIn("nonexistent", codes(draft, context(phase)), phase)
        self.assertNotIn("nonexistent", codes(good_text("buy"), context("buy")))

    def test_the_fact_sheet_and_prompts_no_longer_mention_a_scan(self):
        self.assertNotIn("control_scan", [offer.id for offer in FACTS.offers])
        for name in ("draft_buy", "draft_discover", "draft_trust", "review"):
            text = (ROOT / "prompts" / f"{name}.md").read_text(encoding="utf-8").lower()
            self.assertNotIn("battery control scan", text, name)


class OfferTests(unittest.TestCase):
    def test_offers_are_described_and_never_mention_a_fee(self):
        ids = {offer.id: offer for offer in FACTS.offers}
        self.assertEqual(set(ids), {"partner", "logistiek_makelaars"})
        for offer in ids.values():
            self.assertTrue(offer.description, offer.id)
            self.assertNotRegex(offer.description.lower(), r"vergoeding|commissie|aandeel|procent|€", offer.id)


class BrandRuleTests(unittest.TestCase):
    def test_the_signature_is_added_once_as_the_last_line_above_the_hashtags(self):
        from fesocials.content.generate import SIGNATURE, with_signature

        post = with_signature("Kern.\n\nUitwerking.\n\nVolle stroom vooruit.\n\n#netcongestie #opslag")
        self.assertEqual(post.count(SIGNATURE), 1)
        lines = post.splitlines()
        self.assertEqual(lines[-1], "#netcongestie #opslag")
        self.assertEqual(lines[-2], SIGNATURE)
        self.assertEqual(with_signature("Kern.\n\nUitwerking.").splitlines()[-1], SIGNATURE)

    def test_dashes_are_a_hard_rule(self):
        from fesocials.content.validators import HARD_CODES

        draft = good_text("discover")
        draft["post_text"] = draft["post_text"].replace("Dat is netcongestie, gewoon uitgelegd.", "Dat is netcongestie — gewoon uitgelegd.")
        self.assertIn("dash", codes(draft, context("discover")))
        self.assertIn("dash", HARD_CODES)

    def test_every_writing_prompt_follows_the_linkedin_method(self):
        for phase in ("discover", "trust", "buy"):
            text = (ROOT / "prompts" / f"draft_{phase}.md").read_text(encoding="utf-8")
            self.assertIn("wij-vorm", text, phase)
            self.assertIn("derde persoon", text, phase)
            self.assertIn("gedachtestreepjes", text, phase)
            self.assertNotIn("Stuur me een bericht", text, phase)
        self.assertEqual(set(PLAN.personas.values()), {"bedrijfspagina"})


class KnowledgeTests(unittest.TestCase):
    BUNDLE = """# Kennisbundel

## Inhoud

1. Niveau 3 · Stemcharter
2. Niveau 2 · Klanttaalgids
3. Niveau 4 · Prijsmodel (werkversie, niet citeren)

# 1. Niveau 3 · Stemcharter

Geen gedachtestreepjes.

# 2. Niveau 2 · Klanttaalgids

# 1. Waarom dit document

Klanttaal.

# 3. Niveau 4 · Prijsmodel (werkversie, niet citeren)

Geheim bedrag.
"""

    def test_only_the_configured_sections_are_loaded_and_subheadings_do_not_split(self):
        from fesocials.content.knowledge import load_knowledge

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data").mkdir()
            (root / "data" / "kennisbundel.md").write_text(self.BUNDLE, encoding="utf-8")
            config = {"path": "data/kennisbundel.md", "sections": ["Niveau 3 · Stemcharter", "Niveau 2 · Klanttaalgids"]}
            text = load_knowledge(root, config)
            self.assertIn("Geen gedachtestreepjes.", text)
            self.assertIn("Klanttaal.", text)  # het subkopje "# 1. Waarom dit document" splitst niet
            self.assertNotIn("Geheim bedrag", text)
            warnings: list[str] = []
            partial = load_knowledge(root, {**config, "sections": ["Niveau 3 · Stemcharter", "Niveau 9 · Bestaat niet"]}, warnings.append)
            self.assertIn("Geen gedachtestreepjes.", partial)  # wat er is, gaat mee
            self.assertIn("Niveau 9 · Bestaat niet", warnings[0])  # wat ontbreekt, wordt gemeld
            with self.assertRaises(ValueError):
                load_knowledge(root, {**config, "sections": ["Niveau 9 · Bestaat niet"]})
            # Een inhoudsopgave in een andere opmaak maakt niet uit.
            (root / "data" / "kennisbundel.md").write_text(self.BUNDLE.replace("## Inhoud", "**Inhoudsopgave**").replace("\n1. Niveau", "\n- Niveau"), encoding="utf-8")
            self.assertIn("Klanttaal.", load_knowledge(root, config))
            self.assertEqual(load_knowledge(Path(tmp) / "leeg", config), "")  # geen bundel: gewoon zonder

    def test_the_knowledge_goes_along_as_context_when_writing_and_reviewing(self):
        tmp, store, content = make_env()
        try:
            seed_cluster(store, content, phase="discover", theme="markt_context", label="uitleg netcongestie", n=3)
            seed_cluster(store, content, phase="trust", theme="rendement_risico", label="prijzen vallen tegen", n=4, pain=3, evidence=True)
            seen: list[str] = []

            class Recorder(FakeLLM):
                def complete(inner, system, user, *, max_tokens=None, context=""):
                    seen.append(context)
                    if "Je bent de eindredacteur" in system:
                        return json.dumps({"passed": True, "issues": []})
                    return json.dumps(raw_for(phase_of(system)))

            gen = Generator(ROOT, SETTINGS, content, Recorder([]), None, "KENNISBUNDEL")
            plan_week(gen, d("2026-12-01"))
            self.assertTrue(seen)
            self.assertTrue(all(c == "KENNISBUNDEL" for c in seen))
        finally:
            store.close()
            tmp.cleanup()

    def test_the_real_bundle_is_never_in_the_repository(self):
        self.assertIn("data/", (ROOT / ".gitignore").read_text(encoding="utf-8"))
        for path in ROOT.rglob("*.md"):
            if ".venv" in path.parts or "data" in path.parts:
                continue
            self.assertNotIn("Prijsmodel (werkversie, niet citeren)", path.read_text(encoding="utf-8", errors="ignore"), path)


class RedeliveryFeedbackTests(unittest.TestCase):
    def test_a_reaction_on_an_earlier_delivery_still_counts(self):
        from fesocials.content.feedback import sync_feedback

        tmp, store, content = make_env()
        try:
            head = "Post 1 van 3 · plaatsen op dinsdag 1 dec · Concept-ID: 2026-12-01"
            history = [
                {"ts": "100.0", "text": head, "bot_id": "B1", "reactions": [{"name": "white_check_mark"}]},
                {"ts": "101.0", "text": "De eerste versie van de post.", "bot_id": "B1"},
                {"ts": "500.0", "text": head, "bot_id": "B1"},  # een latere testrun, zonder reactie
                {"ts": "501.0", "text": "De tweede versie van de post.", "bot_id": "B1"},
            ]

            class Reader:
                def history(self, oldest):
                    return history

                def replies(self, ts):
                    return []

            report = sync_feedback(content, Reader(), now=datetime_utc("2026-12-10"))
            self.assertEqual(report.with_feedback, 1)
            item = content.feedback()[0]
            self.assertEqual(item.status, "geplaatst")
            self.assertEqual(item.draft_text, "De eerste versie van de post.")  # de tekst waarop gereageerd is
        finally:
            store.close()
            tmp.cleanup()


class BotDeliveryTests(unittest.TestCase):
    def test_with_a_bot_token_posts_go_to_the_same_channel_that_is_read_for_feedback(self):
        from types import SimpleNamespace

        from fesocials.content import commands

        posted: list[tuple[str, dict]] = []

        class Bot:
            channel = "C0CMX5LCHNZ"

            def post(self, message):
                posted.append((self.channel, message))

        config = SimpleNamespace(root=ROOT)
        with mock.patch.object(commands, "make_reader", return_value=Bot()), mock.patch.object(commands.time, "sleep"):
            with mock.patch.object(commands, "webhook_url", side_effect=AssertionError("webhook mag niet gebruikt worden")):
                self.assertTrue(commands._send(config, "test", [{"text": "a"}, {"text": "b"}]))
        self.assertEqual([c for c, _ in posted], ["C0CMX5LCHNZ", "C0CMX5LCHNZ"])


class SocialApiTests(unittest.TestCase):
    def test_posts_are_forwarded_once_as_drafts_and_never_published(self):
        from fesocials.content import socialapi

        tmp, store, content = make_env()
        try:
            seed_cluster(store, content, phase="discover", theme="markt_context", label="uitleg netcongestie", n=3)
            seed_cluster(store, content, phase="trust", theme="rendement_risico", label="prijzen vallen tegen", n=4, pain=3, evidence=True)
            rows = [r.draft for r in plan_week(Generator(ROOT, SETTINGS, content, GenerationTests.llm(self)), d("2026-12-01")) if r.draft]
            sent: list[str] = []

            def fake_send(key, text):
                sent.append(text)
                return f"post_{len(sent)}"

            first = socialapi.forward_drafts(content, rows, "sapi_key_test", send=fake_send)
            self.assertEqual(len(first.sent), 3)
            again = socialapi.forward_drafts(content, rows, "sapi_key_test", send=fake_send)
            self.assertEqual((len(again.sent), again.skipped), (0, 3))  # opnieuw leveren stuurt niets dubbel
            self.assertEqual(sent, [r.payload["post_text"] for r in rows])
        finally:
            store.close()
            tmp.cleanup()

    def test_the_request_is_a_draft_without_targets_schedule_or_publish(self):
        from fesocials.content import socialapi

        captured = {}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b'{"id": "post_123", "status": "draft"}'

        def fake_urlopen(request, timeout=None):
            captured["url"] = request.full_url
            captured["auth"] = request.get_header("Authorization")
            captured["body"] = json.loads(request.data.decode())
            return Response()

        with mock.patch.object(socialapi.urllib.request, "urlopen", fake_urlopen):
            self.assertEqual(socialapi.create_draft("sapi_key_test", "Tekst."), "post_123")
        self.assertEqual(captured["url"], "https://api.social-api.ai/v1/posts")
        self.assertEqual(captured["auth"], "Bearer sapi_key_test")
        self.assertEqual(captured["body"], {"text": "Tekst."})
        for forbidden in ("publish_now", "scheduled_at", "targets"):
            self.assertNotIn(forbidden, captured["body"])


class FocusTests(unittest.TestCase):
    def setUp(self):
        self.tmp, self.store, self.content = make_env()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def tag(self, label, topic):
        cluster = next(c for c in self.content.clusters() if c.label == label)
        for signal_id in cluster.item_ids:
            self.store.conn.execute("INSERT OR IGNORE INTO signal_topics (signal_id, topic_id) VALUES (?, ?)", (signal_id, topic))
        self.store.conn.commit()

    def test_one_focus_post_per_week_on_the_day_of_the_cycle_week(self):
        planner = Planner(PLAN, FACTS, self.content)
        focus = PLAN.focus[0]
        self.assertEqual(focus.id, "logistiek_makelaars")
        for start in ("2026-12-01", "2026-12-08", "2026-12-15", "2026-12-22"):
            slots = slots_for_week(PLAN, d(start))
            hits = [s for s in slots if planner.focus_for(s)]
            self.assertEqual(len(hits), 1, start)
        after = slots_for_week(PLAN, focus.until + timedelta(days=7))
        self.assertFalse(any(planner.focus_for(s) for s in after))  # na de einddatum geen focus meer

    def test_the_focus_slot_prefers_a_zero_emission_source_over_a_bigger_cluster(self):
        seed_cluster(self.store, self.content, phase="discover", theme="markt_context", label="groot onderwerp", n=6, pain=3)
        seed_cluster(self.store, self.content, phase="discover", theme="proces", label="ze-zone onderwerp", n=2, pain=1)
        self.tag("ze-zone onderwerp", "zero_emissie")
        tuesday = slots_for_week(PLAN, d("2026-12-01"))[0]
        selection = Planner(PLAN, FACTS, self.content).select(tuesday)
        self.assertIsNotNone(selection.focus)
        self.assertEqual(selection.cluster.label, "ze-zone onderwerp")

    def test_a_focus_buy_post_uses_the_offer_for_logistiek_makelaars(self):
        friday = next(s for s in slots_for_week(PLAN, d("2026-12-22")) if s.weekday == "fri")
        self.assertEqual(friday.cycle_week, 4)
        selection = Planner(PLAN, FACTS, self.content).select(friday)
        self.assertEqual((selection.buy.kind, selection.buy.id), ("offer", "logistiek_makelaars"))

    def test_the_briefing_goes_along_only_for_the_focus_post_and_slack_names_the_audience(self):
        from fesocials.content.deliver import posts_messages

        seed_cluster(self.store, self.content, phase="discover", theme="markt_context", label="uitleg netcongestie", n=3)
        seed_cluster(self.store, self.content, phase="trust", theme="rendement_risico", label="prijzen vallen tegen", n=4, pain=3, evidence=True)
        contexts: dict[str, str] = {}

        class Recorder(FakeLLM):
            def complete(inner, system, user, *, max_tokens=None, context=""):
                if "Je bent de eindredacteur" in system:
                    return json.dumps({"passed": True, "issues": []})
                contexts[phase_of(system)] = context
                return json.dumps(raw_for(phase_of(system)))

        gen = Generator(ROOT, SETTINGS, self.content, Recorder([]), None, "BUNDEL", {"logistiek_makelaars": "BRIEFING"})
        results = plan_week(gen, d("2026-12-01"))
        self.assertIn("BRIEFING", contexts["discover"])  # dinsdag in cyclusweek 1 is de focuspost
        self.assertNotIn("BRIEFING", contexts["trust"])
        self.assertIn("voor logistiek makelaars", posts_messages(results)[1]["text"])

    def test_the_offer_never_calls_the_makelaar_a_partner(self):
        offer = FACTS.offer("logistiek_makelaars")
        self.assertNotIn("partner", f"{offer.name} {offer.description}".lower())


class PublishDayTests(unittest.TestCase):
    def test_slack_names_monday_wednesday_and_friday_of_the_delivery_week(self):
        from fesocials.content.deliver import posts_messages

        tmp, store, content = make_env()
        try:
            seed_cluster(store, content, phase="discover", theme="markt_context", label="uitleg netcongestie", n=3)
            seed_cluster(store, content, phase="trust", theme="rendement_risico", label="prijzen vallen tegen", n=4, pain=3, evidence=True)
            results = plan_week(Generator(ROOT, SETTINGS, content, GenerationTests.llm(self)), d("2026-12-07"))
            self.assertEqual(PLAN.publish_days, ("mon", "wed", "fri"))
            heads = [m["text"] for m in posts_messages(results, PLAN.publish_days)[1::2]]
            self.assertIn("plaatsen op maandag 7 dec", heads[0])
            self.assertIn("plaatsen op woensdag 9 dec", heads[1])
            self.assertIn("plaatsen op vrijdag 11 dec", heads[2])
            self.assertIn("Concept-ID: 2026-12-08", heads[0])  # de koppeling voor feedback blijft gelijk
        finally:
            store.close()
            tmp.cleanup()

    def test_a_draft_for_the_linkedin_page_has_a_target_but_never_a_date_or_publish(self):
        from fesocials.content import socialapi

        captured = {}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b'{"id": "post_9", "status": "draft"}'

        def fake_urlopen(request, timeout=None):
            captured["body"] = json.loads(request.data.decode())
            return Response()

        with mock.patch.object(socialapi.urllib.request, "urlopen", fake_urlopen):
            socialapi.create_draft("sapi_key_test", "Tekst.", account="acc_linkedin")
        self.assertEqual(captured["body"]["targets"], [{"account_id": "acc_linkedin"}])
        self.assertNotIn("scheduled_at", captured["body"])
        self.assertNotIn("publish_now", captured["body"])


class SlackInputTests(unittest.TestCase):
    def test_loose_messages_become_input_news_becomes_product_news_and_threads_stay_feedback(self):
        from fesocials.content.feedback import sync_inputs

        tmp, store, content = make_env()
        try:
            messages = [
                {"ts": "100.1", "user": "U1", "text": "Een vervoerder met twaalf bussen vroeg vandaag of laden op zijn huidige aansluiting kan."},
                {"ts": "101.1", "user": "U1", "text": "Nieuws: Friday Flex stuurt nu ook laadpunten van derden aan."},
                {"ts": "102.1", "user": "U1", "text": "Dit is feedback in een thread onder een post, geen input.", "thread_ts": "50.0"},
                {"ts": "103.1", "bot_id": "B1", "text": "Post 1 van 3 · Concept-ID: 2026-12-08"},
                {"ts": "104.1", "user": "U1", "text": "kort"},
                {"ts": "105.1", "subtype": "channel_join", "text": "Storm is lid geworden van het kanaal, welkom allemaal."},
            ]
            replies: list[dict] = []

            class Bot:
                channel = "C1"

                def post(self, message):
                    replies.append(message)

            report = sync_inputs(store, content, Bot(), messages, "C1")
            self.assertEqual((report.inputs, report.news), (1, 1))
            rows = store.conn.execute("SELECT body, author FROM signals WHERE channel = 'slack'").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertIn("twaalf bussen", rows[0]["body"])
            self.assertEqual(rows[0]["author"], "")  # geen naam van de afzender
            self.assertEqual([n.what for n in content.news()], ["Friday Flex stuurt nu ook laadpunten van derden aan."])
            self.assertEqual({r["thread_ts"] for r in replies}, {"100.1", "101.1"})  # bevestiging in de thread

            again = sync_inputs(store, content, Bot(), messages, "C1")
            self.assertEqual((again.inputs, again.news), (0, 0))  # elk bericht één keer
        finally:
            store.close()
            tmp.cleanup()


class ContentRepeatTests(unittest.TestCase):
    def test_the_review_sees_earlier_posts_and_a_same_content_remark_rejects_the_draft(self):
        from fesocials.content.validators import hard_review

        tmp, store, content = make_env()
        try:
            seed_cluster(store, content, phase="discover", theme="markt_context", label="uitleg netcongestie", n=3)
            seed_cluster(store, content, phase="trust", theme="rendement_risico", label="prijzen vallen tegen", n=4, pain=3, evidence=True)
            plan_week(Generator(ROOT, SETTINGS, content, GenerationTests.llm(self)), d("2026-12-01"))
            reviews: list[str] = []

            class Reviewer(FakeLLM):
                def complete(inner, system, user, *, max_tokens=None, context=""):
                    if "Je bent de eindredacteur" in system:
                        reviews.append(user)
                        return json.dumps({"passed": True, "issues": []})
                    return json.dumps(raw_for(phase_of(system)))

            plan_week(Generator(ROOT, SETTINGS, content, Reviewer([])), d("2026-12-08"))
            self.assertTrue(reviews)
            self.assertIn("Eerdere posts", reviews[0])
            self.assertIn("2026-12-01 discover", reviews[0])
            self.assertTrue(hard_review(["13. Dit zegt hetzelfde als de post van 2026-12-01."]))
        finally:
            store.close()
            tmp.cleanup()


class AlreadyDeliveredTests(unittest.TestCase):
    def test_a_week_that_was_already_delivered_is_not_sent_again(self):
        from types import SimpleNamespace

        from fesocials.content import commands

        tmp, store, content = make_env()
        try:
            seed_cluster(store, content, phase="discover", theme="markt_context", label="uitleg netcongestie", n=3)
            seed_cluster(store, content, phase="trust", theme="rendement_risico", label="prijzen vallen tegen", n=4, pain=3, evidence=True)
            gen = Generator(ROOT, SETTINGS, content, GenerationTests.llm(self))
            for row in [r.draft for r in plan_week(gen, d("2026-12-08"))]:
                content.mark_delivered(row.slot_date, "week")
            sent: list = []
            config = SimpleNamespace(root=ROOT, database=Path(tmp.name) / "signals.db")
            args = SimpleNamespace(kind="week", date="2026-12-07", force=False, resend=False, print_only=False, channel="test", config=None)
            with mock.patch.object(commands, "_config", return_value=config), \
                 mock.patch.object(commands, "_open", return_value=(SimpleNamespace(close=lambda: None), content)), \
                 mock.patch.object(commands, "_generator", return_value=gen), \
                 mock.patch.object(commands, "_refresh"), \
                 mock.patch.object(commands, "_send", side_effect=lambda *a: sent.append(a) or True):
                self.assertEqual(commands.cmd_deliver(args), 0)
                self.assertEqual(sent, [])  # al geleverd: niets opnieuw
                commands.cmd_deliver(SimpleNamespace(**{**vars(args), "resend": True}))
                self.assertEqual(len(sent), 1)  # met --resend wel
        finally:
            store.close()
            tmp.cleanup()
