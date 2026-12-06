"""Deterministic first-pass subject detection using small extensible lexicons."""

from dataclasses import dataclass
import re

from app.schemas.query_understanding import SubjectType


@dataclass(frozen=True)
class SubjectCandidate:
    name: str
    subject_type: SubjectType
    confidence: float
    context: str | None = None
    aspects: tuple[str, ...] = ()


# The bounded lexicon keeps this initial module explainable and replaceable.
_KNOWN_SUBJECTS: tuple[tuple[str, SubjectType, str], ...] = (
    ("SpaceX", SubjectType.COMPANY_OR_BRAND, r"Space\s*X"),
    ("Tesla Model 3", SubjectType.PRODUCT, "tesla model 3"),
    ("iPhone 16", SubjectType.PRODUCT, "iphone 16"),
    ("Galaxy S24", SubjectType.PRODUCT, "galaxy s24"),
    ("Pixel 9", SubjectType.PRODUCT, "pixel 9"),
    ("PlayStation 5", SubjectType.PRODUCT, "playstation 5"),
    ("iPhone", SubjectType.PRODUCT, "iphone"),
    ("Galaxy", SubjectType.PRODUCT, "galaxy"),
    ("Taylor Swift", SubjectType.PERSON, "taylor swift"),
    ("Elon Musk", SubjectType.PERSON, "elon musk"),
    ("Greta Thunberg", SubjectType.PERSON, "greta thunberg"),
    ("Joe Biden", SubjectType.PERSON, "joe biden"),
    ("Donald Trump", SubjectType.PERSON, "donald trump"),
    ("Ada Lovelace", SubjectType.PERSON, "ada lovelace"),
    ("Barack Obama", SubjectType.PERSON, "barack obama"),
    ("Olympics", SubjectType.EVENT, "olympics"),
    ("World Cup", SubjectType.EVENT, "world cup"),
    ("Super Bowl", SubjectType.EVENT, "super bowl"),
    ("COP28", SubjectType.EVENT, "cop28"),
    ("Samsung", SubjectType.COMPANY_OR_BRAND, "samsung"),
    ("Apple", SubjectType.COMPANY_OR_BRAND, "apple"),
    ("Google", SubjectType.COMPANY_OR_BRAND, "google"),
    ("Microsoft", SubjectType.COMPANY_OR_BRAND, "microsoft"),
    ("Tesla", SubjectType.COMPANY_OR_BRAND, "tesla"),
    ("Nike", SubjectType.COMPANY_OR_BRAND, "nike"),
    ("Sony", SubjectType.COMPANY_OR_BRAND, "sony"),
    ("Meta", SubjectType.COMPANY_OR_BRAND, "meta"),
    ("OpenAI", SubjectType.COMPANY_OR_BRAND, "openai"),
    ("electric vehicles", SubjectType.TOPIC, "electric vehicles?"),
    ("climate change", SubjectType.TOPIC, "climate change"),
    ("artificial intelligence", SubjectType.TOPIC, r"artificial intelligence|\bai\b"),
    ("remote work", SubjectType.TOPIC, "remote work"),
    ("renewable energy", SubjectType.TOPIC, "renewable energy"),
    ("social media", SubjectType.TOPIC, "social media"),
    ("mental health", SubjectType.TOPIC, "mental health"),
    ("cryptocurrency", SubjectType.TOPIC, r"cryptocurrency|\bcrypto\b"),
)

# Surface forms accepted by the relevance matcher for canonical entity names.
SUBJECT_ALIASES: dict[str, tuple[str, ...]] = {
    "spacex": ("Space X",),
    "electric vehicles": ("electric vehicle",),
    "artificial intelligence": ("AI",),
    "cryptocurrency": ("crypto",),
}

_CLAIM_PREFIX = re.compile(
    r"^(?:is it true that|is the claim true that|evaluate the claim that|claim\s*:\s*)\s*",
    re.IGNORECASE,
)
_COMPARISON_PREFIX = re.compile(
    r"^\s*(?:compare|comparison of|compare between)\s+", re.IGNORECASE
)
_COMPARISON_INFIX = re.compile(
    r"^\s*(.+?)\s+(?:versus|vs\.?|compared with|compared to|compare with|compare to)\s+(.+?)\s*[?.!]*$",
    re.IGNORECASE,
)
_GENERIC_PREFIX = re.compile(
    r"^(?:what do people think about|public opinion on|opinions? (?:about|on)|"
    r"reviews? (?:of|for)|discussions? (?:about|on)|tell me about|what is|who is)\s+",
    re.IGNORECASE,
)
_COMPARISON_SPLIT = re.compile(r"\s*,\s*|\s+(?:and|versus|vs\.?|to)\s+", re.IGNORECASE)


