"""Contract-driven Ebook manuscript engine.

Deterministic. No network. Used to build book/chapter contracts, generate
chapters independently (with injected providers), and gate Approve Manuscript
on a hard quality result: PASS, NEEDS_CORRECTION, or FAIL.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from services.ebook_contract import (
    FOREVER_FORBIDDEN_MARKETING,
    GENERIC_FILLER_PHRASES,
    PLACEHOLDER_PHRASES,
    UNSUPPORTED_CLAIM_PHRASES,
)
from services.ebook_outline_fidelity import (
    PROHIBITED_BACK_MATTER_TITLES,
    extract_manuscript_h2_titles,
    normalize_chapter_title,
    validate_manuscript_outline_fidelity,
)

QUALITY_PASS = "PASS"
QUALITY_NEEDS_CORRECTION = "NEEDS_CORRECTION"
QUALITY_FAIL = "FAIL"

_H2_RE = re.compile(r"(?m)^##\s+(.+?)\s*$")
_WORD_RE = re.compile(r"\b\w+\b")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}")
_MONEY_RE = re.compile(r"\$\s*\d")
_HEDGE_RE = re.compile(
    r"\b(may vary|it depends|in some cases|generally speaking|it is important to|"
    r"keep in mind|as a rule of thumb|there is no one.size|"
    r"should be verified|treat them as items to verify)\b",
    re.I,
)
_UNSUPPORTED_NUMERIC_RE = re.compile(
    r"\b(studies show|research proves|guaranteed (?:income|earnings|results)|"
    r"average photographer (?:makes|earns)|you will (?:make|earn) \$)\b",
    re.I,
)

FROZEN_2472_SHA256 = "f0b3c8c4b8e0c24df29fe0c695a0a84d26e2f1bb00182bc1e210968e67611560"
FROZEN_2472_SPENT_USD = 3.178
FROZEN_2472_REMAINING_USD = 0.322


def _sha(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def word_count(text: str) -> int:
    return len(_WORD_RE.findall(text or ""))


@dataclass
class ChapterContract:
    order: int
    title: str
    purpose: str
    reader_questions: list[str] = field(default_factory=list)
    required_facts: list[str] = field(default_factory=list)
    required_citations: list[str] = field(default_factory=list)
    required_examples: list[str] = field(default_factory=list)
    required_table: str = ""
    required_workflow: str = ""
    required_checklist: str = ""
    min_useful_words: int = 600
    #: Substantive-depth target for this chapter, derived from the book's own
    #: word range and chapter count (see chapter_target_words). 0 means "no
    #: target supplied" and the writer sees only the minimum, as before.
    target_words: int = 0
    prohibited_repetition: list[str] = field(default_factory=list)
    prohibited_claims: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    unresolved_findings: list[str] = field(default_factory=list)
    prior_chapter_body: str = ""

    def digest(self) -> str:
        payload = asdict(self)
        payload.pop("unresolved_findings", None)
        payload.pop("prior_chapter_body", None)
        return _sha(payload)


@dataclass
class BookContract:
    title: str
    subtitle: str
    author: str
    audience: str
    primary_outcome: str
    approved_outline: list[dict[str, Any]]
    research_brief: str
    citations: list[str]
    editorial_rules: list[str]
    target_word_min: int = 12000
    target_word_max: int = 16000
    required_tables: list[str] = field(default_factory=list)
    required_comparisons: list[str] = field(default_factory=list)
    required_examples: list[str] = field(default_factory=list)
    required_workflows: list[str] = field(default_factory=list)
    required_checklists: list[str] = field(default_factory=list)
    prohibited_filler: list[str] = field(default_factory=list)
    prohibited_unsupported_claims: list[str] = field(default_factory=list)
    front_matter: list[str] = field(default_factory=list)
    back_matter: list[str] = field(default_factory=list)
    chapters: list[ChapterContract] = field(default_factory=list)
    outline_digest: str = ""
    catalog_id: str = ""

    def digest(self) -> str:
        payload = asdict(self)
        payload["chapters"] = [c.digest() if isinstance(c, ChapterContract) else c for c in self.chapters]
        return _sha(payload)


@dataclass
class ChapterFinding:
    order: int
    title: str
    code: str
    message: str
    severity: str  # FAIL | NEEDS_CORRECTION

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class QualityResult:
    status: str
    findings: list[ChapterFinding] = field(default_factory=list)
    book_findings: list[str] = field(default_factory=list)
    chapter_results: list[dict[str, Any]] = field(default_factory=list)
    word_count: int = 0
    outline_ok: bool = False
    quality_ok: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "findings": [f.as_dict() for f in self.findings],
            "book_findings": list(self.book_findings),
            "chapter_results": list(self.chapter_results),
            "word_count": self.word_count,
            "outline_ok": self.outline_ok,
            "quality_ok": self.quality_ok,
        }

    @property
    def finding_messages(self) -> list[str]:
        msgs = list(self.book_findings)
        for f in self.findings:
            msgs.append(f"Ch{f.order} {f.code}: {f.message}")
        return msgs


@dataclass
class ParsedChapter:
    order: int
    title: str
    body: str
    tables: list[str] = field(default_factory=list)
    checklists: list[str] = field(default_factory=list)
    workflows: list[str] = field(default_factory=list)
    examples: list[str] = field(default_factory=list)
    citations: list[str] = field(default_factory=list)
    accepted: bool = False
    #: Set when bounded local repair was exhausted and the chapter still failed
    #: the quality gate. The Factory does NOT escalate to a paid provider on its
    #: own -- this flags the chapter for the customer to decide about.
    needs_premium_enhancement: bool = False
    editorial_report: dict[str, Any] = field(default_factory=dict)


#: Bounded local repair: initial generation, then at most two repair passes.
#: Local retries are free, but they must still terminate.
MAX_LOCAL_REPAIR_ATTEMPTS = 2

#: Half-width of the target band shown to the writer, in words. The target is
#: guidance, never an exact quota, so chapters may vary by purpose.
CHAPTER_TARGET_BAND = 50

#: How many purpose keywords the validator examines. Shared with the writer so
#: both sides of the contract describe the same requirement.
PURPOSE_KEYWORDS_CHECKED = 12

_PURPOSE_STOPWORDS = frozenset({
    "about", "their", "there", "which", "where", "these", "those", "should", "would",
})


def purpose_keywords(purpose: str) -> list[str]:
    """Significant words of a chapter purpose.

    Single source of truth. The validator requires the chapter body to engage
    these; the writer prompt now lists the same words. Previously the writer was
    shown only the purpose prose and had to guess which vocabulary mattered,
    while the validator silently scored lexical overlap -- writer and validator
    were enforcing the same rule from different information.
    """
    return [
        t for t in re.findall(r"[A-Za-z]{5,}", (purpose or "").lower())
        if t not in _PURPOSE_STOPWORDS
    ]


def purpose_hit_threshold(tokens: list[str]) -> int:
    """How many purpose keywords must appear. Unchanged from the original rule."""
    return max(2, min(4, len(tokens) // 4))


def chapter_target_words(book_word_min: int, book_word_max: int, chapter_count: int) -> int:
    """Per-chapter depth target derived from the book's own contract.

    The writer previously received only ``MINIMUM USEFUL DEPTH``. A model that
    follows instructions well therefore wrote to the floor, landing the finished
    book at the very bottom of its permitted range, while a model that ignored
    the instruction happened to land near the top. Neither was aiming at the
    product the contract describes.

    The midpoint of the allowed range is used rather than the maximum, so the
    target describes a solid book rather than the largest one the contract
    tolerates. Returns 0 when the contract has no usable range.
    """
    if chapter_count <= 0:
        return 0
    lo = max(0, int(book_word_min or 0))
    hi = max(0, int(book_word_max or 0))
    if hi <= 0 and lo <= 0:
        return 0
    if hi < lo:
        lo, hi = hi, lo
    midpoint = (lo + hi) / 2 if hi else lo
    return int(round(midpoint / chapter_count / 10.0) * 10)


# ---------------------------------------------------------------------------
EXAMPLE_BUY_VS_RENT_VS_USED = "BUY_VS_RENT_VS_USED"
EXAMPLE_REQUIREMENT_PROMPTS = {
    EXAMPLE_BUY_VS_RENT_VS_USED: (
        f"MANDATORY DELIVERABLE [{EXAMPLE_BUY_VS_RENT_VS_USED}]: Include a concrete, "
        "clearly labeled 'Buy vs. Rent vs. Used' example or comparison that contains "
        "all three choices. Use realistic hypothetical numbers or clearly labeled "
        "decision criteria. Do not invent current market prices. Label the block as a "
        "hypothetical/planning example."
    ),
}


def canonical_example_id(raw: str) -> str:
    text = str(raw or "").strip()
    if text.upper() == EXAMPLE_BUY_VS_RENT_VS_USED:
        return EXAMPLE_BUY_VS_RENT_VS_USED
    key = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    key = key.replace(" versus ", " vs ")
    aliases = {
        "used vs rent vs buy",
        "buy vs rent vs used",
        "buy vs used vs rent",
        "rent vs buy vs used",
    }
    if key in aliases:
        return EXAMPLE_BUY_VS_RENT_VS_USED
    return text


#: Words that merely announce an example.
_EXAMPLE_CUES = (
    "example", "hypothetical", "for instance", "case study", "scenario",
    "suppose ", "imagine ", "picture this",
)
#: Past-tense narrative, which is how a worked example actually reads.
_NARRATIVE_MARKERS = (
    " she ", " he ", " they ", " her ", " his ", " their ",
    " was ", " were ", " did ", " tried ", " told ", " decided ", " chose ",
    " noticed ", " started ", " stopped ", " found ",
)
_NAME_STOPWORDS = {
    "the", "this", "that", "then", "there", "these", "those", "what", "when",
    "where", "which", "who", "why", "how", "and", "but", "for", "not", "you",
    "your", "it", "its", "if", "so", "do", "does", "did", "a", "an", "in", "on",
    "at", "by", "to", "of", "is", "are", "be", "chapter", "day", "week",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "mindfulness", "nhs", "one", "two", "three", "most", "many", "some", "every",
}


#: Domains that are not authorities for a factual claim. User-generated Q&A,
#: book-listing and social sites carry no editorial review; vendor blogs are
#: marketing for a competing product. A health guide shipped citing Quora and
#: Goodreads alongside two meditation apps it was competing with (v1.4.1).
NON_AUTHORITATIVE_SOURCE_DOMAINS = (
    "quora.com",
    "goodreads.com",
    "reddit.com",
    "answers.yahoo.com",
    "ehow.com",
    "wikihow.com",
    "buzzfeed.com",
    "pinterest.com",
    "facebook.com",
    "x.com",
    "twitter.com",
    "tiktok.com",
    "instagram.com",
    "amazon.com",
    "etsy.com",
)


#: A hostname, bare or inside a URL. Used to compare cited sources against
#: the blocklist on a domain boundary.
_CITED_HOST_RE = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}")


def _cited_hosts(back_matter: str) -> set[str]:
    """Every hostname the back matter cites, with any www. prefix removed."""
    hosts: set[str] = set()
    for raw in _CITED_HOST_RE.findall(str(back_matter or "").lower()):
        host = raw.strip(".")
        if host.startswith("www."):
            host = host[4:]
        if host:
            hosts.add(host)
    return hosts


def _non_authoritative_sources(back_matter: str) -> set[str]:
    """Domains cited in back matter that cannot support a factual claim.

    Matched on a domain boundary — the host itself or a subdomain of it —
    never as a bare substring. Asking whether "x.com" appeared anywhere in
    the text read earthbo(x.com), the planter maker EarthBox, as the social
    site X. "Container Gardening for Beginners" cited it because research
    genuinely found it, so the correction pass rewrote the manuscript and
    wrote the same real citation back every time: the build retried to its
    60-attempt ceiling in about a minute and died FAILED_FINAL on
    "Resolve structural/content findings before approving the manuscript."
    linux.com, netflix.com, dropbox.com and equinox.com were unusable as
    sources for the same reason (v1.7.26).
    """
    cited = _cited_hosts(back_matter)
    return {
        domain
        for domain in NON_AUTHORITATIVE_SOURCE_DOMAINS
        if any(host == domain or host.endswith("." + domain) for host in cited)
    }


def has_worked_example(body: str) -> bool:
    """True when the chapter actually contains a concrete example.

    The original check accepted any chapter containing the word "example" and
    rejected every chapter without it, so a chapter carrying a full worked
    scenario failed while one that merely said "for example, you might..."
    passed. It tested vocabulary, not content.

    A chapter now qualifies either by announcing an example with the usual
    cues, or by demonstrating one: a recurring named person carried through
    past-tense specifics (v1.4.1).
    """
    text = str(body or "")
    low = text.lower()
    if any(cue in low for cue in _EXAMPLE_CUES):
        return True
    # A named person, mentioned more than once, who does things.
    candidates: dict[str, int] = {}
    # Sentence-initial words are included: a worked example usually opens a
    # paragraph with the person's name ("Tom believed..."), and excluding that
    # position missed the very sentence that introduces them. Ordinary
    # sentence-openers are handled by the stopword list instead.
    for match in re.finditer(r"\b([A-Z][a-z]{2,11})\b", text):
        word = match.group(1)
        if word.lower() in _NAME_STOPWORDS:
            continue
        candidates[word] = candidates.get(word, 0) + 1
    if not any(count >= 2 for count in candidates.values()):
        return False
    return sum(1 for marker in _NARRATIVE_MARKERS if marker in low) >= 3


def _has_buy_vs_rent_vs_used_example(body: str) -> bool:
    """Require a labeled three-way comparison, not a passing mention of buying or renting."""
    text = body or ""
    low = (
        text.lower()
        .replace("versus", "vs")
        .replace("vs.", "vs")
        .replace("vs,", "vs")
    )
    labeled = bool(
        re.search(
            r"buy\s+vs\s+rent\s+vs\s+used"
            r"|used\s+vs\s+rent\s+vs\s+buy"
            r"|buy\s+vs\s+used\s+vs\s+rent"
            r"|rent\s+vs\s+buy\s+vs\s+used",
            low,
        )
    )
    if not labeled:
        return False
    has_buy = bool(re.search(r"\bbuy(?:ing)?\b", low))
    has_rent = bool(re.search(r"\brent(?:al|ing)?\b", low))
    has_used = bool(re.search(r"\bused\b", low))
    if not (has_buy and has_rent and has_used):
        return False
    has_numbers = bool(_MONEY_RE.search(text) or re.search(r"\b\d+\b", text))
    has_criteria = bool(
        re.search(
            r"(?i)decision criteria|when to buy|when to rent|when used|"
            r"if you .{8,120}(?:buy|rent|used)|planning (?:lean|choice|rule)",
            text,
        )
    )
    return bool(has_numbers or has_criteria)


# Event-photography acceptance catalog (project #2472 outline)
# ---------------------------------------------------------------------------

def _ch(
    order: int,
    title: str,
    purpose: str,
    *,
    questions: list[str],
    facts: list[str],
    citations: list[str] | None = None,
    examples: list[str] | None = None,
    table: str = "",
    workflow: str = "",
    checklist: str = "",
    min_words: int = 350,
    extra_criteria: list[str] | None = None,
) -> ChapterContract:
    criteria = [
        f"Use the exact approved title: {title}",
        "Answer the chapter's reader questions with practical steps",
        "Do not repeat another chapter's core deliverable as filler",
        "Do not invent Lonnie Brown stories, earnings, or quotations",
    ]
    if table:
        criteria.append(f"Include a markdown table covering: {table}")
    if workflow:
        criteria.append(f"Include a numbered workflow for: {workflow}")
    if checklist:
        criteria.append(f"Include a usable checklist for: {checklist}")
    if extra_criteria:
        criteria.extend(extra_criteria)
    return ChapterContract(
        order=order,
        title=title,
        purpose=purpose,
        reader_questions=questions,
        required_facts=facts,
        required_citations=list(citations or []),
        required_examples=list(examples or []),
        required_table=table,
        required_workflow=workflow,
        required_checklist=checklist,
        min_useful_words=min_words,
        prohibited_repetition=[
            "on-site prints also add operational complexity",
            "the practical business lesson is simple",
        ],
        prohibited_claims=[
            "guaranteed earnings",
            "invented production specifications for keepsakes",
        ],
        acceptance_criteria=criteria,
    )


EVENT_PHOTO_CHAPTER_SPECS: list[ChapterContract] = [
    _ch(
        1,
        "What This Business Actually Looks Like",
        "Event photography niches: weddings, parties, schools, churches, reunions, "
        "community events. How on-site prints change the offer and guest experience. "
        "Outcomes for this guide; what will and will not be claimed.",
        questions=[
            "What event types does this business actually serve?",
            "How do on-site prints change the offer?",
            "What will this guide claim and refuse to claim?",
        ],
        facts=["weddings", "parties", "schools", "churches", "reunions", "community"],
        examples=["event-type comparison"],
        table="event-niche-comparison",
        extra_criteria=["State that earnings and booking volume are not guaranteed"],
    ),
    _ch(
        2,
        "Startup Reality Check: Budget, Legal Basics, and Insurance",
        "Lean vs event-focused startup ranges from research (as planning ranges, not "
        "guarantees). Business registration and insurance as operating requirements. "
        "Portfolio, website, and bookkeeping as launch essentials.",
        questions=[
            "What is a lean vs event-focused startup budget range?",
            "Which insurance and COI items matter for venues?",
            "What legal and bookkeeping basics are required before event one?",
        ],
        facts=["$2,000", "$5,000", "$10,000", "$25,000", "insurance", "registration"],
        citations=["startcosts.com", "photographylaunchpad.com"],
        table="startup-budget-and-insurance",
        checklist="insurance-and-coi",
        extra_criteria=["Label startup ranges as planning ranges, not guarantees"],
    ),
    _ch(
        3,
        "Core Camera Kit, Printing Equipment, and Backup Gear",
        "Bodies, lenses, flash/lighting, computer, editing software. Backup body, "
        "batteries, and memory cards as operational priorities. Used gear and rentals "
        "as cost-control options. Printing equipment as a distinct station, compared "
        "at a kit level and detailed in the dye-sub chapter.",
        questions=[
            "What belongs in a starter vs event camera kit?",
            "What backup gear is non-negotiable?",
            "How should printing equipment be planned without duplicating Chapter 8?",
        ],
        facts=["24-70", "70-200", "backup", "batteries", "memory cards", "printer"],
        examples=[EXAMPLE_BUY_VS_RENT_VS_USED],
        table="starter-vs-event-kit",
        checklist="event-backup-kit",
        extra_criteria=[
            "Include a labeled Buy vs. Rent vs. Used comparison covering all three choices",
            "Use hypothetical planning numbers or clearly labeled decision criteria; do not invent market prices",
        ],
    ),
    _ch(
        4,
        "Finding Clients and Turning Inquiries into Signed Bookings",
        "Where beginners actually find event clients. Lead questions, expectations, "
        "contracts, deposits, and timelines. Turning an inquiry into a signed booking "
        "without inventing case studies.",
        questions=[
            "Where do first event clients come from?",
            "What happens between inquiry and signed contract?",
            "When should a deposit and contract go out?",
        ],
        facts=["inquiry", "contract", "deposit", "follow-up"],
        examples=["inquiry-to-booking scenario"],
        workflow="inquiry-to-signed-booking",
        extra_criteria=["Do not substitute package templates for a client-finding workflow"],
    ),
    _ch(
        5,
        "Packages and Pricing Scenarios That Protect Your Margin",
        "Define hours, deliverables, planning meetings, and turnaround. Event-type "
        "package templates as planning examples. Cover shooting, planning, editing, "
        "travel, taxes, gear recovery, and profit with clearly labeled hypothetical "
        "dollar scenarios. Published averages are signals, not a local price list.",
        questions=[
            "What belongs in a package clients can understand?",
            "How do I build price from a cost stack with dollars?",
            "Why are published averages not my price list?",
        ],
        facts=["$50", "$150", "$500", "$1,500", "$100", "$250", "hypothetical"],
        examples=["hypothetical dollar-margin scenario"],
        table="package-and-margin",
        extra_criteria=["Every pricing table must be labeled hypothetical / planning-scenario"],
    ),
    _ch(
        6,
        "Planning the Event: Contracts, Timelines, Space, Power, and Staffing",
        "Pre-event shot lists and venue constraints. Event planning timeline. Space, "
        "power, cable-safety, and staffing. Setting print expectations before event day.",
        questions=[
            "What timeline should exist before arrival?",
            "How do I plan space, power, and cable safety?",
            "How should staffing roles be assigned?",
        ],
        facts=["timeline", "power", "space", "staffing", "cable"],
        table="event-planning-timeline",
        checklist="space-power-cable-staffing",
        workflow="pre-event-planning",
    ),
    _ch(
        7,
        "Event-Day Operations: From Photograph to Guest Delivery",
        "Before / during / after workflow. Coverage roles: wide, medium, telephoto; "
        "flash discipline; file hygiene. Staffing, timing, guest flow, run-of-show, "
        "and file-backup procedure.",
        questions=[
            "What is the timed run-of-show?",
            "How are files backed up during and after the event?",
            "How do photography and print-station roles stay out of each other's way?",
        ],
        facts=["before", "during", "after", "backup", "wide", "telephoto"],
        workflow="event-day-run-of-show",
        checklist="file-backup-procedure",
    ),
    _ch(
        8,
        "Dye-Sublimation Printing: Setup, Queue, Ordering, Payment, and Pickup",
        "Why dye-sub is used for fast take-home photo prints. Source-supported overview "
        "of DS-RX1HS, DS620A, and QW410 (sizes, speeds, media capacities where documented). "
        "Hot Folder Print, multi-printer distribution, status monitoring. Equipment and "
        "media prices vary; verify with current suppliers. Hypothetical media-planning "
        "and margin scenarios only.",
        questions=[
            "How do DS-RX1HS, DS620A, and QW410 compare on documented specs?",
            "What is the live print workflow from setup through pickup?",
            "How should media and margin be planned without quoting live market prices?",
        ],
        facts=["DS-RX1HS", "DS620A", "QW410", "Hot Folder", "4x6", "4×6"],
        citations=["dnpphoto.com"],
        examples=["hypothetical media-planning scenario"],
        table="dye-sub-printer-comparison",
        workflow="setup-queue-order-pay-pickup",
        extra_criteria=[
            "State source-supported printer specs; do not omit them as unverifiable",
            "State that equipment and media prices vary and must be verified with current suppliers",
        ],
    ),
    _ch(
        9,
        "Keepsakes Beyond Photo Prints: Separate Equipment and Workflow",
        "Photo prints vs mugs, buttons, shirts, plates, and similar items. Separate "
        "equipment, materials, production time, staffing, and safety planning required. "
        "Not verified by the printer-manufacturer sources used for dye-sub photo printers; "
        "no invented production specs.",
        questions=[
            "When should I refuse or delay keepsakes?",
            "What extra staffing and safety planning do keepsakes require?",
            "Why are keepsakes not the same as dye-sub photo prints?",
        ],
        facts=["mugs", "buttons", "shirts", "plates", "separate equipment", "safety"],
        checklist="keepsake-go-no-go-staffing-safety",
        extra_criteria=["Do not invent mug/shirt/plate production specifications"],
    ),
    _ch(
        10,
        "Common Mistakes and Your 30-Day First Paid Event Plan",
        "Underpricing, no backup gear, vague packages, weak print planning. "
        "First-paid-event checklist spanning kit, insurance, packages, booking, and "
        "print readiness. How to refine after event one without inventing case studies.",
        questions=[
            "What mistakes sink event one?",
            "What is a 30-day plan to the first paid event?",
            "How do I refine after event one without fake case studies?",
        ],
        facts=["underpricing", "backup", "30-day", "checklist"],
        checklist="first-paid-event-30-day",
        extra_criteria=["Include a day-banded 30-day plan, not only a recap of earlier chapters"],
    ),
]


def event_photo_catalog_by_title() -> dict[str, ChapterContract]:
    return {normalize_chapter_title(c.title): c for c in EVENT_PHOTO_CHAPTER_SPECS}


def event_photo_book_requirements() -> dict[str, list[str]]:
    return {
        "tables": [
            "event-niche-comparison",
            "startup-budget-and-insurance",
            "starter-vs-event-kit",
            "package-and-margin",
            "event-planning-timeline",
            "dye-sub-printer-comparison",
        ],
        "comparisons": ["starter vs event kit", "DS-RX1HS vs DS620A vs QW410"],
        "workflows": [
            "inquiry-to-signed-booking",
            "setup-queue-order-pay-pickup",
            "event-day-run-of-show",
        ],
        "checklists": [
            "insurance-and-coi",
            "space-power-cable-staffing",
            "file-backup-procedure",
            "keepsake-go-no-go-staffing-safety",
            "first-paid-event-30-day",
        ],
    }


def uses_event_photo_catalog(titles: list[str]) -> bool:
    catalog = event_photo_catalog_by_title()
    hits = sum(1 for t in titles if normalize_chapter_title(t) in catalog)
    return hits >= 8


def remap_outline_purposes(
    new_chapters: list[dict[str, Any]],
    *,
    previous_outline: list[dict[str, Any]] | None = None,
    catalog: dict[str, ChapterContract] | None = None,
) -> list[dict[str, Any]]:
    """Keep purpose only when the title still matches. Never keep a prior slot's purpose."""
    catalog = catalog or event_photo_catalog_by_title()
    prev_by_title: dict[str, str] = {}
    for item in previous_outline or []:
        if not isinstance(item, dict):
            continue
        prev_by_title[normalize_chapter_title(item.get("title"))] = str(item.get("purpose") or "")
    out: list[dict[str, Any]] = []
    for i, raw in enumerate(new_chapters or []):
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or "").strip()
        norm = normalize_chapter_title(title)
        purpose = str(raw.get("purpose") or "").strip()
        if isinstance(raw.get("bullets"), list) and not purpose:
            purpose = "\n".join(str(b) for b in raw["bullets"] if b).strip()
        prev_at_index = None
        if previous_outline and i < len(previous_outline) and isinstance(previous_outline[i], dict):
            prev_at_index = previous_outline[i]
        if prev_at_index and normalize_chapter_title(prev_at_index.get("title")) != norm:
            old_purpose = str(prev_at_index.get("purpose") or "").strip()
            if purpose and purpose == old_purpose:
                purpose = ""
        if not purpose and norm in prev_by_title:
            purpose = prev_by_title[norm]
        spec = catalog.get(norm)
        if spec and (not purpose or purpose.startswith("Cover the approved chapter purpose")):
            purpose = spec.purpose
        elif spec and prev_at_index and normalize_chapter_title(prev_at_index.get("title")) != norm:
            purpose = spec.purpose
        out.append(
            {
                "order": int(raw.get("order") or raw.get("n") or i + 1),
                "title": title,
                "purpose": purpose,
                "approved": bool(raw.get("approved", True)),
            }
        )
    return out


