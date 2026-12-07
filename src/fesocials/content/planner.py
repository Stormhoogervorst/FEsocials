from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from fesocials.content.settings import PlanConfig, Facts, Case, Focus, Offer, Rotation, WEEKDAYS
from fesocials.content.store import Cluster, ContentStore, DraftRow, NewsItem, Usage


@dataclass(frozen=True)
class SlotPlan:
    date: date
    weekday: str
    phase: str
    cycle_week: int
    from_flex: bool = False


@dataclass(frozen=True)
class BuyItem:
    kind: str  # news, case, offer
    id: str
    label: str


@dataclass
class Selection:
    slot: SlotPlan
    phase: str
    format: str
    persona: str
    cluster: Cluster | None = None
    warm_cluster: Cluster | None = None
    buy: BuyItem | None = None
    trust_case: Case | None = None
    fallback: bool = False
    rubric: str = ""
    notes: list[str] = field(default_factory=list)
    problem: str = ""
    focus: Focus | None = None  # deze post is voor een speciale doelgroep (zie content_plan.yaml, focus)

    def usage(self) -> list[tuple[str, str, str, int | None]]:
        rows: list[tuple[str, str, str, int | None]] = []
        if self.cluster:
            rows.append(("cluster", self.cluster.id, self.phase, self.cluster.frequency))
        if self.warm_cluster:
            rows.append(("cluster", self.warm_cluster.id, "buy", self.warm_cluster.frequency))
        if self.buy:
            rows.append((self.buy.kind, self.buy.id, "buy", None))
        if self.trust_case:
            rows.append(("case", self.trust_case.id, "trust", None))
        return rows


def week_start(anchor: date) -> date:
    """De dinsdag waarmee de postweek begint. Een maandag hoort bij de week erna:
    het overzicht van maandag gaat over dinsdag tot en met vrijdag."""
    if anchor.weekday() == 0:
        anchor += timedelta(days=1)
    return anchor - timedelta(days=(anchor.weekday() - 1) % 7)