def _known_matches(text: str) -> list[SubjectCandidate]:
    matches: list[tuple[int, int, str, SubjectType]] = []
    for pattern, label in (
        (r"\bSamsung\s+Galaxy\s+S\d{1,2}\b", "Samsung Galaxy S"),
        (r"\bGoogle\s+Pixel(?:\s+\d{1,2})?\b", "Google Pixel"),
    ):
        for match in re.finditer(pattern, text, re.IGNORECASE):
            matches.append((match.start(), match.end(), match.group(0), SubjectType.PRODUCT))
    for canonical, subject_type, pattern in sorted(
        _KNOWN_SUBJECTS, key=lambda item: len(item[0]), reverse=True
    ):
        for match in re.finditer(rf"(?<!\w)(?:{pattern})(?!\w)", text, re.IGNORECASE):
            if not any(match.start() < end and match.end() > start for start, end, *_ in matches):
                matches.append((match.start(), match.end(), canonical, subject_type))

    output: list[SubjectCandidate] = []
    seen: set[str] = set()
    for start, _end, canonical, subject_type in sorted(matches):
        key = canonical.casefold()
        if key in seen:
            continue
        seen.add(key)
        confidence = 0.88 if subject_type != SubjectType.TOPIC else 0.78
        if canonical == "Apple" and re.search(r"\b(fruit|juice|orchard|pie)\b", text, re.I):
            subject_type = SubjectType.OTHER
            confidence = 0.6
        name = canonical
        if canonical == "Samsung Galaxy S":
            exact = re.search(r"\bSamsung\s+Galaxy\s+S\d{1,2}\b", text, re.I)
            name = exact.group(0) if exact else canonical
        elif canonical == "Google Pixel":
            exact = re.search(r"\bGoogle\s+Pixel(?:\s+\d{1,2})?\b", text, re.I)
            name = exact.group(0) if exact else canonical
        output.append(SubjectCandidate(name, subject_type, confidence))
    return output


def _comparison_candidates(text: str) -> list[SubjectCandidate]:
    match = _COMPARISON_PREFIX.match(text)
    if match:
        tail = text[match.end() :].strip().rstrip("?.!")
        # Remove an optional leading "between" after "compare".
        tail = re.sub(r"^between\s+", "", tail, flags=re.IGNORECASE)
    else:
        infix = _COMPARISON_INFIX.match(text)
        if not infix:
            return []
        first = re.sub(r"^(?:how does|how do|what is the difference between)\s+", "", infix.group(1), flags=re.I)
        tail = f"{first} and {infix.group(2)}"
    candidates: list[SubjectCandidate] = []
    seen: set[str] = set()
    for part in _COMPARISON_SPLIT.split(tail):
        matched_known = _known_matches(part)
        if matched_known:
            for known_subject in matched_known:
                key = known_subject.name.casefold()
                if key not in seen:
                    seen.add(key)
                    candidates.append(known_subject)
            continue
        cleaned = re.sub(r"^(?:the|company|brand|product)\s+", "", part.strip(), flags=re.I)
        cleaned = re.sub(r"\s+(?:company|brand|products?)$", "", cleaned, flags=re.I)
        cleaned = cleaned.strip(" .!?\"'")
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key not in seen:
            seen.add(key)
            organization = re.fullmatch(
                r"[\w&.-]+(?:\s+[\w&.-]+)*\s+(?:Inc\.?|Corp\.?|Company|Ltd\.?|LLC)",
                cleaned,
                flags=re.I,
            )
            subject_type = (
                SubjectType.COMPANY_OR_BRAND if organization else SubjectType.OTHER
            )
            candidates.append(
                SubjectCandidate(cleaned, subject_type, 0.55 if organization else 0.4)
            )
    return candidates