def _research_citations(data: dict) -> list[str]:
    ws = data.get("ebook_workspace") or {}
    payload = ws.get("research_payload") or {}
    urls = [str(u) for u in (payload.get("source_urls") or []) if u]
    printing = payload.get("printing_research") or {}
    for fact in printing.get("manufacturer_facts") or []:
        if isinstance(fact, dict) and fact.get("source_url"):
            urls.append(str(fact["source_url"]))
    # de-dupe preserve order
    seen: set[str] = set()
    out: list[str] = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _research_brief_text(data: dict) -> str:
    ws = data.get("ebook_workspace") or {}
    payload = ws.get("research_payload") or {}
    parts = [str(payload.get("summary") or "").strip()]
    findings = payload.get("key_findings") or []
    if findings:
        parts.append("Key findings: " + "; ".join(str(f) for f in findings[:16]))
    return "\n".join(p for p in parts if p)


def _outline_digest_from_data(data: dict | None) -> str:
    outline = (data or {}).get("outline") or []
    payload = [
        {
            "order": int(o.get("order") or 0),
            "title": str(o.get("title") or "").strip(),
            "purpose": str(o.get("purpose") or "").strip(),
        }
        for o in outline
        if isinstance(o, dict)
    ]
    return _sha(payload)


#: The generic specs. `_has_checklist` / `_has_workflow` carry no extra token
#: requirement for these, so what the writer is told below is exactly what the
#: validator accepts and exactly what the interior planner can draw.
GENERIC_CHECKLIST_SPEC = "chapter-checklist"
GENERIC_WORKFLOW_SPEC = "chapter-workflow"