def cycle_week(plan: PlanConfig, on: date) -> int:
    """Cyclusweek 1 tot 4. De cyclus begint op cycle_start_date, een dinsdag."""
    return ((on - plan.cycle_start).days // 7) % 4 + 1


def cycle_begin(plan: PlanConfig, on: date) -> date:
    return plan.cycle_start + timedelta(days=28 * ((on - plan.cycle_start).days // 28))


def slots_for_week(plan: PlanConfig, start: date) -> list[SlotPlan]:
    start = week_start(start)
    week = cycle_week(plan, start)
    if plan.posts_per_week == 2:
        layout = {k: v for k, v in plan.two_per_week.items() if k in WEEKDAYS}
    else:
        layout = plan.slots
    slots: list[SlotPlan] = []
    for weekday, phase in layout.items():
        flex = phase == "flex"
        if flex:
            phase = plan.flex_pattern[week - 1]
        if (
            plan.posts_per_week == 2
            and weekday == "thu"
            and week == int(plan.two_per_week.get("thu_buy_in_cycle_week") or 0)
        ):
            phase = "buy"
        day = start + timedelta(days=(WEEKDAYS.index(weekday) - 1) % 7)
        slots.append(SlotPlan(day, weekday, phase, week, flex))
    return sorted(slots, key=lambda slot: slot.date)


def cluster_eligible(cluster: Cluster, usage: Usage | None, on: date, rotation: Rotation) -> bool:
    """Een cluster is vrij als het nog niet gebruikt is, als de rustperiode voorbij is,
    of als de frequentie sinds het gebruik sterk is gestegen."""
    if usage is None:
        return True
    days = abs((on - usage.used_on).days)
    if days >= rotation.cluster_weeks * 7:
        return True
    if days < rotation.min_return_weeks * 7:
        return False  # te kort geleden, hoe hard het cluster ook groeit
    base = usage.frequency or 0
    return cluster.frequency >= max(base * rotation.growth_factor, base + rotation.growth_min_extra)


def is_fresh(cluster: Cluster, on: date, rotation: Rotation) -> bool:
    return cluster.latest is not None and 0 <= (on - cluster.latest).days <= rotation.fresh_days


def _weeks_since(usage: Usage | None, on: date) -> float | None:
    if usage is None:
        return None
    return abs((on - usage.used_on).days) / 7


class Planner:
    def __init__(self, plan: PlanConfig, facts: Facts, content: ContentStore) -> None:
        self.plan = plan
        self.facts = facts
        self.content = content
        self.exclude: set[str] = set()  # bronnen die voor dit slot al geprobeerd en afgekeurd zijn

    # --- hoofdingang -----------------------------------------------------------------------

    def select(self, slot: SlotPlan, phase: str | None = None) -> Selection:
        """Kiest fase, bron en format voor een slot. phase forceert een andere fase dan het slot heeft;
        bronnen in self.exclude (zoals "cluster:c0003" of "case:stamhuis") worden overgeslagen."""
        prior = self._prior(slot.date)
        notes: list[str] = []
        buy: BuyItem | None = None
        fallback = bool(phase and phase != slot.phase)
        if fallback:
            notes.append(f"Geen goedgekeurde {slot.phase}-post gelukt: uitgeweken naar {phase}.")
        phase = phase or slot.phase
        focus = self.focus_for(slot)
        if phase == "buy" and focus and focus.offer and f"offer:{focus.offer}" not in self.exclude:
            offer = self.facts.offer(focus.offer)
            if offer:
                buy = BuyItem("offer", offer.id, offer.name)
                notes.append(f"Focus {focus.label}: aanbod {offer.name}.")
        if phase == "buy" and buy is None:
            buy = self.pick_buy(slot.date, prior)
            if buy is None:
                order = self.fallback_order(slot)
                # De eerste fase met een vrij cluster; staat er in beide niets, dan blijft het de eerste.
                phase = next(
                    (p for p in order if self._pick_cluster(p, slot.date, prior, None, []) is not None),
                    order[0],
                )
                fallback = True
                notes.append(f"Buy-pool is leeg: fallback naar {phase}.")
        selection = Selection(
            slot=slot,
            phase=phase,
            format="text",
            persona=self.plan.personas[phase],
            buy=buy,
            fallback=fallback,
            notes=notes,
            focus=focus,
        )
        if phase == "buy":
            selection.warm_cluster = self._pick_cluster("buy", slot.date, None, None, [])
            if slot.weekday == "fri":
                selection.rubric = "Friday Update"
            return selection

        cluster = self._pick_cluster(phase, slot.date, prior, selection, notes)
        if cluster is None:
            selection.problem = f"geen vrij {phase}-cluster beschikbaar"
            return selection
        selection.cluster = cluster
        selection.persona = self.plan.persona_overrides.get(cluster.theme, selection.persona)
        if phase == "trust":
            self._trust_format(selection, prior)
        elif phase == "discover":
            selection.format = self._discover_format(prior)
        return selection

    # --- fase en bron ----------------------------------------------------------------------

    def focus_for(self, slot: SlotPlan) -> Focus | None:
        """De focus die op dit slot valt: tot de einddatum één post per week, op de dag per cyclusweek."""
        for focus in self.plan.focus:
            if slot.date <= focus.until and focus.weekdays[(slot.cycle_week - 1) % 4] == slot.weekday:
                return focus
        return None

    def fallback_phase(self, slot: SlotPlan) -> str:
        return self.fallback_order(slot)[0]

    def fallback_order(self, slot: SlotPlan) -> list[str]:
        """De fase die in de lopende cyclus het verst onder zijn target zit, gemeten als het deel van
        de target dat nog mist, en dan de andere. Bij gelijke stand gaat trust voor discover."""
        begin = cycle_begin(self.plan, slot.date)
        counts = self.content.phase_counts(begin, slot.date - timedelta(days=1))

        def shortfall(phase: str) -> float:
            target = self.plan.targets.get(phase, 0)
            return (target - counts.get(phase, 0)) / target if target else float("-inf")

        if shortfall("trust") >= shortfall("discover"):
            return ["trust", "discover"]
        return ["discover", "trust"]

    def pick_buy(self, on: date, prior: DraftRow | None) -> BuyItem | None:
        rotation = self.plan.rotation
        weeks = rotation.buy_weeks
        pool = set(self.plan.buy_pool)
        if "product_news" in pool:
            for item in self.content.news(unused_only=True):
                if f"news:{item.id}" not in self.exclude:
                    return BuyItem("news", str(item.id), _clip(item.what))
        previous_kind = (prior.selection.get("buy") or {}).get("kind") if prior else None

        cases: list[BuyItem] = []
        if "cases" in pool:
            ranked = sorted(self.facts.cases, key=lambda case: -case.filled)
            for case in ranked:
                seen = _weeks_since(self.content.last_usage("case", case.id, "buy"), on)
                if (seen is None or seen >= weeks) and f"case:{case.id}" not in self.exclude:
                    cases.append(BuyItem("case", case.id, case.name))
        offers: list[BuyItem] = []
        if "offers" in pool:
            ranked_offers = sorted(self.facts.offers, key=lambda offer: not offer.description)
            for offer in ranked_offers:
                seen = _weeks_since(self.content.last_usage("offer", offer.id, "buy"), on)
                if (seen is None or seen >= weeks) and f"offer:{offer.id}" not in self.exclude:
                    offers.append(BuyItem("offer", offer.id, offer.name))
        # Wissel af tussen cases en aanbod, zodat de vrijdag niet steeds hetzelfde laat zien.
        ordered = (offers + cases) if previous_kind == "case" else (cases + offers)
        return ordered[0] if ordered else None

    def _prior(self, on: date) -> DraftRow | None:
        return self.content.last_draft_before(on)

    def _score(self, cluster: Cluster, on: date) -> float:
        """Prioriteit, met voorrang voor wat nu speelt: zo blijven de posts actueel."""
        return cluster.priority * (self.plan.rotation.fresh_factor if is_fresh(cluster, on, self.plan.rotation) else 1)

    def _pick_cluster(
        self,
        phase: str,
        on: date,
        prior: DraftRow | None,
        selection: Selection | None,
        notes: list[str],
    ) -> Cluster | None:
        candidates = [
            cluster
            for cluster in self.content.clusters(phase)
            if f"cluster:{cluster.id}" not in self.exclude
            and cluster_eligible(cluster, self.content.last_usage("cluster", cluster.id), on, self.plan.rotation)
        ]
        candidates.sort(key=lambda c: (-self._score(c, on), -c.frequency, c.id))
        focus = selection.focus if selection else None
        if focus and focus.topics and candidates:
            def rank(c: Cluster) -> int:
                found = self.content.cluster_topics(c)
                return next((i for i, t in enumerate(focus.topics) if t in found), len(focus.topics))

            matching = [c for c in candidates if rank(c) < len(focus.topics)]
            if matching:
                candidates = sorted(matching, key=rank)  # stabiel: binnen een onderwerp blijft de prioriteit
                return candidates[0]
            notes.append(f"Focus {focus.label}: geen bron over {', '.join(focus.topics)}; gewone keuze.")
        if not candidates:
            return None
        if prior is None:
            return candidates[0]
        prev_theme = str(prior.selection.get("theme") or "")
        prev_segment = str(prior.selection.get("segment") or "")

        def other_theme(c: Cluster) -> bool:
            return not prev_theme or c.theme != prev_theme

        def other_segment(c: Cluster) -> bool:
            return not prev_segment or prev_segment == "onbekend" or c.segment in ("onbekend", "") or c.segment != prev_segment

        for chosen in (
            [c for c in candidates if other_theme(c) and other_segment(c)],
            [c for c in candidates if other_theme(c)],
        ):
            if chosen:
                if chosen[0] is not candidates[0]:
                    notes.append("Gekozen met themaspreiding: een hoger cluster viel af.")
                return chosen[0]
        notes.append("Themaspreiding niet mogelijk: alleen clusters over hetzelfde thema beschikbaar.")
        return candidates[0]

    # --- format ----------------------------------------------------------------------------

    def _discover_format(self, prior: DraftRow | None) -> str:
        formats = self.plan.formats["discover"]
        last = self._last_format("discover", prior)
        if last in formats:
            return formats[(formats.index(last) + 1) % len(formats)]
        return formats[0]

    def _last_format(self, phase: str, prior: DraftRow | None) -> str | None:
        anchor = prior.slot_date + timedelta(days=1) if prior else None
        if anchor is None:
            return None
        for draft in self.content.drafts_before(anchor, 12):
            if draft.phase == phase:
                return draft.format
        return None

    def _trust_format(self, selection: Selection, prior: DraftRow | None) -> None:
        cluster = selection.cluster
        if cluster is None:
            return
        if not cluster.evidence_available:
            # Geen bewijs om stellig te antwoorden: een vraag aan de doelgroep levert nieuwe input.
            if "poll" in self.plan.formats["trust"]:
                selection.format = "poll"
                selection.notes.append("Geen bewijs voor dit bezwaar: poll in plaats van een stellige post.")
            else:
                selection.format = self.plan.formats["trust"][0]
                selection.notes.append("Geen bewijs voor dit bezwaar: een open vraag in plaats van een stellig antwoord.")
            return
        selection.format = self.plan.formats["trust"][0]
        last = self._last_format("trust", prior)
        if last == "carousel" or "carousel" not in self.plan.formats["trust"]:
            return
        for case in sorted(self.facts.cases, key=lambda c: -c.filled):
            if not (case.situation or case.learnings):
                continue  # een casus-carrousel zonder inhoud wordt één grote placeholder
            seen = _weeks_since(self.content.last_usage("case", case.id, "trust"), selection.slot.date)
            if seen is None or seen >= self.plan.rotation.buy_weeks:
                selection.trust_case = case
                selection.format = "carousel"
                return


def _clip(text: str, limit: int = 60) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