def identify_subjects(text: str) -> tuple[list[SubjectCandidate], bool]:
    """Return all recognized subjects and whether the query is an explicit claim."""
    claim_match = _CLAIM_PREFIX.match(text.strip())
    claim_query = claim_match is not None
    if re.fullmatch(r"\s*is this claim true\s*\??\s*", text, re.I):
        return [], True
    subjects = _known_matches(text)

    if claim_match:
        claim_text = text.strip()[claim_match.end() :].strip(" .?!")
        if claim_text:
            subjects.insert(0, SubjectCandidate(claim_text[:200], SubjectType.CLAIM, 0.82))

    comparison_subjects = _comparison_candidates(text)
    if len(comparison_subjects) > len(subjects):
        subjects = comparison_subjects

    if not subjects and not claim_query:
        fallback = _GENERIC_PREFIX.sub("", text.strip()).strip(" ?!.,")
        fallback = re.sub(r"^(?:the|about|regarding)\s+", "", fallback, flags=re.I).strip()
        organization = re.search(
            r"\b([A-Z][\w&.-]*(?:\s+[A-Z][\w&.-]*)*\s+(?:Inc\.?|Corp\.?|Company|Ltd\.?|LLC))\b",
            fallback,
        )
        if organization:
            subjects = [
                SubjectCandidate(organization.group(1), SubjectType.COMPANY_OR_BRAND, 0.55)
            ]
        elif fallback and len(fallback.split()) >= 2:
            subjects = [SubjectCandidate(fallback[:200], SubjectType.TOPIC, 0.62)]
        elif fallback:
            subjects = [SubjectCandidate(fallback[:200], SubjectType.OTHER, 0.3)]

    # Deduplicate by exact subject label without discarding distinct entities.
    deduplicated: list[SubjectCandidate] = []
    seen_names: set[str] = set()
    for subject in subjects:
        key = subject.name.casefold()
        if key not in seen_names:
            seen_names.add(key)
            deduplicated.append(subject)
    enriched: list[SubjectCandidate] = []
    for subject in deduplicated:
        local_match = re.search(re.escape(subject.name) + r"\s+([^,?.!]+)", text, re.I)
        local = local_match.group(1).strip() if local_match else ""
        local = re.sub(r"\b(?:and|versus|vs\.?)\b.*$", "", local, flags=re.I).strip()
        # Relationship wording after a known entity describes the research
        # question, not additional entity context for relevance matching.
        if re.match(r"^(?:owner|ownership)\b", local, re.I):
            enriched.append(subject)
            continue
        if subject.name.casefold() == "taylor swift" and re.search(r"\bconcert\b", text, re.I):
            enriched.append(SubjectCandidate(subject.name, subject.subject_type, subject.confidence, "concert"))
            continue
        if local:
            aspect_pairs = (
                ("reputation", r"reputation"),
                ("camera quality", r"camera(?:\s+quality)?"),
                ("quality", r"\b(?:good|bad|quality)\b"),
            )
            aspects = tuple(label for label, pattern in aspect_pairs if re.search(pattern, local, re.I))
            enriched.append(SubjectCandidate(subject.name, subject.subject_type, subject.confidence, local[:200], aspects))
        else:
            enriched.append(subject)
    if re.search(r"\bTaylor Swift concert\b", text, re.I):
        enriched.append(
            SubjectCandidate(
                "Taylor Swift concert",
                SubjectType.EVENT,
                0.78,
                "concert reviews" if re.search(r"\breviews?\b", text, re.I) else "concert",
            )
        )
    # In a comparison, the named concert is the target. Keep the performer as
    # context rather than adding a redundant third comparison candidate.
    explicit_comparison = bool(
        _COMPARISON_PREFIX.match(text) or _COMPARISON_INFIX.search(text)
    )
    if explicit_comparison:
        event_names = [
            subject.name.casefold()
            for subject in enriched
            if subject.subject_type == SubjectType.EVENT
        ]
        enriched = [
            subject
            for subject in enriched
            if not (
                subject.subject_type == SubjectType.PERSON
                and any(
                    event_name.startswith(subject.name.casefold())
                    for event_name in event_names
                )
            )
        ]
    enriched = [
        SubjectCandidate(
            subject.name,
            subject.subject_type,
            subject.confidence,
            (
                "product reviews"
                if subject.subject_type == SubjectType.PRODUCT
                and subject.context
                and re.fullmatch(r"reviews?", subject.context, re.I)
                else subject.context
            ),
            subject.aspects,
        )
        for subject in enriched
    ]
    enriched.sort(
        key=lambda subject: (
            re.search(re.escape(subject.name), text, re.I).start()
            if re.search(re.escape(subject.name), text, re.I)
            else len(text)
        )
    )
    return enriched, claim_query