#: Spelled out, because "include a checklist" is not actionable. The interior
#: only recognises a checklist from real markdown checkboxes
#: (services.ebook_visual_pipeline._parse_checkbox_items wants four), and only
#: recognises a procedure from a numbered list of at least three steps.
def generic_checklist_criterion(items: int) -> str:
    return (
        f"Include a usable checklist of exactly {items} items, written as "
        "markdown checkboxes, one per line, in the form: - [ ] do this thing"
    )


def generic_workflow_criterion(steps: int) -> str:
    return (
        f"Include a numbered workflow of exactly {steps} steps, written as a "
        "numbered list: 1. first step, then 2., then 3., each on its own line"
    )


#: Deliberately different lengths. The interior compares visuals by shape, not
#: by words (services.ebook_visual_editorial._design_signature is
#: "kind|items=N|..."), so three checklists of four items are three copies of
#: one design and are reported as "repeats the design of ... exactly". Asking
#: every chapter for "at least four" would therefore have traded one interior
#: refusal for another. Varying the length is also simply better: three
#: identically sized boxes read as a template to a human too.
_CHECKLIST_LENGTHS = (4, 6, 5, 7, 8)
_WORKFLOW_LENGTHS = (3, 5, 4, 6, 7)


def _generic_structural_duties(orders: list[int]) -> dict[int, tuple[str, int]]:
    """Spread checklists and numbered procedures across a generic book.

    WHY THIS EXISTS
    ---------------
    A book was written, passed every manuscript check with zero findings, and
    then could not be designed: "Only 1 kind(s) of visual across 9: photo. A
    designed interior needs at least 3." The interior editorial floor wants
    three distinct kinds of visual; the generic contract demanded no
    structured material at all, asking for a table only when the outline's
    purpose text happened to contain a word like "table" or "compar".

    So whether a book could be designed depended on whether the model
    volunteered structure nobody had asked for. One book cleared the floor on
    105 unrequested table rows and 30 unrequested numbered steps; another,
    asked for three tables, wrote exactly three tables and nothing else, and
    died at the visuals stage.

    Every third chapter is therefore asked for a checklist and every third for
    a numbered procedure, on different chapters, leaving the remaining third
    free to carry a photograph. That is the exact shape the interior floor
    asks for -- three distinct kinds, three photographs, three visuals that
    carry more than a paragraph -- and it degrades safely: a chapter that
    fails to produce its checklist falls back to a photograph rather than to
    nothing (v1.7.27).

    Note that a markdown table is deliberately NOT counted here. The designed
    interior typesets tables itself, so the planner refuses to redraw one as a
    graphic, and a table therefore yields no interior visual at all.
    """
    duties: dict[int, tuple[str, int]] = {}
    ordered = sorted(orders)
    total = len(ordered)
    if total < 3:
        # Too short to carry a duty in every chapter and still read as a book.
        return duties

    # Leave exactly as many chapters bare as the interior needs photographs;
    # a checklist in every chapter would starve the book of them. This mirrors
    # services.ebook_visual_editorial.media_requirements deliberately: the two
    # numbers must agree, because disagreeing gates are what stranded a book.
    photographs = min(4, max(3, round(total * 0.3)))
    slots = total - photographs
    if slots < 1:
        return duties

    # Chapter one opens with a photograph wherever possible; a book that opens
    # on a box of text lines reads as a worksheet.
    candidates = ordered[1:] or ordered
    if slots >= len(candidates):
        chosen = list(candidates)
    else:
        step = len(candidates) / float(slots)
        chosen = [candidates[int(i * step)] for i in range(slots)]

    checklists = workflows = 0
    for position, order in enumerate(chosen):
        if position % 2 == 0:
            duties[order] = ("checklist", _CHECKLIST_LENGTHS[checklists % len(_CHECKLIST_LENGTHS)])
            checklists += 1
        else:
            duties[order] = ("workflow", _WORKFLOW_LENGTHS[workflows % len(_WORKFLOW_LENGTHS)])
            workflows += 1
    return duties


def build_book_contract(data: dict | None) -> BookContract:
    """Authoritative book + chapter contracts from project data."""
    from services.ebook_outline_fidelity import approved_outline_chapters

    data = data or {}
    ws = data.get("ebook_workspace") or {}
    stored = approved_outline_chapters(data)
    remapped = remap_outline_purposes(stored, previous_outline=None)
    titles = [c["title"] for c in remapped]
    from services.ebook_story_modes import story_profile, story_book_bounds, story_chapter_minimum
    story = story_profile(data)
    if story["mode"] in {"children", "novel"}:
        book_min, book_max = story_book_bounds(data)
        chapter_min = story_chapter_minimum(data)
        target_total = story["word_target"] if story["mode"] == "novel" else book_min
        target = max(chapter_min, round(target_total / max(len(remapped), 1)))
        chapters = [
            ChapterContract(
                order=int(item["order"]),
                title=item["title"],
                purpose=str(item.get("purpose") or "Advance the approved story arc."),
                reader_questions=[],
                required_facts=[],
                required_citations=[],
                required_examples=[],
                required_table="",
                required_workflow="",
                required_checklist="",
                min_useful_words=chapter_min,
                target_words=target,
                prohibited_repetition=[],
                prohibited_claims=[],
                acceptance_criteria=["Honor the approved story beat and continuity."],
            )
            for item in remapped
        ]
        story_contract = BookContract(
            title=str(data.get("title") or ws.get("topic") or ""),
            subtitle=str(data.get("subtitle") or ""),
            author=str(ws.get("author") or data.get("author_brand") or ""),
            audience=str(ws.get("audience") or data.get("audience") or ""),
            primary_outcome=str(ws.get("outcome") or data.get("reader_promise") or ""),
            approved_outline=remapped,
            research_brief=_research_brief_text(data),
            citations=[],
            editorial_rules=list(ws.get("editorial_rules_locked") or []),
            target_word_min=book_min,
            target_word_max=book_max,
            required_tables=[],
            required_comparisons=[],
            required_examples=[],
            required_workflows=[],
            required_checklists=[],
            prohibited_filler=sorted(GENERIC_FILLER_PHRASES),
            prohibited_unsupported_claims=[],
            front_matter=["title", "subtitle", "author"],
            back_matter=[],
            chapters=chapters,
            outline_digest=_outline_digest_from_data(data),
            catalog_id=story["mode"],
        )
        story_contract.story_profile = story
        return story_contract
    catalog = event_photo_catalog_by_title()
    use_catalog = uses_event_photo_catalog(titles)

    # Derive the per-chapter depth target from the same word range this book
    # contract will carry, so writer and validator describe one product.
    _book_min = 12000 if use_catalog else 4000
    _book_max = 16000 if use_catalog else 12000
    _chapter_target = chapter_target_words(_book_min, _book_max, len(remapped))

    duties = {} if use_catalog else _generic_structural_duties(
        [int(item["order"]) for item in remapped]
    )

    chapters: list[ChapterContract] = []
    for item in remapped:
        spec = catalog.get(normalize_chapter_title(item["title"])) if use_catalog else None
        if spec:
            chapters.append(
                ChapterContract(
                    order=int(item["order"]),
                    title=item["title"],
                    purpose=spec.purpose,
                    reader_questions=list(spec.reader_questions),
                    required_facts=list(spec.required_facts),
                    required_citations=list(spec.required_citations),
                    required_examples=list(spec.required_examples),
                    required_table=spec.required_table,
                    required_workflow=spec.required_workflow,
                    required_checklist=spec.required_checklist,
                    min_useful_words=spec.min_useful_words,
                    target_words=_chapter_target,
                    prohibited_repetition=list(spec.prohibited_repetition),
                    prohibited_claims=list(spec.prohibited_claims),
                    acceptance_criteria=list(spec.acceptance_criteria),
                )
            )
        else:
            purpose = str(item.get("purpose") or "")
            order = int(item["order"])
            need_table = any(k in purpose.lower() for k in ("table", "compar", "pric", "budget"))
            need_check = any(k in purpose.lower() for k in ("checklist", "check list"))
            need_flow = any(k in purpose.lower() for k in ("workflow", "booking", "procedure"))
            # The interior cannot be designed from prose. See
            # _generic_structural_duties: the keyword triggers above fire only
            # when the outline happens to use the word, which is why a book
            # could pass every manuscript check and then be undesignable.
            duty, count = duties.get(order, ("", 0))
            need_check = need_check or duty == "checklist"
            need_flow = need_flow or duty == "workflow"
            criteria = ["Cover the approved purpose with usable steps"]
            if need_check:
                criteria.append(generic_checklist_criterion(
                    count if duty == "checklist" else _CHECKLIST_LENGTHS[0]))
            if need_flow:
                criteria.append(generic_workflow_criterion(
                    count if duty == "workflow" else _WORKFLOW_LENGTHS[0]))
            chapters.append(
                ChapterContract(
                    order=order,
                    title=item["title"],
                    purpose=purpose,
                    reader_questions=[f"What practical steps belong in {item['title']}?"],
                    required_facts=[],
                    required_examples=["concrete example or scenario"],
                    required_table="chapter-comparison" if need_table else "",
                    required_workflow=GENERIC_WORKFLOW_SPEC if need_flow else "",
                    required_checklist=GENERIC_CHECKLIST_SPEC if need_check else "",
                    min_useful_words=500,
                    target_words=_chapter_target,
                    acceptance_criteria=criteria,
                )
            )
    req = event_photo_book_requirements() if use_catalog else {
        "tables": [], "comparisons": [], "workflows": [], "checklists": [],
    }
    citations = _research_citations(data)
    return BookContract(
        title=str(data.get("title") or ws.get("topic") or ""),
        subtitle=str(data.get("subtitle") or ""),
        author=str(ws.get("author") or data.get("author_brand") or ""),
        audience=str(ws.get("audience") or data.get("audience") or ""),
        primary_outcome=str(ws.get("outcome") or data.get("reader_promise") or ""),
        approved_outline=remapped,
        research_brief=_research_brief_text(data),
        citations=citations,
        editorial_rules=list(ws.get("editorial_rules_locked") or []),
        target_word_min=12000 if use_catalog else 4000,
        target_word_max=16000 if use_catalog else 12000,
        required_tables=list(req["tables"]),
        required_comparisons=list(req["comparisons"]),
        required_examples=["hypothetical dollar-margin scenario"] if use_catalog else [],
        required_workflows=list(req["workflows"]),
        required_checklists=list(req["checklists"]),
        prohibited_filler=sorted(GENERIC_FILLER_PHRASES),
        prohibited_unsupported_claims=sorted(UNSUPPORTED_CLAIM_PHRASES),
        front_matter=["title", "subtitle", "author"],
        back_matter=["disclaimer", "sources"],
        chapters=chapters,
        outline_digest=_outline_digest_from_data(data),
        catalog_id="event_photo_v1" if use_catalog else "generic",
    )


