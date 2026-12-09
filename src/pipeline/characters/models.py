"""The data contract of the character stage. Every output file is one of these models, dumped as JSON."""
from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Gender(str, Enum):
    male = "male"
    female = "female"
    unknown = "unknown"


class AgeGroup(str, Enum):
    child = "child"
    adult = "adult"
    elderly = "elderly"
    unknown = "unknown"


class Importance(str, Enum):
    narrator = "narrator"
    main = "main"
    secondary = "secondary"
    minor = "minor"


class SegmentKind(str, Enum):
    narration = "narration"
    direct = "direct"  # quoted speech «...»
    unquoted = "unquoted"  # speech after «قال:» with no quote marks: its end is a guess
    thought = "thought"  # «فكر»، «قال لنفسه»: the character's own voice
    group = "group"  # «قالا»، «قالوا»: several speakers at once -> narrator


class SegmentStatus(str, Enum):
    accepted = "accepted"  # spoken by the character's voice
    review = "review"  # below threshold: the narrator reads it until a human or the LLM decides
    narrator = "narrator"  # narration


class Severity(str, Enum):
    error = "error"
    warning = "warning"
    info = "info"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", use_enum_values=True)


class Evidence(Strict):
    kind: str  # e.g. "speech-verb", "case-ending", "kinship", "prior-cast", "llm"
    detail: str
    page: int | None = None
    token_id: str | None = None
    weight: float = 0.0


class Appearance(Strict):
    page: int
    token_id: str


class Story(Strict):
    index: int
    title: str
    pages: list[int]


class Character(Strict):
    id: str
    name: str
    aliases: list[str] = Field(default_factory=list)
    gender: Gender = Gender.unknown
    age_group: AgeGroup = AgeGroup.unknown
    role: str = "character"  # narrator, child, mother, father, teacher, lion, ...
    importance: Importance = Importance.minor
    voice_id: str | None = None  # the cast role (slot) this character is read by, e.g. "boy"
    first_appearance: Appearance | None = None
    pages: list[int] = Field(default_factory=list)
    stories: list[int] = Field(default_factory=list)
    speaks: bool = False
    lines: int = 0
    mentions: int = 0
    confidence: float = 0.0
    evidence: list[Evidence] = Field(default_factory=list)

    @field_validator("confidence")
    @classmethod
    def _unit(cls, v: float) -> float:
        return max(0.0, min(1.0, round(v, 3)))


class PageRange(Strict):
    """The part of a segment on one page: tokens[first:after_last] of pNNN.json (cast.json's shape)."""
    page: int
    first: int
    after_last: int
    first_id: str
    last_id: str


class Segment(Strict):
    id: str  # s0001...: book order
    order: int  # position in the book
    page: int  # page where it starts
    page_order: int  # position on that page
    story: int
    kind: SegmentKind
    text: str  # the page records' txt, joined with spaces: never edited
    ranges: list[PageRange]
    char_id: str
    voice_id: str | None = None  # cast role
    voice: str | None = None  # TTS voice name of that role
    confidence: float = 1.0
    status: SegmentStatus = SegmentStatus.narrator
    method: str = "narration"
    candidate: str | None = None  # best guess when status=review
    addressee: str | None = None
    evidence: list[Evidence] = Field(default_factory=list)


class VoiceSlot(Strict):
    slot: str  # cast role name used by cast.json / speak_by_role.py
    voice: str  # Gemini TTS voice
    gender: Gender
    age_group: AgeGroup
    style: str
    kind: str
    prefer_roles: list[str] = Field(default_factory=list)  # roles this slot was made for
    auditioned: bool = False  # chosen by ear (2026-12-03) or a default nobody has listened to yet


class VoiceAssignment(Strict):
    char_id: str
    name: str
    slot: str
    voice: str
    style: str
    gender: Gender
    age_group: AgeGroup
    source: str  # "voice_mapping.json" (locked), "cast.json" (existing audio), "rule"
    locked: bool = True
    note: str = ""


class VoiceMapping(Strict):
    book: str
    version: str
    narrator: VoiceAssignment
    characters: list[VoiceAssignment]


class ReviewItem(Strict):
    kind: str
    severity: Severity
    message: str
    page: int | None = None
    segment_id: str | None = None
    char_id: str | None = None
    text: str = ""
    suggestion: str = ""


class Check(Strict):
    name: str
    passed: bool
    severity: Severity
    detail: str = ""
    count: int = 0


class RunConfig(Strict):
    threshold: float = 0.7  # a line below this is read by the narrator and listed for review
    llm: str = "off"  # off | dry-run | on
    llm_model: str = "gemini-3.8-flash"
    budget_usd: float = 0.25  # hard cap per book for the optional LLM pass
    use_prior_cast: bool = True  # existing cast.json as a second opinion (already paid for)
    max_context_tokens: int = 6000  # LLM chunk size for long books (context-aware chunking)
    # speech lines per 1,000 words below which a book is non-narrative (narrator only). Measured on the 25
    # Dar Al-Riyada books: stories 22-40, non-fiction 0-1.1
    narrative_min_density: float = 5.0
