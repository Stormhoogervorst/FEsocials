"""Deterministische controles op een postconcept. Geen LLM, dus altijd hetzelfde antwoord.

Dit zijn de harde regels uit het plan: ze staan in code en niet alleen in de prompt.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from fesocials.content.settings import Facts
from fesocials.content.store import NewsItem

PLACEHOLDER = re.compile(r"\[INVULLEN:[^\]]*\]")
_SLIDE_NUMBER = re.compile(r"^\s*(?:slide\s*)?\d+\s*[.:)/-]?\s*", re.IGNORECASE)
SOFT_CTA = "Wil je weten hoe dit bij jouw situatie uitpakt? Stuur me een bericht."


@dataclass(frozen=True)
class Issue:
    code: str
    message: str
    severity: str = "error"  # error keurt af, warning wordt alleen getoond

    def __str__(self) -> str:
        prefix = "(waarschuwing) " if self.severity == "warning" else ""
        return f"{prefix}{self.message}"


@dataclass
class ValidationContext:
    facts: Facts
    phase: str
    format: str
    slot_year: int
    weekday: str = ""
    known_cluster_ids: set[str] = field(default_factory=set)
    source_texts: list[str] = field(default_factory=list)  # geanonimiseerde brontekst van de clusters
    raw_texts: list[str] = field(default_factory=list)  # originelen, alleen voor de citaatcontrole
    author_names: list[str] = field(default_factory=list)
    news: NewsItem | None = None
    length: tuple[int, int] = (0, 100000)
    rubric: str = ""
    news_ids: set[str] = field(default_factory=set)
    previous_hooks: list[str] = field(default_factory=list)  # hooks van eerdere posts
    previous_texts: list[str] = field(default_factory=list)  # teksten van eerdere posts

    def allowed_text(self) -> str:
        parts = [self.facts.text(), *self.source_texts]
        if self.news:
            parts.append(self.news.text())
        return "\n".join(parts)

    def strict_text(self) -> str:
        parts = [self.facts.strict_text()]
        if self.news:
            parts.append(self.news.text())
        return "\n".join(parts)


def draft_texts(draft: dict) -> list[str]:
    """Alle tekst die de lezer te zien krijgt, behalve de eerste reactie (die mag een link hebben)."""
    texts = [str(draft.get("hook") or ""), str(draft.get("post_text") or "")]
    for slide in draft.get("carousel_slides") or []:
        # Het nummer van een slide ("Slide 3", "3.") is geen getal in de inhoud.
        title = _SLIDE_NUMBER.sub("", str(slide.get("title") or ""))
        texts.extend([title, str(slide.get("text") or "")])
    poll = draft.get("poll") or {}
    if poll:
        texts.append(str(poll.get("question") or ""))
        texts.extend(str(option) for option in poll.get("options") or [])
    chart = draft.get("chart") or {}
    if chart:
        texts.extend([str(chart.get("data_question") or ""), str(chart.get("description") or "")])
    return [text for text in texts if text]


# --- getallen ------------------------------------------------------------------------------

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


def canonical_number(raw: str) -> str:
    text = raw
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+", text):
        text = text.replace(".", "")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def numbers_in(text: str) -> list[str]:
    return [canonical_number(match) for match in _NUMBER.findall(PLACEHOLDER.sub(" ", text))]


# --- patronen ------------------------------------------------------------------------------

_URL = re.compile(r"(?:https?://|www\.)\S+|\b[a-z0-9-]+\.(?:nl|com|eu|org|net|io|be|de)\b", re.IGNORECASE)
_MD_PATTERNS = (
    (re.compile(r"\*\*[^*\n]+\*\*"), "vetgedrukt met sterretjes"),
    (re.compile(r"(?<![\w*])\*[^*\s][^*\n]*\*(?![\w*])"), "cursief met sterretjes"),
    (re.compile(r"__[^_\n]+__"), "vet met underscores"),
    (re.compile(r"^\s{0,3}#{1,6}\s", re.MULTILINE), "een kop met #"),
    (re.compile(r"`[^`\n]+`"), "code met backticks"),
    (re.compile(r"\[[^\]\n]+\]\((?:https?://)?[^)\s]+\)"), "een markdown-link"),
    (re.compile(r"^\s*>\s", re.MULTILINE), "een citaatblok"),
    (re.compile(r"^\s*\*\s+\S", re.MULTILINE), "een opsomming met sterretjes"),
)
_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002B00-\U00002BFF\U0001F900-\U0001F9FF\u2190-\u21FF\uFE0F]"
)
_HASHTAG = re.compile(r"(?<![\w&])#\w+")
_FORBIDDEN_OPENERS = (
    "in de snel veranderende wereld",
    "in een snel veranderende wereld",
    "we zijn trots",
    "wij zijn trots",
    "trots om aan te kondigen",
    "trots om te melden",
)
_DELIVERY = re.compile(
    r"levertijd|leveringstijd|doorlooptijd|geleverd binnen|binnen \w+ (?:weken|maanden|dagen)"
    r"|op voorraad|direct leverbaar|beschikbare capaciteit|onze capaciteit|leveringscapaciteit",
    re.IGNORECASE,
)
_ALGORITHM = re.compile(
    r"algoritm|machine learning|\bAI\b|kunstmatige intelligentie|voorspelmodel|sturingslogica",
    re.IGNORECASE,
)
_RENDEMENT = re.compile(
    r"rendement|terugverdien|\broi\b|besparing|bespaar|opbrengst|verdien", re.IGNORECASE
)
_COMPANY = re.compile(
    r"\b(?:[A-Z][\w&-]*\s+){1,3}(?:B\.V\.|BV|N\.V\.|Group|Holding|Beheer)\b"
    r"|\b(?:Tuinbouwbedrijf|Kaasboerderij|Windmolenbatterij|Bouwbedrijf|Transportbedrijf)\s+[A-Z]\w+"
)
_HANDLE = re.compile(r"(?<!\w)(?:u|r)/[\w-]+|(?<!\w)@\w+")
_HARD_ACTIONS = {
    "gesprek": re.compile(
        r"gesprek (?:aanvragen|plannen|inplannen)|plan (?:een )?(?:kennismakings)?gesprek|neem contact op",
        re.IGNORECASE,
    ),
    "partner": re.compile(r"partner worden|aanmelden als partner|word partner", re.IGNORECASE),
}
# Aanbod dat Friday niet heeft. Een post die ernaar verwijst, wordt altijd afgekeurd.
_NONEXISTENT = re.compile(r"\b(?:\w*[- ]?scan|quickscan|webinar|whitepaper|e-?book|gratis download)\b", re.IGNORECASE)
_SOFT_ACTION = re.compile(r"stuur me een bericht", re.IGNORECASE)
_COMMON_CAPS = {
    "nederland",
    "europa",
    "linkedin",
    "friday",
    "energy",
    "tennet",
    "duitsland",
    "belgië",
    "nederlandse",
    "update",  # van de rubriek "Friday Update"
}


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def validate_draft(draft: dict, ctx: ValidationContext) -> list[Issue]:
    issues: list[Issue] = []
    texts = draft_texts(draft)
    body = "\n".join(texts)
    post = str(draft.get("post_text") or "")

    # 1. link, markdown, emoji, hashtags
    if _URL.search(body):
        issues.append(Issue("link", "Er staat een link of domeinnaam in de posttekst. Zet die in de eerste reactie."))
    for pattern, label in _MD_PATTERNS:
        if pattern.search(body):
            issues.append(Issue("markdown", f"Markdown in de tekst: {label}. Gebruik platte tekst."))
    if _EMOJI.search(body):
        issues.append(Issue("emoji", "Er staat een emoji of symbool in de tekst."))
    if len(_HASHTAG.findall(body)) > 3:
        issues.append(Issue("hashtags", "Meer dan drie hashtags."))
    lowered = _flat(post).casefold()
    for opener in _FORBIDDEN_OPENERS:
        if opener in lowered:
            issues.append(Issue("opener", f"Verboden openerzin: '{opener}'."))

    # 2. hook in de eerste twee regels, en geen product in de eerste alinea
    first_two = _flat(" ".join(_lines(post)[:2])).casefold()
    hook = _flat(str(draft.get("hook") or "")).casefold()
    if not hook or hook not in first_two:
        issues.append(Issue("hook", "De hook staat niet letterlijk in de eerste twee regels van de posttekst."))
    if ctx.phase in ("discover", "trust"):
        first_paragraph = post.strip().split("\n\n", 1)[0]
        names = [name for _, name, _ in ctx.facts.products] + ["Friday"]
        if any(re.search(rf"\b{re.escape(name)}\b", first_paragraph, re.IGNORECASE) for name in names):
            issues.append(Issue("product_first", "Productnaam of Friday in de eerste alinea van een Discover- of Trust-post."))
    if ctx.rubric and not post.lstrip().startswith(ctx.rubric):
        issues.append(Issue("rubric", f"De post begint niet met de rubrieknaam '{ctx.rubric}'."))

    # 3. getallen
    allowed = {canonical_number(n) for n in _NUMBER.findall(ctx.allowed_text())}
    allowed.update(str(ctx.slot_year + delta) for delta in (-1, 0, 1))
    strict = {canonical_number(n) for n in _NUMBER.findall(ctx.strict_text())}
    unknown = sorted({n for n in numbers_in(body) if n not in allowed})
    if unknown:
        issues.append(
            Issue(
                "number",
                "Getal(len) die nergens in het feitenblad, de case, het nieuws of de bron staan: "
                + ", ".join(unknown)
                + ". Haal ze weg of zet er [INVULLEN: ...] voor in de plaats.",
            )
        )
    for sentence in re.split(r"[.!?\n]+", PLACEHOLDER.sub(" ", body)):
        if _RENDEMENT.search(sentence):
            loose = sorted({n for n in (canonical_number(m) for m in _NUMBER.findall(sentence)) if n not in strict and n not in {str(ctx.slot_year + d) for d in (-1, 0, 1)}})
            if loose:
                issues.append(
                    Issue(
                        "rendement_number",
                        "Rendements- of besparingscijfer zonder publieke bron: "
                        + ", ".join(loose)
                        + ". public_numbers is leeg of bevat dit niet.",
                    )
                )
                break

    # 4. capaciteit, levertijd en algoritmes
    if _DELIVERY.search(body) and ctx.news is None:
        issues.append(Issue("delivery", "Uitspraak over levertijd of capaciteit buiten een productnieuws-item."))
    if _ALGORITHM.search(body) and not ctx.facts.public_algorithm_notes:
        issues.append(Issue("algorithm", "Uitspraak over algoritmes terwijl public_algorithm_notes leeg is."))

    # 5. cases, namen en feit-id's
    known_ids = ctx.facts.known_ids() | set(ctx.news_ids)
    for fact_id in draft.get("facts_used") or []:
        if str(fact_id) not in known_ids:
            code = "unknown_case" if str(fact_id).startswith("case.") else "unknown_fact"
            issues.append(Issue(code, f"Feit-id '{fact_id}' staat niet in het feitenblad, het casebestand of het nieuws."))
    allowed_text = ctx.allowed_text().casefold()
    for match in _COMPANY.finditer(body):
        if match.group(0).casefold() not in allowed_text:
            issues.append(
                Issue("unknown_name", f"Mogelijke klantnaam die niet in het casebestand staat: '{match.group(0)}'.")
            )
    flagged = _mid_sentence_capitals(body, allowed_text)
    if flagged:
        issues.append(
            Issue("capitals", "Hoofdletterwoorden die op een naam lijken: " + ", ".join(flagged) + ".", "warning")
        )

    # 6. privacy
    if _HANDLE.search(body):
        issues.append(Issue("handle", "Er staat een gebruikersnaam (@... of u/...) in de tekst."))
    lowered_body = body.casefold()
    for name in ctx.author_names:
        for token in re.split(r"[\s._-]+", name):
            if len(token) >= 4 and re.search(rf"\b{re.escape(token.casefold())}\b", lowered_body):
                issues.append(Issue("author_name", "De naam van een afzender uit de input staat in de tekst."))
                break
    if _copies_source(body, ctx.raw_texts):
        issues.append(Issue("quote", "Een stuk tekst komt letterlijk uit de input. Parafraseer."))

    # 7. actie bij de fase
    issues.extend(_check_action(draft, ctx, post))

    # 8. bronnen
    ids = [str(item) for item in draft.get("source_cluster_ids") or []]
    if ctx.phase in ("discover", "trust"):
        if not ids:
            issues.append(Issue("source", "Het concept heeft geen bron-cluster-id."))
        for cluster_id in ids:
            if cluster_id not in ctx.known_cluster_ids:
                issues.append(Issue("source", f"Bron-cluster '{cluster_id}' bestaat niet."))
    elif not (draft.get("facts_used") or ids):
        issues.append(Issue("source", "Een Buy-concept noemt geen bron (case, nieuws of aanbod) in facts_used."))

    # 9. eerste reactie
    comment = str(draft.get("first_comment") or "")
    for url in re.findall(r"https?://\S+", comment):
        if not (ctx.facts.website and url.startswith(ctx.facts.website) and "utm_source=" in url):
            issues.append(Issue("first_comment", "De link in de eerste reactie is niet de eigen website met UTM-parameters."))

    # 10. zakelijk, geen praat over de bron, geen labels
    issues.extend(_check_voice(body))

    # 11. herhaling van eerdere posts
    issues.extend(_check_repeat(draft, ctx))

    # 11. lengte (richtlijn)
    low, high = ctx.length
    if ctx.format == "text" and not (low <= len(post) <= high):
        issues.append(Issue("length", f"Lengte {len(post)} tekens, richtlijn {low} tot {high}.", "warning"))

    # 11. format
    slides = draft.get("carousel_slides") or []
    if ctx.format == "carousel" and not 6 <= len(slides) <= 9:
        issues.append(Issue("slides", f"Een carrousel heeft zes tot negen slides, dit zijn er {len(slides)}."))
    if ctx.format == "poll" and not draft.get("poll"):
        issues.append(Issue("poll", "Een poll mist vraag en opties."))
    if ctx.format == "chart" and not draft.get("chart"):
        issues.append(Issue("chart", "Een grafiek mist datavraag en beschrijving."))
    return issues


def _check_action(draft: dict, ctx: ValidationContext, post: str) -> list[Issue]:
    issues: list[Issue] = []
    lines = _lines(post)
    last = lines[-1] if lines else ""
    cta = str(draft.get("cta") or "").strip()
    present = [name for name, pattern in _HARD_ACTIONS.items() if pattern.search(post)]
    nonexistent = sorted({m.group(0).strip().lower() for m in _NONEXISTENT.finditer(f"{post}\n{cta}")})
    if nonexistent:
        issues.append(
            Issue(
                "nonexistent",
                "De post verwijst naar iets dat Friday niet heeft (" + ", ".join(nonexistent) + "). "
                "Gebruik alleen acties en aanbod uit het feitenblad.",
            )
        )
    if ctx.phase == "discover":
        if cta:
            issues.append(Issue("cta", "Een Discover-post heeft geen call-to-action, alleen een open vraag."))
        if present or _SOFT_ACTION.search(post):
            issues.append(Issue("cta", "Een Discover-post bevat een actie of verkoop. Sluit af met een open vraag."))
        if not last.endswith("?"):
            issues.append(Issue("cta", "Een Discover-post sluit af met een open vraag."))
    elif ctx.phase == "trust":
        if present:
            issues.append(Issue("cta", "Een Trust-post gebruikt alleen de zachte actie, geen harde actie."))
        if _flat(SOFT_CTA) not in _flat(post) or _flat(last) != _flat(SOFT_CTA):
            issues.append(Issue("cta", f"Een Trust-post eindigt met precies: '{SOFT_CTA}'"))
    elif ctx.phase == "buy":
        if len(present) != 1:
            issues.append(
                Issue(
                    "cta",
                    "Een Buy-post heeft precies één harde actie (gesprek aanvragen of partner worden)"
                    + (f", dit zijn er {len(present)}." if present else ", er staat er geen."),
                )
            )
        if not cta:
            issues.append(Issue("cta", "Een Buy-post vult cta met de ene harde actie."))
    return issues


def _mid_sentence_capitals(text: str, allowed: str) -> list[str]:
    found: list[str] = []
    for sentence in re.split(r"(?<=[.!?:])\s+|\n+", PLACEHOLDER.sub(" ", text)):
        words = sentence.split()
        for word in words[1:]:
            token = word.strip(".,;:!?()\"'")
            if re.fullmatch(r"[A-Z][a-zà-ÿ]{2,}", token) and token.casefold() not in _COMMON_CAPS:
                if token.casefold() not in allowed and token not in found:
                    found.append(token)
    return found[:6]


_CONSUMER = re.compile(
    r"\b(thuisbatterij\w*|huishoudens?|particulier\w*|consument\w*|gezinnen|bij je thuis|thuis laden)\b",
    re.IGNORECASE,
)
_META = re.compile(
    r"\b(afgekapt|ingekort|het artikel|dit artikel|een artikel|ik las|las ik|wat ik lees|volgens (het|een) (artikel|bericht|nieuws\w*)"
    r"|in het nieuws las|een bericht dat)\b",
    re.IGNORECASE,
)
_LABEL = re.compile(
    r"^\s*(mijn standpunt|wat ik lees|wat ik zie|kortom|conclusie|het punt is|samengevat|tl;?dr)\s*:",
    re.IGNORECASE | re.MULTILINE,
)


def _check_voice(body: str) -> list[Issue]:
    issues: list[Issue] = []
    consumer = sorted({m.group(0).lower() for m in _CONSUMER.finditer(body)})
    if consumer:
        issues.append(
            Issue(
                "consumer",
                "De post gaat over particulieren (" + ", ".join(consumer) + "). Schrijf voor bedrijven met een "
                "grootverbruikaansluiting, of laat dat deel weg.",
            )
        )
    meta = sorted({m.group(0).lower() for m in _META.finditer(body)})
    if meta:
        issues.append(
            Issue("meta", "De post praat over zijn bron (" + ", ".join(meta) + "). Schrijf vanuit eigen kennis, zonder naar de bron te verwijzen.")
        )
    labels = sorted({m.group(1).lower() for m in _LABEL.finditer(body)})
    if labels:
        issues.append(Issue("label", "Labels of tussenkopjes in de tekst (" + ", ".join(labels) + "). Haal ze weg."))
    return issues


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


def _check_repeat(draft: dict, ctx: ValidationContext) -> list[Issue]:
    issues: list[Issue] = []
    hook = set(_words(str(draft.get("hook") or "")))
    for previous in ctx.previous_hooks:
        old = set(_words(previous))
        if hook and old and len(hook & old) / len(hook | old) >= 0.6:
            issues.append(
                Issue("repeat", f"De hook lijkt te veel op een eerdere hook ('{previous}'). Kies een andere opening.")
            )
            break
    # Vaste zinnen (de zachte actie, de rubriek) komen bewust steeds terug en tellen niet mee.
    fixed = [SOFT_CTA, ctx.rubric] if ctx.rubric else [SOFT_CTA]

    def strip(text: str) -> str:
        for phrase in fixed:
            text = text.replace(phrase, " ")
        return text

    if _copies_source(strip(str(draft.get("post_text") or "")), [strip(t) for t in ctx.previous_texts], size=8):
        issues.append(
            Issue("repeat", "Een stuk tekst komt letterlijk uit een eerdere post. Schrijf het nieuw, met een andere invalshoek.")
        )
    return issues


def _copies_source(text: str, raw_texts: list[str], size: int = 7) -> bool:
    words = re.findall(r"\w+", text.casefold())
    if len(words) < size:
        return False
    grams = {tuple(words[i : i + size]) for i in range(len(words) - size + 1)}
    for raw in raw_texts:
        source = re.findall(r"\w+", raw.casefold())
        for i in range(len(source) - size + 1):
            if tuple(source[i : i + size]) in grams:
                return True
    return False


# Harde regels: hierop wordt een post afgekeurd. Feiten, privacy, doelgroep, bestaand aanbod en herhaling.
# Al het andere (toon, opbouw, actie, lengte, opmaak) is zacht: dat leest de redactie zelf na.
HARD_CODES = {
    "number",
    "rendement_number",
    "unknown_case",
    "unknown_fact",
    "unknown_name",
    "delivery",
    "algorithm",
    "handle",
    "author_name",
    "quote",
    "consumer",
    "nonexistent",
    "meta",
    "repeat",
}
# Punten uit prompts/review.md die hard zijn: 5 feiten, 7 privacy, 9 zakelijk, 10 bron, 12 bestaand aanbod.
HARD_REVIEW_POINTS = {5, 7, 9, 10, 12}


def hard(issues: list[Issue]) -> list[Issue]:
    return [issue for issue in issues if issue.severity == "error" and issue.code in HARD_CODES]


def hard_review(issues: list[str]) -> list[str]:
    """Review-opmerkingen over een hard punt. Een opmerking zonder puntnummer telt als zacht."""
    out = []
    for issue in issues:
        match = re.match(r"\s*(?:punt\s*)?(\d+)\b", issue, re.IGNORECASE)
        if match and int(match.group(1)) in HARD_REVIEW_POINTS:
            out.append(issue)
    return out


def blocking(issues: list[Issue]) -> list[Issue]:
    return [issue for issue in issues if issue.severity == "error"]