def book_contract_digest(contract: BookContract) -> str:
    return contract.digest()


def format_unresolved_findings_for_prompt(findings: list[str]) -> list[str]:
    """Turn findings into repair instructions that must not be copied as content."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in findings or []:
        text = str(raw or "").strip()
        if not text:
            continue
        code = text.split(":", 1)[0].strip().upper()
        if code == "PLACEHOLDER" or text.upper().startswith("PLACEHOLDER"):
            instruction = (
                "DELETE leaked production labels and instruction headings "
                "(standalone Key Takeaway, Placeholder, or Insert image/table/chart here, "
                "and any line that repeats a defect code or defect message). "
                "Do not copy the defect code or defect message into the chapter. "
                "Keep the surrounding operational prose."
            )
        elif code == "MISSING_REQUIRED_TABLE":
            # Name the defect AND the exact accepted format. "Fix the chapter"
            # is not actionable when the failure is a format the model may
            # believe it already satisfied in prose.
            # The illustration used to spell out "| Column A | Column B |".
            # Telling a model "do not copy the illustration" does not stop it
            # copying the illustration: six of eight chapters in a real
            # customer's cookbook shipped with Column A / Column B as their
            # table headers. The only literal shown now is the separator row,
            # which carries no header names to copy and which models get wrong
            # when it is described in prose. Header naming stays in words.
            instruction = (
                "ADD the required Markdown table. The chapter currently has no "
                "real Markdown table, and prose describing a comparison does not "
                "satisfy the requirement. Write a pipe table: a header row naming "
                "each column, then a separator row written exactly as "
                "| --- | --- | with one --- per column, then one row per "
                "item. Every header must name what that column actually holds in "
                "THIS chapter -- for a meal table that might be Meal, Calories, "
                "Protein; for a cost table it might be Option, Up-front cost, "
                "Monthly cost. Never label a column 'Column A', 'Column B', "
                "'Row 1' or anything else generic: a table with placeholder "
                "headers is treated as an unfinished chapter and rejected. "
                "Do not quote this finding as a heading or bold label."
            )
        elif code == "MISSING_REQUIRED_WORKFLOW":
            # Same reasoning as MISSING_REQUIRED_TABLE above, and found the same
            # way: a chapter was repaired six times and every repair wrote more
            # prose, because the finding it was handed said only "Missing
            # required workflow: chapter-workflow" -- an internal spec name, not
            # an instruction. A model that has just written an ordered
            # description in sentences believes it has already complied
            # (v1.7.27).
            instruction = (
                "ADD the required numbered workflow. The chapter currently has "
                "no numbered list, and prose describing a sequence does not "
                "satisfy the requirement, however clearly it is ordered. Write "
                "the steps as a Markdown numbered list: a line beginning 1. "
                "then a line beginning 2. then 3., each step on its own line, "
                "each naming one action the reader performs. Keep the "
                "surrounding prose. Do not quote this finding as a heading or "
                "bold label."
            )
        elif code == "MISSING_REQUIRED_CHECKLIST":
            instruction = (
                "ADD the required checklist. The chapter currently has no "
                "checklist the reader can tick, and a paragraph listing things "
                "to remember does not satisfy the requirement. Write it as "
                "Markdown checkboxes: each line beginning with a dash, then a "
                "space, then empty square brackets, then the item -- so the "
                "line reads - [ ] followed by the thing to do. Give at least "
                "four items, each one a single action written for this "
                "chapter. Keep the surrounding prose. Do not quote this "
                "finding as a heading or bold label."
            )
        elif code == "TEMPLATE_RESIDUE":
            instruction = (
                "REPLACE the unfinished template text named in the finding with "
                "real content written for this chapter. Table headers must name "
                "what the column holds. Headings copied from the writing "
                "instructions must be deleted or replaced with a heading that "
                "belongs in the book. Leave no placeholder, TODO, bracketed "
                "slot or generic label anywhere in the chapter. Keep all the "
                "surrounding prose that is already good."
            )
        elif code == "GENERIC_FILLER":
            marker = "generic filler phrase:"
            phrase = text.lower().partition(marker)[2].strip()
            # Only validator-owned phrases become literal repair targets.
            # The error code alone does not tell an author what to change.
            targets = [phrase] if phrase in GENERIC_FILLER_PHRASES else sorted(GENERIC_FILLER_PHRASES)
            instruction = (
                "REPLACE every occurrence of these forbidden phrases: "
                + ", ".join(json.dumps(target) for target in targets)
                + ". Write the specific action or explanation each sentence needs, "
                "or delete an empty encouragement. Preserve useful surrounding material. "
                "Do not quote the forbidden phrases or repair instructions in the chapter."
            )
        elif code == "THIN_CHAPTER":
            instruction = (
                "EXPAND this chapter with additional useful material until it is "
                "comfortably above the stated minimum and near the target depth. "
                "Add concrete examples, specific explanations, actionable steps or "
                "supporting evidence. Do NOT pad with restatement, filler "
                "sentences, or a summary of what was already said."
            )
        elif code == "PURPOSE_MISALIGN":
            # Pass the specific unaddressed keywords straight through, so the
            # repair pass knows exactly what to write about rather than being
            # told only that something was wrong.
            missing = ""
            marker = "not addressed:"
            if marker in text.lower():
                idx = text.lower().rindex(marker) + len(marker)
                missing = text[idx:].strip().rstrip(".")
            instruction = (
                "REFOCUS the chapter on the approved CHAPTER PURPOSE stated in the "
                "contract above. Keep valid existing material, and add substantive "
                "content that directly engages the purpose."
            )
            if missing:
                instruction += (
                    f" The chapter does not yet address these required purpose "
                    f"concepts: {missing}. Write real content about each of them, "
                    "using those words, rather than paraphrasing around them. Do "
                    "not simply insert the words into existing sentences."
                )
            else:
                instruction += " Use the purpose's own vocabulary."
        elif code.startswith("MISSING_") or text.upper().startswith("MISSING_"):
            instruction = (
                "ADD the missing required deliverable named in the contract above. "
                f"Repair class {code}. Do not quote this finding as a heading or bold label."
            )
        else:
            instruction = (
                f"Repair defect class {code} without copying the finding text into the chapter."
            )
        if instruction in seen:
            continue
        seen.add(instruction)
        out.append(instruction)
    return out


def chapter_contract_prompt(book: BookContract, chapter: ChapterContract) -> str:
    if book.catalog_id in {"children", "novel"}:
        from services.ebook_story_modes import story_prompt
        profile = dict(getattr(book, "story_profile", {}) or {})
        story_data = {
            "fields": {
                "book_mode": book.catalog_id,
                "children_format": profile.get("format", "picture_book"),
                "child_age_band": profile.get("age_band", "3–7"),
                "story_premise": profile.get("premise") or book.primary_outcome,
                "story_characters": profile.get("characters", ""),
                "story_setting": profile.get("setting", ""),
                "story_theme": profile.get("theme", ""),
                "illustration_style": profile.get("illustration_style", ""),
                "personalized_story": "Yes" if profile.get("personalized") else "No",
                "child_protagonist_name": profile.get("child_name", ""),
                "child_pronouns": profile.get("child_pronouns", ""),
                "child_appearance": profile.get("child_appearance", ""),
                "child_interests": profile.get("child_interests", ""),
                "novel_genre": profile.get("genre", "other"),
                "novel_audience": profile.get("novel_audience", book.audience or "adult"),
                "narrative_pov": profile.get("pov", "third person limited"),
                "novel_tense": profile.get("tense", "past"),
            },
            "book_mode": book.catalog_id,
            "topic": book.primary_outcome,
            "title": book.title,
            "author_brand": book.author,
            "audience": book.audience,
        }
        base = story_prompt(story_data, chapter.title)
        return (
            f"BOOK TITLE: {book.title}\nAUTHOR: {book.author}\n"
            f"APPROVED CHAPTER PURPOSE: {chapter.purpose}\n"
            f"TARGET CHAPTER LENGTH: about {chapter.target_words} words; never go below {chapter.min_useful_words}.\n"
            f"{base}\nUse exactly '## {chapter.title}' as the heading. "
            "Write only this chapter, in original prose. Do not add other chapters or back matter."
        )
    lines = [
        f"BOOK TITLE: {book.title}",
        f"SUBTITLE: {book.subtitle}",
        f"AUTHOR (do not invent biography or quotes): {book.author}",
        f"AUDIENCE: {book.audience}",
        f"OUTCOME: {book.primary_outcome}",
        f"WRITE ONLY CHAPTER {chapter.order}: {chapter.title}",
        "Use that exact string as the ## heading. Do not write other chapters.",
        f"PURPOSE:\n{chapter.purpose}",
    ]
    _pk = purpose_keywords(chapter.purpose)
    if _pk:
        _checked = _pk[:PURPOSE_KEYWORDS_CHECKED]
        lines.append(
            "PURPOSE CONCEPTS THIS CHAPTER MUST ENGAGE (mandatory): "
            + ", ".join(_checked)
            + f"\n  At least {purpose_hit_threshold(_pk)} of these must be genuinely "
            "addressed in the chapter body, using this vocabulary rather than "
            "generic paraphrase. Write about THIS chapter's specific subject; do "
            "not open with generic scene-setting about the audience's day."
        )
    lines.append("READER QUESTIONS TO ANSWER:")
    for q in chapter.reader_questions:
        lines.append(f"- {q}")
    if chapter.required_facts:
        lines.append("REQUIRED FACTS TO USE (do not invent extras):")
        for f in chapter.required_facts:
            lines.append(f"- {f}")
    if chapter.required_citations:
        lines.append("ATTRIBUTE THESE SOURCES WHERE USED:")
        for c in chapter.required_citations:
            lines.append(f"- {c}")
    if chapter.required_table:
        lines.append(
            # This prompt used to print a literal "| Column A | Column B |"
            # example and ask the model not to copy it. It copied it anyway,
            # into six of eight chapters of a real customer's cookbook. An
            # example a model must not reproduce does not belong in a prompt.
            # The separator row is the exception: it has no header names to
            # copy, and describing it in prose gets it written wrongly.
            f"REQUIRED MARKDOWN TABLE (mandatory deliverable): {chapter.required_table}\n"
            "  Write a real Markdown pipe table: a header row naming each "
            "column, then a separator row written exactly as | --- | --- | "
            "with one --- per column, then one row per "
            "item. Every header must name what that column actually holds in "
            "this chapter, such as Meal / Calories / Protein, or Option / "
            "Up-front cost / Monthly cost. Never use a generic label like "
            "'Column A', 'Column B' or 'Row 1' -- a table with placeholder "
            "headers is rejected as an unfinished chapter. Prose that merely "
            "describes a comparison does NOT satisfy this requirement: the "
            "table must be present as Markdown."
        )
    if chapter.required_workflow:
        lines.append(f"REQUIRED NUMBERED WORKFLOW: {chapter.required_workflow}")
    if chapter.required_checklist:
        lines.append(f"REQUIRED CHECKLIST: {chapter.required_checklist}")
    if chapter.required_examples:
        lines.append(
            "MANDATORY REQUIRED EXAMPLES (each named ID is a required deliverable; "
            "omitting any fails this chapter locally):"
        )
        for e in chapter.required_examples:
            cid = canonical_example_id(e)
            prompt = EXAMPLE_REQUIREMENT_PROMPTS.get(cid)
            if prompt:
                lines.append(f"- {prompt}")
            else:
                lines.append(
                    f"- MANDATORY DELIVERABLE [{cid}]: {e}. "
                    "Label it as a hypothetical/planning example."
                )
        lines.append(
            "Write professional reader-facing headings. Never copy production labels "
            "into the manuscript, including MANDATORY DELIVERABLE, bracketed example IDs, "
            "ASSIGNED FACTS, ASSIGNED CITATIONS, Factory spend caps, or validator codes."
        )
    if chapter.unresolved_findings:
        lines.append(
            "UNRESOLVED DEFECTS FROM THE PRIOR ATTEMPT "
            "(repair these; never copy defect codes or messages into the chapter):"
        )
        for instruction in format_unresolved_findings_for_prompt(chapter.unresolved_findings):
            lines.append(f"- {instruction}")
        lines.append(
            "Preserve all valid material already present in this chapter. "
            "Repair only the missing or failed requirements. "
            "Do not rewrite passing sections unless needed to insert the missing deliverable. "
            "Do not reprint findings as headings, bold labels, or body text."
        )
    if (chapter.prior_chapter_body or "").strip():
        lines.append(
            "PRIOR CHAPTER DRAFT TO PRESERVE AND REPAIR:\n"
            + chapter.prior_chapter_body.strip()[:12000]
        )
    lines.append(f"MINIMUM USEFUL DEPTH: {chapter.min_useful_words} words of specific, usable content.")
    if chapter.target_words:
        _lo = max(chapter.min_useful_words, chapter.target_words - CHAPTER_TARGET_BAND)
        _hi = chapter.target_words + CHAPTER_TARGET_BAND
        lines.append(
            f"TARGET DEPTH: approximately {_lo}-{_hi} words. This is guidance, not "
            "an exact quota -- a chapter may run shorter or longer where its "
            "purpose genuinely warrants it, but stay above the minimum.\n"
            "  Do NOT add filler, restatement, or padding to reach the target. "
            "Reach it with useful material: concrete examples, specific "
            "explanations, actionable steps, and supporting evidence. A shorter "
            "chapter of substance is better than a longer chapter of padding."
        )
    lines.append("Do not pad with repeated hedges. Do not add Conclusion/Disclaimer/Sources as H2.")
    lines.append(
        "COPY EDIT BEFORE RETURNING: correct spelling, grammar, punctuation, "
        "subject-verb agreement and unclear pronoun references. Use plain "
        "language near grade 8 (grade 6 for nontechnical beginner material). "
        "Remove redundant wording without removing useful examples or required "
        "deliverables. Preserve facts, numbers, units, citations and quoted "
        "source wording; do not invent evidence or strengthen uncertain claims."
    )
    if book.editorial_rules:
        lines.append("LOCKED EDITORIAL RULES:")
        for r in book.editorial_rules:
            lines.append(f"- {r}")
    if book.research_brief:
        lines.append("RESEARCH BRIEF (paraphrase; do not copy):\n" + book.research_brief[:6000])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def extract_markdown_tables(text: str) -> list[str]:
    tables: list[str] = []
    lines = (text or "").splitlines()
    i = 0
    while i < len(lines):
        if "|" in lines[i] and i + 1 < len(lines) and _TABLE_SEP_RE.search(lines[i + 1].replace(" ", "")):
            block = [lines[i], lines[i + 1]]
            i += 2
            while i < len(lines) and "|" in lines[i]:
                block.append(lines[i])
                i += 1
            tables.append("\n".join(block))
            continue
        i += 1
    return tables


def extract_list_blocks(text: str) -> list[str]:
    blocks: list[str] = []
    current: list[str] = []
    for line in (text or "").splitlines():
        if re.match(r"^\s*(?:[-*]|\d+\.)\s+\S", line):
            current.append(line.strip())
        else:
            if len(current) >= 3:
                blocks.append("\n".join(current))
            current = []
    if len(current) >= 3:
        blocks.append("\n".join(current))
    return blocks


def _chapter_features(body: str) -> dict[str, list[str]]:
    """Structured deliverables detected in a chapter body.

    Single source of truth so that a chapter parsed WITH a '## ' heading and the
    same chapter parsed WITHOUT one yield identical structure. Previously the
    no-heading fallback returned a body with no tables at all, which made a
    valid Markdown table invisible to the validator and produced a permanent
    MISSING_REQUIRED_TABLE regardless of content.
    """
    lists = extract_list_blocks(body)
    numbered = [b for b in lists if re.search(r"^\s*\d+\.", b, re.M)]
    bullets = [b for b in lists if not re.search(r"^\s*\d+\.", b, re.M)]
    examples = []
    for label in ("hypothetical", "example scenario", "planning scenario", "sample", "example"):
        if re.search(label, body, re.I):
            examples.append(label)
    citations = re.findall(r"https?://[^\s)]+", body)
    citations += re.findall(r"(?i)(?:source|according to)[:\s]+([A-Za-z0-9 ./-]{3,80})", body)
    return {
        "tables": extract_markdown_tables(body),
        "checklists": bullets,
        "workflows": numbered,
        "examples": examples,
        "citations": citations,
    }


def split_front_chapters_back(md_text: str) -> tuple[str, list[ParsedChapter], str]:
    text = md_text or ""
    matches = list(_H2_RE.finditer(text))
    if not matches:
        return text.strip(), [], ""
    front = text[: matches[0].start()].strip()
    chapters: list[ParsedChapter] = []
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        title = m.group(1).strip()
        feats = _chapter_features(body)
        chapters.append(
            ParsedChapter(
                order=i + 1,
                title=title,
                body=body,
                tables=feats["tables"],
                checklists=feats["checklists"],
                workflows=feats["workflows"],
                examples=feats["examples"],
                citations=feats["citations"],
            )
        )
    back = ""
    if chapters:
        last = chapters[-1]
        parts = re.split(r"\n(?=\*\*(?:Disclaimer|Sources|References)\*\*)", last.body, maxsplit=1)
        if len(parts) == 2:
            last.body = parts[0].strip()
            back = parts[1].strip()
            last.tables = extract_markdown_tables(last.body)
            lists = extract_list_blocks(last.body)
            last.checklists = [b for b in lists if not re.search(r"^\s*\d+\.", b, re.M)]
            last.workflows = [b for b in lists if re.search(r"^\s*\d+\.", b, re.M)]
    return front, chapters, back


def assigned_research_for_chapter(book: BookContract, chapter: ChapterContract) -> str:
    """Deterministic research slice for one chapter. Does not mutate inputs."""
    parts: list[str] = []
    if book.research_brief:
        parts.append("BOOK RESEARCH BRIEF:\n" + str(book.research_brief))
    facts = list(chapter.required_facts or [])
    if facts:
        parts.append("ASSIGNED FACTS:\n" + "\n".join(f"- {f}" for f in facts))
    cites = list(chapter.required_citations or [])
    if not cites and book.citations:
        primary = book.citations[(max(int(chapter.order), 1) - 1) % len(book.citations)]
        cites = [primary]
    if cites:
        parts.append("ASSIGNED CITATIONS:\n" + "\n".join(f"- {c}" for c in cites))
    if chapter.purpose:
        parts.append("CHAPTER PURPOSE:\n" + str(chapter.purpose))
    examples = [canonical_example_id(e) for e in (chapter.required_examples or [])]
    if examples:
        parts.append("ASSIGNED REQUIRED EXAMPLES:\n" + "\n".join(f"- {e}" for e in examples))
    if chapter.unresolved_findings:
        parts.append(
            "UNRESOLVED DEFECTS (repair; never copy into the chapter):\n"
            + "\n".join(f"- {item}" for item in format_unresolved_findings_for_prompt(chapter.unresolved_findings))
        )
    if book.editorial_rules:
        parts.append("EDITORIAL RULES:\n" + "\n".join(f"- {r}" for r in book.editorial_rules[:12]))
    return "\n\n".join(parts)


#: Topic-specific disclaimer clauses. Each is added only when the book's own
#: subject actually raises that risk. Before v1.4.1 the business/printing text
#: below was hardcoded for EVERY book, so a mindfulness guide shipped with a
#: disclaimer about business registration, insurance, margins and printer
#: specifications. A disclaimer that discusses the wrong subject is worse than
#: none: it tells the reader nobody checked the book.
_DISCLAIMER_BASE = (
    "This guide provides general educational information. "
    "It is not professional advice for your individual situation."
)
_DISCLAIMER_TOPICS: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("mindful", "meditat", "anxiet", "depress", "mental health", "wellbeing",
         "well-being", "stress", "therapy", "sleep", "burnout", "self-care"),
        "It is not medical or mental-health advice, diagnosis, or treatment, and it is "
        "not a substitute for care from a qualified professional. If you are being "
        "treated for a physical or mental health condition, speak with your doctor or "
        "therapist before starting a new practice. If a practice brings up distressing "
        "thoughts or feelings, stop and seek support from a health professional. If you "
        "are in crisis or thinking about harming yourself, contact your local emergency "
        "services or a crisis line immediately.",
    ),
    (
        ("diet", "nutrition", "weight", "calorie", "macro", "recipe", "meal plan",
         "fitness", "exercise", "workout"),
        "It is not medical or nutritional advice. Talk to a doctor or registered "
        "dietitian before changing how you eat or exercise, particularly if you are "
        "pregnant, managing a health condition, or taking medication.",
    ),
    (
        ("business", "pricing", "margin", "invoice", "client", "freelance", "startup",
         "revenue", "profit", "tax", "insurance", "contract"),
        "It does not provide legal, tax, insurance, or financial advice. Use qualified "
        "local professionals for business registration, contract review, insurance "
        "selection, and tax decisions. Any pricing, margin, or income examples are "
        "hypothetical planning scenarios, not market-price claims or income promises.",
    ),
    (
        ("print", "printer", "supplier", "manufactur", "material", "shipping"),
        "Printer and supplier specifications must be verified against current "
        "manufacturer documentation before you order.",
    ),
)


def build_topic_disclaimer(*parts: str) -> str:
    """A disclaimer that matches what the book is actually about.

    Every clause is earned by the book's own subject matter. A book that raises
    no specialist risk gets the neutral base sentence and nothing more.
    """
    blob = " ".join(str(p or "") for p in parts).lower()
    clauses = [_DISCLAIMER_BASE]
    for cues, clause in _DISCLAIMER_TOPICS:
        if any(cue in blob for cue in cues):
            clauses.append(clause)
    return " ".join(clauses)


def assemble_back_matter(book: BookContract) -> tuple[str, str]:
    """Unnumbered Disclaimer and Sources. Never numbered chapters."""
    disclaimer = build_topic_disclaimer(
        getattr(book, "title", ""),
        getattr(book, "subtitle", ""),
        getattr(book, "topic", ""),
        getattr(book, "audience", ""),
        " ".join(str(getattr(c, "title", "")) for c in (getattr(book, "chapters", None) or [])),
    )
    # Research discovery may include social/market signals. They remain in
    # the research record, but cannot become factual references that our own
    # unchanged manuscript validator rejects. Correction reassembles this
    # section from the same contract, so filtering here also repairs saved
    # source-only failures without regenerating any accepted chapter.
    reference_urls = [u for u in book.citations if not _non_authoritative_sources(u)]
    if reference_urls:
        sources = "\n".join(f"- {u}" for u in reference_urls)
    else:
        sources = "Research notes used for this manuscript are listed in the project research brief."
    return disclaimer, sources


def chapter_fn_from_full_manuscript(md: str) -> Callable[..., Any]:
    """Test helper: split a full book into one-chapter provider responses."""
    _front, chapters, _back = split_front_chapters_back(md)
    by_title = {normalize_chapter_title(c.title): c for c in chapters}

    def _fn(book: BookContract, chapter: ChapterContract) -> dict[str, Any]:
        research = assigned_research_for_chapter(book, chapter)
        found = by_title.get(normalize_chapter_title(chapter.title))
        body = found.body if found is not None else ""
        text = f"## {chapter.title}\n\n{body}".strip() + "\n"
        return {
            "chapter": text,
            "ebook": text,
            "assigned_research": research,
            "chapter_contract": asdict(chapter),
        }

    return _fn


def assemble_manuscript(
    *,
    title: str,
    subtitle: str,
    author: str,
    chapters: list[ParsedChapter],
    disclaimer: str = "",
    sources: str = "",
) -> str:
    parts = [f"# {title}".strip()]
    if author:
        parts.append(f"*{author}*")
    if subtitle:
        parts.append(f"*{subtitle}*")
    for ch in chapters:
        parts.append(f"## {ch.title}\n\n{ch.body.strip()}")
    if disclaimer:
        label = disclaimer if disclaimer.lstrip().startswith("**") else f"**Disclaimer** {disclaimer}"
        parts.append(label.strip())
    if sources:
        label = sources if sources.lstrip().startswith("**") else f"**Sources** {sources}"
        parts.append(label.strip())
    return "\n\n".join(parts).strip() + "\n"


def parse_chapter_response(raw: Any, expected: ChapterContract) -> ParsedChapter:
    from services.ebook_document import sanitize_leaked_production_labels

    if isinstance(raw, dict):
        text = str(raw.get("ebook") or raw.get("content") or raw.get("chapter") or "")
    else:
        text = str(raw or "")
    _front, chapters, _back = split_front_chapters_back(text)
    if not chapters:
        body = re.sub(r"^#\s+.*\n", "", text).strip()
        body, _removed = sanitize_leaked_production_labels(body)
        # Extract the same structured deliverables the heading path extracts. A
        # valid Markdown table must not vanish just because the model omitted a
        # '## ' heading -- that made MISSING_REQUIRED_TABLE unsatisfiable.
        feats = _chapter_features(body)
        return ParsedChapter(
            order=expected.order,
            title=expected.title,
            body=body,
            tables=feats["tables"],
            checklists=feats["checklists"],
            workflows=feats["workflows"],
            examples=feats["examples"],
            citations=feats["citations"],
        )
    # Prefer the chapter whose title matches; else the first H2 body.
    for ch in chapters:
        if normalize_chapter_title(ch.title) == normalize_chapter_title(expected.title):
            ch.order = expected.order
            ch.title = expected.title
            ch.body, _removed = sanitize_leaked_production_labels(ch.body)
            return ch
    ch = chapters[0]
    ch.order = expected.order
    ch.title = expected.title
    ch.body, _removed = sanitize_leaked_production_labels(ch.body)
    return ch


# ---------------------------------------------------------------------------
# Validator
# ---------------------------------------------------------------------------

def _fact_present(fact: str, body: str) -> bool:
    needle = fact.lower().replace("×", "x")
    hay = body.lower().replace("×", "x")
    if needle in hay or needle.replace(" ", "") in hay.replace(" ", ""):
        return True
    if needle.endswith("es") and needle[:-2] in hay:
        return True
    if needle.endswith("s") and needle[:-1] in hay:
        return True
    if not needle.endswith("s") and (needle + "s") in hay:
        return True
    return False


def _negated_claim(body: str, phrase: str) -> bool:
    low = (body or "").lower()
    idx = 0
    saw = False
    while True:
        idx = low.find(phrase, idx)
        if idx < 0:
            return saw
        start = max(low.rfind(".", 0, idx), low.rfind("\n", 0, idx), 0)
        end = low.find(".", idx)
        if end < 0:
            end = len(low)
        sentence = low[start:end]
        if any(
            n in sentence
            for n in ("not ", "never ", "do not", "don't", "will not", "cannot", "no ", "without ")
        ):
            saw = True
            idx += len(phrase)
            continue
        return False


def _has_table_for(spec: str, tables: list[str], body: str) -> bool:
    blob = "\n".join(tables).lower() + "\n" + (body or "").lower()
    if not tables:
        return False
    tokens = {
        "event-niche-comparison": ["wedding", "school", "reunion"],
        "startup-budget-and-insurance": ["insurance", "$"],
        "starter-vs-event-kit": ["starter", "event"],
        "package-and-margin": ["$", "hour"],
        "event-planning-timeline": ["timeline"] ,
        "dye-sub-printer-comparison": ["ds-rx1hs", "ds620a", "qw410"],
        "chapter-comparison": ["|"],
    }.get(spec, [spec.replace("-", " ")[:12]])
    return all(t.lower() in blob for t in tokens)


def _has_workflow(spec: str, workflows: list[str], body: str) -> bool:
    blob = "\n".join(workflows).lower() + "\n" + (body or "").lower()
    if not workflows and not re.search(r"(?m)^\s*1\.\s+\S", body or ""):
        return False
    tokens = {
        "inquiry-to-signed-booking": ["inquiry", "contract"],
        "setup-queue-order-pay-pickup": ["queue", "pickup"],
        "event-day-run-of-show": ["before", "during"],
        "pre-event-planning": ["timeline"],
        "chapter-workflow": [],
    }.get(spec, [])
    return all(t in blob for t in tokens)


def _has_checklist(spec: str, checklists: list[str], body: str) -> bool:
    blob = "\n".join(checklists).lower() + "\n" + (body or "").lower()
    items = len(re.findall(r"(?m)^\s*(?:[-*]|\d+\.)\s+\S", body or ""))
    if items < 4:
        return False
    tokens = {
        "insurance-and-coi": ["insurance"],
        "space-power-cable-staffing": ["power", "cable"],
        "file-backup-procedure": ["backup"],
        "keepsake-go-no-go-staffing-safety": ["safety"],
        "first-paid-event-30-day": ["30"],
        "event-backup-kit": ["batter"],
        "chapter-checklist": [],
    }.get(spec, [])
    return all(t in blob for t in tokens)


def _excessive_hedging(body: str) -> bool:
    words = max(word_count(body), 1)
    hedges = len(_HEDGE_RE.findall(body or ""))
    sentences = max(len(re.findall(r"[.!?]", body or "")), 1)
    if words < 900 and hedges >= 5:
        return True
    return hedges >= 4 and (hedges / sentences) > 0.2


def _padding_without_substance(body: str, contract: ChapterContract, parsed: ParsedChapter) -> bool:
    words = word_count(body)
    if words < 1500:
        return False
    missing = False
    if contract.required_table and not parsed.tables:
        missing = True
    if contract.required_workflow and not parsed.workflows:
        missing = True
    if contract.required_checklist and not parsed.checklists:
        missing = True
    unique_ratio = len(set(_WORD_RE.findall(body.lower()))) / max(words, 1)
    return missing or unique_ratio < 0.18


#: Text a reader would instantly recognise as unfinished. The generator's own
#: prompt template supplies example scaffolding -- "| Column A | Column B |",
#: a "Concrete Example or Scenario" heading -- and a model that runs short of
#: material sometimes copies the scaffold instead of filling it in. Every gate
#: passed such a chapter, because a table with placeholder headers is still a
#: well-formed table and a scaffold heading is still a heading. Six of eight
#: chapters in a real customer's cookbook shipped "Column A | Column B".
#:
#: Each entry is (pattern, what to tell the repair prompt).
_TEMPLATE_RESIDUE = (
    (re.compile(r"\|\s*Column\s+[A-Z]\s*\|", re.I),
     "a table whose headers are still 'Column A' / 'Column B' instead of naming "
     "what the columns actually contain"),
    # "Concrete Example or Scenario" is deliberately NOT listed. It reads like
    # scaffolding, but it is the heading that satisfies the contract's
    # required_examples deliverable -- deleting it turned a cosmetic complaint
    # into a MISSING_REQUIRED_EXAMPLE failure.
    (re.compile(r"^\s*#{2,4}\s*(?:Purpose|Key Concepts|Required Table|"
                r"Chapter Goal|Instructions|Output Format|Word Count)\s*$", re.I | re.M),
     "a heading copied from the writing instructions rather than the book"),
    (re.compile(r"\blorem ipsum\b", re.I), "lorem ipsum filler text"),
    (re.compile(r"\[\s*(?:insert|your|add|todo)[^\]]*\]", re.I),
     "an unfilled [insert ...] placeholder"),
    (re.compile(r"\b(?:TBD|TBA|TODO|FIXME)\b"), "a TBD/TODO marker"),
    (re.compile(r"\bRow\s+\d+\b\s*\|"), "generic 'Row 1' table labels"),
    (re.compile(r"\b(?:Text|Description)\s+here\b", re.I), "a 'text here' stub"),
    # The contract names its deliverables internally ("chapter-comparison
    # table", "required table"). Those names are specification language, not
    # headings a reader should ever see -- and using the same one in two
    # chapters also trips the print preflight's duplicate-heading check.
    (re.compile(r"^\s*#{2,4}\s*(?:Chapter[-\s]?Comparison\s+Table|Required\s+\w+|"
                r"Deliverable|Mandatory\s+\w+)\s*$", re.I | re.M),
     "a heading that is the contract's internal name for a deliverable rather "
     "than a heading written for the reader"),
    (re.compile(r"\{\{.+?\}\}"), "an unrendered {{template}} token"),
    (re.compile(r"\bChapter\s+[XN]\b"), "an unfilled chapter number"),
)


def template_residue(body: str) -> list[str]:
    """Descriptions of any unfinished template scaffolding left in a chapter."""
    found: list[str] = []
    for pattern, description in _TEMPLATE_RESIDUE:
        if pattern.search(str(body or "")) and description not in found:
            found.append(description)
    return found


def validate_chapter(
    parsed: ParsedChapter,
    contract: ChapterContract,
    *,
    book: BookContract | None = None,
) -> list[ChapterFinding]:
    findings: list[ChapterFinding] = []
    body = parsed.body or ""
    title = contract.title

    def add(code: str, message: str, severity: str = QUALITY_NEEDS_CORRECTION) -> None:
        findings.append(ChapterFinding(contract.order, title, code, message, severity))

    if normalize_chapter_title(parsed.title) != normalize_chapter_title(contract.title):
        add("CHAPTER_TITLE_MISMATCH", f"expected {contract.title!r} got {parsed.title!r}", QUALITY_FAIL)
    if book and book.catalog_id in {"children", "novel"}:
        from services.ebook_story_modes import validate_story_chapter
        for code, message, severity in validate_story_chapter(
            body,
            minimum_words=contract.min_useful_words,
            children_content=book.catalog_id == "children",
        ):
            add(code, message, QUALITY_FAIL if severity == "fail" else QUALITY_NEEDS_CORRECTION)
        for residue in template_residue(body):
            add("TEMPLATE_RESIDUE", f"Unfinished template text left in the chapter: {residue}", QUALITY_NEEDS_CORRECTION)
        return findings
    wc = word_count(body)
    if wc < contract.min_useful_words:
        add(
            "THIN_CHAPTER",
            f"{wc} useful words; minimum {contract.min_useful_words} with required deliverables",
        )
    purpose_tokens = purpose_keywords(contract.purpose)
    checked = purpose_tokens[:PURPOSE_KEYWORDS_CHECKED]
    hits = sum(1 for t in checked if t in body.lower())
    if purpose_tokens and hits < purpose_hit_threshold(purpose_tokens):
        # Name the specific keywords that are absent. The pass/fail rule is
        # unchanged; the message is actionable so automatic repair can fix the
        # chapter without a human reading validator output.
        missing = [t for t in checked if t not in body.lower()]
        add(
            "PURPOSE_MISALIGN",
            "Chapter body does not cover the approved purpose for this title. "
            f"Purpose keywords not addressed: {', '.join(missing)}",
        )
    for fact in contract.required_facts:
        if not _fact_present(fact, body):
            add("MISSING_REQUIRED_FACT", f"Missing required fact or term: {fact}")
    for cite in contract.required_citations:
        blob = body.lower() + " " + " ".join(parsed.citations).lower()
        if cite.lower() not in blob:
            add("MISSING_CITATION", f"Missing required citation/attribution: {cite}")
    # Unfinished scaffolding is not a stylistic nit: it is the one defect a
    # buyer notices on the first page. Report each instance with the wording
    # the repair prompt needs to actually fix it.
    for residue in template_residue(body):
        add(
            "TEMPLATE_RESIDUE",
            f"Unfinished template text left in the chapter: {residue}. Replace it "
            "with real content written for this chapter.",
        )
    if contract.required_table and not _has_table_for(contract.required_table, parsed.tables, body):
        add("MISSING_REQUIRED_TABLE", f"Missing required table: {contract.required_table}")
    if contract.required_workflow and not _has_workflow(contract.required_workflow, parsed.workflows, body):
        add("MISSING_REQUIRED_WORKFLOW", f"Missing required workflow: {contract.required_workflow}")
    if contract.required_checklist and not _has_checklist(contract.required_checklist, parsed.checklists, body):
        add("MISSING_REQUIRED_CHECKLIST", f"Missing required checklist: {contract.required_checklist}")
    if contract.required_examples:
        blob = body.lower()
        for raw in contract.required_examples:
            cid = canonical_example_id(raw)
            if cid == EXAMPLE_BUY_VS_RENT_VS_USED:
                if not _has_buy_vs_rent_vs_used_example(body):
                    add(
                        "MISSING_REQUIRED_EXAMPLE",
                        f"Missing required example: {EXAMPLE_BUY_VS_RENT_VS_USED}",
                    )
                continue
            if not parsed.examples and not has_worked_example(body):
                add("MISSING_REQUIRED_EXAMPLE", f"Missing required example: {raw}")
                break
    if contract.required_table == "package-and-margin" and not _MONEY_RE.search(body):
        add("MISSING_DOLLAR_SCENARIO", "Pricing chapter has no labeled dollar amounts")
    low = body.lower()
    for phrase in GENERIC_FILLER_PHRASES:
        if phrase in low:
            add("GENERIC_FILLER", f"Generic filler phrase: {phrase}")
    for phrase in PLACEHOLDER_PHRASES:
        if phrase in low:
            add("PLACEHOLDER", f"Placeholder/production instruction: {phrase}", QUALITY_FAIL)
    for phrase in FOREVER_FORBIDDEN_MARKETING:
        if phrase in low and not _negated_claim(body, phrase):
            if phrase in {"secret"}:
                continue
            add("UNSUPPORTED_CLAIM", f"Forbidden marketing/unsupported claim: {phrase}")
    for match in _UNSUPPORTED_NUMERIC_RE.finditer(body):
        if not _negated_claim(body, match.group(0).lower()):
            add("UNSUPPORTED_CLAIM", "Unsupported numerical or outcome claim")
            break
    if _excessive_hedging(body):
        add("EXCESSIVE_HEDGING", "Chapter hedges instead of delivering the required specifics")
    if _padding_without_substance(body, contract, parsed):
        add("PADDING_WITHOUT_SUBSTANCE", "Word count without required tables/workflows/checklists")
    if book and book.author:
        # Invented first-person memoir using the listed author.
        if re.search(rf"\bI\b.{{0,40}}\b{re.escape(book.author.split()[0])}\b", body):
            add("UNSUPPORTED_CLAIM", "Possible invented personal story attributed to the listed author")
    return findings


def _repeated_material(chapters: list[ParsedChapter]) -> list[ChapterFinding]:
    findings: list[ChapterFinding] = []
    paras: dict[str, list[int]] = {}
    for ch in chapters:
        for para in re.split(r"\n\s*\n", ch.body or ""):
            key = re.sub(r"\s+", " ", para.strip().lower())
            if len(key) < 80:
                continue
            paras.setdefault(key, []).append(ch.order)
    for key, orders in paras.items():
        uniq = sorted(set(orders))
        if len(orders) >= 2 and len(uniq) >= 2:
            findings.append(
                ChapterFinding(
                    uniq[-1],
                    "",
                    "REPEATED_MATERIAL",
                    f"Substantially repeated paragraph across chapters {uniq}: {key[:80]}",
                    QUALITY_NEEDS_CORRECTION,
                )
            )
    return findings


def validate_manuscript_quality(
    data: dict | None = None,
    *,
    manuscript_md: str | None = None,
    book_contract: BookContract | None = None,
) -> QualityResult:
    """Server-authoritative quality gate. Word count alone can never PASS."""
    data = data or {}
    md = manuscript_md if manuscript_md is not None else str(data.get("content") or data.get("ebook") or "")
    book = book_contract or build_book_contract(data)
    fidelity = validate_manuscript_outline_fidelity(
        approved_outline=[{"order": c.order, "title": c.title, "purpose": c.purpose} for c in book.chapters],
        manuscript_md=md,
        current_outline_digest=book.outline_digest,
        token_outline_digest=book.outline_digest,
    )
    front, chapters, back = split_front_chapters_back(md)
    story_mode = book.catalog_id in {"children", "novel"}
    result = QualityResult(
        status=QUALITY_PASS,
        word_count=word_count(md),
        outline_ok=bool(fidelity.get("ok")),
    )
    structural_fail = False
    if not fidelity.get("ok"):
        structural_fail = True
        for msg in fidelity.get("findings") or []:
            code = "STRUCTURAL"
            sev = QUALITY_FAIL
            if "PROHIBITED_NUMBERED_BACK_MATTER" in str(msg) or "CHAPTER_COUNT" in str(msg) or "CHAPTER_TITLE" in str(msg) or "EXTRA_CHAPTER" in str(msg):
                sev = QUALITY_FAIL
            result.book_findings.append(str(msg))
            result.findings.append(ChapterFinding(0, "", code, str(msg), sev))

    generated = extract_manuscript_h2_titles(md)
    for title in generated:
        if normalize_chapter_title(title) in PROHIBITED_BACK_MATTER_TITLES:
            structural_fail = True
            result.findings.append(
                ChapterFinding(
                    0,
                    title,
                    "PROHIBITED_NUMBERED_BACK_MATTER",
                    f"{title} appeared as a numbered H2 chapter",
                    QUALITY_FAIL,
                )
            )

    # Align parsed chapters to contracts by order when titles match.
    by_title = {normalize_chapter_title(c.title): c for c in chapters}
    chapter_findings: list[ChapterFinding] = []
    for contract in book.chapters:
        parsed = by_title.get(normalize_chapter_title(contract.title))
        if parsed is None:
            chapter_findings.append(
                ChapterFinding(
                    contract.order,
                    contract.title,
                    "MISSING_CORE_CHAPTER",
                    "Approved chapter is missing from the manuscript",
                    QUALITY_FAIL,
                )
            )
            structural_fail = True
            result.chapter_results.append(
                {"order": contract.order, "title": contract.title, "status": QUALITY_FAIL, "words": 0}
            )
            continue
        parsed.order = contract.order
        cf = validate_chapter(parsed, contract, book=book)
        chapter_findings.extend(cf)
        ch_status = QUALITY_PASS
        if any(f.severity == QUALITY_FAIL for f in cf):
            ch_status = QUALITY_FAIL
        elif cf:
            ch_status = QUALITY_NEEDS_CORRECTION
        result.chapter_results.append(
            {
                "order": contract.order,
                "title": contract.title,
                "status": ch_status,
                "words": word_count(parsed.body),
                "findings": [f.as_dict() for f in cf],
                "tables": len(parsed.tables),
                "checklists": len(parsed.checklists),
                "workflows": len(parsed.workflows),
            }
        )

    chapter_findings.extend(_repeated_material(chapters))
    result.findings.extend(chapter_findings)

    back_l = (back or "").lower()
    if not story_mode and "disclaimer" not in back_l and "**disclaimer**" not in (md or "").lower():
        result.findings.append(
            ChapterFinding(0, "", "MISSING_DISCLAIMER", "Disclaimer must appear as unnumbered back matter", QUALITY_NEEDS_CORRECTION)
        )
    # "References" and "Bibliography" are the headings a finished book uses.
    # Only accepting "Sources" flagged a correctly-formed reference list as
    # missing (v1.4.1).
    _ref_words = ("source", "reference", "bibliography", "further reading")
    _md_l = (md or "").lower()
    if not story_mode and not any(w in back_l for w in _ref_words) and not any(
        f"**{w}s**" in _md_l or f"## {w}s" in _md_l for w in ("source", "reference")
    ):
        result.findings.append(
            ChapterFinding(0, "", "MISSING_SOURCES", "Sources must appear as unnumbered back matter", QUALITY_NEEDS_CORRECTION)
        )
    else:
        cited = _non_authoritative_sources(back)
        if cited:
            result.findings.append(
                ChapterFinding(
                    0,
                    "",
                    "WEAK_SOURCES",
                    "Back matter cites sources that are not authorities: "
                    + ", ".join(sorted(cited)),
                    QUALITY_NEEDS_CORRECTION,
                )
            )
    if book.citations and back:
        missing_src = [c for c in book.citations[:6] if c.lower() not in (back + md).lower()]
        # Require at least one research URL in sources for catalog books.
        if book.catalog_id == "event_photo_v1" and missing_src and not re.search(r"https?://", back):
            result.findings.append(
                ChapterFinding(
                    0,
                    "",
                    "WEAK_SOURCES",
                    "Sources back matter does not list attributed research URLs",
                    QUALITY_NEEDS_CORRECTION,
                )
            )

    # Topic drift: body mentions none of the title tokens across most chapters.
    if book.catalog_id == "event_photo_v1":
        joined = (md or "").lower()
        if "dye" not in joined and "event photograph" not in joined:
            result.book_findings.append("TOPIC_DRIFT: manuscript does not stay on event photography / on-site printing")
            result.findings.append(
                ChapterFinding(0, "", "TOPIC_DRIFT", "Manuscript drifts off the approved topic", QUALITY_FAIL)
            )
            structural_fail = True

    # Word count is never sufficient for PASS.
    if result.word_count >= book.target_word_min and not any(
        f.code in {"MISSING_REQUIRED_TABLE", "MISSING_REQUIRED_WORKFLOW",
                   "MISSING_REQUIRED_CHECKLIST", "THIN_CHAPTER", "TEMPLATE_RESIDUE"}
        for f in result.findings
    ):
        pass  # depth already enforced per chapter

    fail = structural_fail or any(f.severity == QUALITY_FAIL for f in result.findings)
    repair = any(f.severity == QUALITY_NEEDS_CORRECTION for f in result.findings)
    if fail:
        result.status = QUALITY_FAIL
    elif repair:
        result.status = QUALITY_NEEDS_CORRECTION
    else:
        # Guard: empty or tiny books cannot pass even if somehow finding-free.
        if result.word_count < (book.target_word_min if story_mode else 2500) or not book.chapters:
            result.status = QUALITY_NEEDS_CORRECTION
            result.findings.append(
                ChapterFinding(0, "", "THIN_MANUSCRIPT", "Manuscript is too thin to be professionally useful", QUALITY_NEEDS_CORRECTION)
            )
        else:
            result.status = QUALITY_PASS
    result.quality_ok = result.status == QUALITY_PASS
    return result


# ---------------------------------------------------------------------------
# Chapter pipeline (providers injected; default path makes no network calls)
# ---------------------------------------------------------------------------

def findings_by_order_from_quality(quality: QualityResult | None) -> dict[int, list[str]]:
    """Map chapter order -> unresolved finding lines for correction prompts."""
    out: dict[int, list[str]] = {}
    if quality is None:
        return out
    for row in quality.chapter_results or []:
        msgs: list[str] = []
        for finding in row.get("findings") or []:
            if isinstance(finding, dict):
                code = str(finding.get("code") or "")
                message = str(finding.get("message") or "")
            else:
                code = str(getattr(finding, "code", "") or "")
                message = str(getattr(finding, "message", "") or "")
            line = f"{code}: {message}".strip(": ").strip()
            if line:
                msgs.append(line)
        order = int(row.get("order") or 0)
        if order and msgs:
            out[order] = msgs
    return out


def run_chapter_pipeline(
    book: BookContract,
    *,
    generate_chapter_fn: Callable[..., Any] | None = None,
    generate_fn: Callable[..., Any] | None = None,
    accepted_chapters: list[ParsedChapter] | None = None,
    repair_orders: list[int] | None = None,
    generate_fn_kwargs: dict[str, Any] | None = None,
    back_matter: str = "",
    stop_on_failure: bool = True,
    max_chapter_calls: int | None = None,
    max_new_chapters: int | None = None,
    prior_manuscript_md: str = "",
    findings_by_order: dict[int, list[str]] | None = None,
    on_chapter_accepted: Callable[[list[ParsedChapter]], None] | None = None,
) -> dict[str, Any]:
    """Generate or repair chapters independently. Never silently rewrite accepted chapters.

    Production validates each chapter before accepting it, stops immediately on
    the first non-PASS chapter, and assembles Disclaimer/Sources only after
    every numbered chapter PASSes.

    ``on_chapter_accepted`` is called with the accepted-chapter list immediately
    after each chapter PASSes validation, so the caller can persist progress
    before the next generation starts. Without it, a crash or interruption part
    way through loses every chapter produced in this call. The callback is
    deliberately best-effort: a persistence failure must not destroy a chapter
    that was just successfully written.

    ``max_chapter_calls`` limits billable provider calls; free local calls do
    not consume it. ``max_new_chapters`` independently limits distinct new
    chapters attempted in this invocation, including free local generation,
    so a web request cannot accidentally write the entire book at once.
    """
    if generate_chapter_fn is None:
        raise ValueError(
            "Chapter pipeline requires generate_chapter_fn "
            "(one approved chapter per provider request). One-shot generate_fn is blocked."
        )
    if generate_fn is not None:
        raise ValueError(
            "One-shot generate_fn cannot bypass the chapter engine. "
            "Pass generate_chapter_fn only."
        )

    accepted = {c.order: c for c in (accepted_chapters or [])}
    repair = set(repair_orders or [])
    produced: list[ParsedChapter] = []
    chapter_calls = 0
    new_chapters_started = 0
    # Provider calls the Factory meter should charge for. A locally generated
    # chapter reports 0; an OpenAI chapter reports 1. Counted separately from
    # chapter_calls, which stays a count of generation attempts.
    billable_chapter_calls = 0
    providers_used: set[str] = set()
    failed_orders: list[int] = []
    skipped_ungenerated: list[int] = []
    provider_payloads: list[dict[str, Any]] = []
    findings_map = dict(findings_by_order or {})
    prior_bodies: dict[int, str] = {}
    if prior_manuscript_md:
        _prior_front, prior_chapters, _prior_back = split_front_chapters_back(prior_manuscript_md)
        prior_bodies = {c.order: c.body for c in prior_chapters}

    for contract in book.chapters:
        if contract.order in accepted and (not repair or contract.order not in repair):
            kept = accepted[contract.order]
            kept.accepted = True
            produced.append(kept)
            continue
        # A request-duration bound counts chapter attempts even when local
        # generation costs $0. Keep it independent from the paid-call cap
        # below, which intentionally ignores free local calls.
        if max_new_chapters is not None and new_chapters_started >= max(0, int(max_new_chapters)):
            skipped_ungenerated.append(contract.order)
            continue
        # The cap is a spending bound, so it counts BILLABLE calls. Local
        # generation is free and therefore not limited by a dollar budget it
        # never consumes. For a paid provider the two counters are identical,
        # so this is unchanged behaviour there.
        if max_chapter_calls is not None and billable_chapter_calls >= max_chapter_calls:
            skipped_ungenerated.append(contract.order)
            continue
        new_chapters_started += 1
        work = copy.copy(contract)
        work.unresolved_findings = list(findings_map.get(contract.order) or [])
        work.prior_chapter_body = str(prior_bodies.get(contract.order) or "")

        # Initial generation, then bounded local repair. The repair loop only
        # runs for locally generated chapters: it is free, so retrying costs the
        # customer nothing. A paid provider keeps its existing single-attempt
        # behaviour, and a failed local chapter is NEVER escalated to a paid
        # provider automatically -- it is marked for premium enhancement and the
        # decision is left to the customer.
        repair_attempts = 0
        while True:
            raw = generate_chapter_fn(book, work)
            chapter_calls += 1
            if isinstance(raw, dict):
                billable_chapter_calls += int(raw.get("billable_calls", 1) or 0)
                provider_name = str(raw.get("provider") or "openai")
            else:
                billable_chapter_calls += 1
                provider_name = "openai"
            providers_used.add(provider_name)

            parsed = parse_chapter_response(raw, contract)
            parsed.order = contract.order
            parsed.title = contract.title
            # A distinct offline copy editor runs before structural acceptance.
            # Revalidate the edited chapter; roll back if an edit introduces a
            # new contract finding. No additional provider call is made.
            from services.ebook_copy_editor import edit_text
            before_findings = validate_chapter(parsed, contract, book=book)
            report = edit_text(parsed.body)
            if report["changes"]:
                original_parsed = copy.deepcopy(parsed)
                parsed.body = report["edited"]
                feats = _chapter_features(parsed.body)
                for name in ("tables", "checklists", "workflows", "examples", "citations"):
                    setattr(parsed, name, feats[name])
                before_codes = {(f.code, f.message) for f in before_findings}
                after_codes = {(f.code, f.message) for f in validate_chapter(parsed, contract, book=book)}
                if after_codes - before_codes:
                    parsed = original_parsed
                    report["applied"] = False
                    report["rollback_reason"] = "Edit introduced a chapter contract finding."
                else:
                    report["applied"] = True
            else:
                report["applied"] = False
            parsed.editorial_report = report
            findings = validate_chapter(parsed, contract, book=book)
            chapter_pass = not findings

            if chapter_pass or provider_name != "local":
                break
            if repair_attempts >= MAX_LOCAL_REPAIR_ATTEMPTS:
                # Stop. No infinite loop, and no silent paid fallback.
                parsed.needs_premium_enhancement = True
                break
            repair_attempts += 1
            # Feed the specific validator findings back in so the next attempt
            # repairs rather than rewrites from scratch.
            #
            # These MUST be plain strings. ChapterFinding objects are not JSON
            # serialisable, and this list is carried into provider_payloads and
            # saved with the project -- passing objects here made the whole
            # save fail after any local repair, which stranded a part-written
            # manuscript as permanently "in progress".
            work = copy.copy(contract)
            work.unresolved_findings = [
                f"{getattr(f, 'code', '')}: {getattr(f, 'message', str(f))}" for f in findings
            ]
            work.prior_chapter_body = parsed.body or ""

        parsed.accepted = chapter_pass
        produced.append(parsed)
        rec = {
            "order": contract.order,
            "title": contract.title,
            "contract_digest": contract.digest(),
            "assigned_research": assigned_research_for_chapter(book, work),
            "unresolved_findings": list(work.unresolved_findings),
            "local_repair_attempts": repair_attempts,
            "needs_premium_enhancement": bool(
                getattr(parsed, "needs_premium_enhancement", False)
            ),
        }
        if isinstance(raw, dict):
            rec["provider_assigned_research"] = raw.get("assigned_research")
            rec["provider_contract"] = raw.get("chapter_contract")
        provider_payloads.append(rec)
        if chapter_pass and on_chapter_accepted is not None:
            # Persist immediately: this chapter passed the quality gate, so it
            # must survive an interruption before the next one is generated.
            try:
                on_chapter_accepted([c for c in produced if getattr(c, "accepted", False)])
            except Exception:  # noqa: BLE001
                # A failed save must not discard work that already passed. The
                # chapter stays in `produced` and is returned to the caller.
                pass
        if not chapter_pass:
            failed_orders.append(contract.order)
            if stop_on_failure:
                # Do not generate or charge later chapters.
                remaining = [
                    c.order
                    for c in book.chapters
                    if c.order > contract.order and c.order not in accepted
                ]
                skipped_ungenerated.extend(remaining)
                break

    all_present = len(produced) == len(book.chapters)
    all_accepted = all_present and all(getattr(c, "accepted", False) for c in produced)
    disc, sources = ("", "")
    if all_accepted:
        if back_matter:
            assembled = assemble_manuscript(
                title=book.title,
                subtitle=book.subtitle,
                author=book.author,
                chapters=produced,
                disclaimer="",
                sources="",
            )
            assembled = assembled.rstrip() + "\n\n" + back_matter.strip() + "\n"
        else:
            disc, sources = assemble_back_matter(book)
            assembled = assemble_manuscript(
                title=book.title,
                subtitle=book.subtitle,
                author=book.author,
                chapters=produced,
                disclaimer=disc,
                sources=sources,
            )
    else:
        assembled = assemble_manuscript(
            title=book.title,
            subtitle=book.subtitle,
            author=book.author,
            chapters=produced,
            disclaimer="",
            sources="",
        )
        if back_matter:
            assembled = assembled.rstrip() + "\n\n" + back_matter.strip() + "\n"

    quality = validate_manuscript_quality(manuscript_md=assembled, book_contract=book)
    accepted_out: list[ParsedChapter] = []
    ch_status = {r["order"]: r["status"] for r in quality.chapter_results}
    for ch in produced:
        if ch_status.get(ch.order) == QUALITY_PASS or getattr(ch, "accepted", False) and ch.order not in failed_orders:
            if ch_status.get(ch.order) == QUALITY_PASS:
                ch.accepted = True
                accepted_out.append(ch)
            elif getattr(ch, "accepted", False) and ch.order not in failed_orders:
                # Independent chapter PASS can be kept even when the incomplete
                # book-level quality result is not yet PASS.
                accepted_out.append(ch)
        elif ch.order not in failed_orders:
            failed_orders.append(ch.order)
    # Deduplicate accepted by order, preserving first body.
    seen_acc: set[int] = set()
    unique_acc: list[ParsedChapter] = []
    for ch in accepted_out:
        if ch.order in seen_acc:
            continue
        seen_acc.add(ch.order)
        unique_acc.append(ch)
    return {
        "manuscript_md": assembled,
        "chapters": produced,
        "accepted_chapters": unique_acc,
        "failed_orders": failed_orders,
        "skipped_ungenerated": skipped_ungenerated,
        "assembled_complete": all_accepted,
        "quality": quality,
        "chapter_calls": chapter_calls,
        "billable_chapter_calls": billable_chapter_calls,
        "providers_used": sorted(providers_used),
        "provider_payloads": provider_payloads,
    }


def apply_quality_to_workspace(data: dict, quality: QualityResult) -> dict:
    """Persist quality findings. Does not mutate status by itself."""
    ws = data.setdefault("ebook_workspace", {})
    ws["manuscript_quality"] = quality.as_dict()
    ws["manuscript_quality_status"] = quality.status
    messages = quality.finding_messages
    # Keep outline-fidelity codes in structure_findings; quality in manuscript_qa.
    structure = [f.message for f in quality.findings if f.severity == QUALITY_FAIL and f.code in {
        "STRUCTURAL",
        "PROHIBITED_NUMBERED_BACK_MATTER",
        "MISSING_CORE_CHAPTER",
        "CHAPTER_TITLE_MISMATCH",
        "TOPIC_DRIFT",
        "PLACEHOLDER",
    } or str(f.code).startswith("CHAPTER_")]
    # Also copy fidelity book_findings that look structural.
    structure_msgs = [
        m for m in quality.book_findings
        if any(k in m for k in ("CHAPTER_", "PROHIBITED_", "OUTLINE_", "EXTRA_CHAPTER", "MISSING_CORE"))
    ]
    ws["manuscript_structure_findings"] = structure_msgs or [
        f.message for f in quality.findings if f.severity == QUALITY_FAIL
    ]
    ws["manuscript_qa"] = messages
    return data
