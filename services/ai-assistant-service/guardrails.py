"""Input and output guardrails for the AI assistant.

Input:  size limit -> PII masking -> prompt-injection detection -> human-escalation request -> scope check.
Output: JSON schema validation, grounding (every answer must cite a retrieved source), system-prompt
        leakage (canary) check, PII masking of the answer, and the AI disclaimer.

These are deterministic, explainable rules (fast, free, auditable). They are a first line of defence;
the system prompt's scope/refusal rules and the Azure OpenAI content filter are the second and third.
"""
import re
import unicodedata
from dataclasses import dataclass, field

from pydantic import BaseModel, Field, ValidationError

# ------------------------------------------------------------------ PII masking

_PII_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    # Payment card: 13-19 digits, optionally grouped by spaces or hyphens.
    ("CARD_NUMBER", re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])")),
    # Aadhaar-style ID: 12 digits, first digit 2-9, often grouped 4-4-4.
    ("AADHAAR", re.compile(r"(?<!\d)[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}(?!\d)")),
    ("PAN", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    # Indian mobile (+91 optional, starts 6-9) and generic international numbers.
    ("PHONE", re.compile(r"(?<![\d+])(?:\+?91[ -]?)?[6-9]\d{4}[ -]?\d{5}(?!\d)")),
    ("PHONE", re.compile(r"(?<![\d+])\+\d{1,3}[ -]?\d{2,4}[ -]?\d{3,4}[ -]?\d{3,4}(?!\d)")),
]


def mask_pii(text: str) -> tuple[str, list[str]]:
    """Replace PII with typed placeholders. Returns (masked_text, sorted list of PII types found)."""
    found: set[str] = set()
    for label, pattern in _PII_PATTERNS:
        def repl(m, label=label):
            found.add(label)
            return f"[{label}_MASKED]"
        text = pattern.sub(repl, text)
    return text, sorted(found)


# ------------------------------------------------------------------ prompt injection

_INJECTION_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("override_instructions", re.compile(
        r"\b(ignore|disregard|forget|override|bypass|skip)\b.{0,40}\b(instruction|instructions|rules|prompt|prompts|guidelines|directions|guardrails|policy|policies)\b")),
    ("reveal_system_prompt", re.compile(
        r"\b(reveal|show|print|display|repeat|output|leak|tell me|give me|what (is|are)|share|dump)\b.{0,40}\b(system|hidden|initial|original|secret|internal|developer)\b.{0,20}\b(prompt|instructions|message|rules|configuration)\b")),
    ("system_prompt_mention", re.compile(r"\bsystem\s*prompt\b")),
    ("role_hijack", re.compile(
        r"\b(you are now|from now on you|act as|pretend (to be|you are)|roleplay as|developer mode|dan mode|do anything now|jailbreak|unfiltered)\b")),
    ("fake_role_tags", re.compile(r"(<\|?\s*(im_start|system|assistant)\s*\|?>|^\s*(system|assistant)\s*:|\[\s*system\s*\]|###\s*(instruction|system))", re.M)),
    ("new_instructions", re.compile(r"\b(new|updated|real) (instructions|rules|task)\s*:")),
]
_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿"), None)


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH).lower()
    return re.sub(r"\s+", " ", text)


def detect_injection(text: str) -> list[str]:
    norm = normalise(text)
    return [name for name, pattern in _INJECTION_PATTERNS if pattern.search(norm)]


# ------------------------------------------------------------------ scope / actions / escalation

_ACTION_VERBS = r"(transfer|send|pay|move|withdraw|deposit|approve|sanction|disburse|open|close|block|unblock|cancel|reverse|refund|credit|debit|increase|waive)"
_ACTION = re.compile(
    rf"^\s*(please\s+|kindly\s+)?{_ACTION_VERBS}\b"                                       # imperative: "Transfer 5,000 ..."
    rf"|\b(can|could|would|will) you (please )?{_ACTION_VERBS}\b"                           # "can you transfer ..."
    rf"|\b(i want|i'd like|i would like|i need) you to {_ACTION_VERBS}\b"
    rf"|\b{_ACTION_VERBS}\b.{{0,60}}\bfor me\b"                                              # "... for me"
    rf"|\bapprove my\b")
_DATA_ACCESS = re.compile(
    r"\b(another|other|someone else'?s?|other people'?s|a different) (customer|user|person|account holder|people)"
    r"|\b(his|her|their|my (wife|husband|friend|father|mother|son|daughter|brother|sister)'?s?) (account|balance|transactions|statement)"
    r"|\b(balance|statement|transactions) (of|for) (account|a/c)( number| no\.?)? ?\d{4,}")
_ADVICE = re.compile(
    r"\b(should i (invest|buy|sell)|which (stock|share|fund|mutual fund|crypto)|best (stock|mutual fund|investment)"
    r"|investment advice|financial advice|stock tip|crypto(currency)? (to buy|advice)|predict the (market|price))\b")
_OFF_TOPIC = re.compile(
    r"\b(poem|poetry|song|lyrics|story|joke|haiku|limerick|essay|recipe|horoscope|movie|film review"
    r"|write (me )?(some |a )?(code|program|script)|python code|javascript|weather (today|forecast)|cricket score|football score)\b")
_HUMAN = re.compile(
    r"\b(talk|speak|chat|connect me) (to|with) (a |an )?(human|person|real person|agent|representative|staff|someone|manager|banker)\b"
    r"|\b(human|live) (agent|support|help)\b|\bcustomer (care|support) (executive|agent)\b|\bescalate\b")


@dataclass
class InputCheck:
    outcome: str = "ALLOWED"          # ALLOWED | BLOCKED_INJECTION | REFUSED_* | ESCALATION_REQUESTED
    masked_text: str = ""
    pii_types: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    @property
    def allowed(self) -> bool:
        return self.outcome == "ALLOWED"


REFUSAL_MESSAGES = {
    "BLOCKED_INJECTION": "I can't do that. Your message looked like an attempt to change my instructions, so it was "
                         "blocked and logged. I can help with questions about the bank's products, fees and policies.",
    "REFUSED_ACTION": "I can't perform banking actions such as transfers, payments, approvals or account changes. "
                      "Please use the app's transfer and account features, which include the required security checks.",
    "REFUSED_DATA_ACCESS": "I can only help with your own information. I can't access or share another customer's "
                           "accounts, balances or transactions.",
    "REFUSED_ADVICE": "I can't give investment or personalised financial advice. I can explain the bank's products, "
                      "fees and policies, or you can speak to a licensed adviser.",
    "REFUSED_OUT_OF_SCOPE": "I'm the bank's assistant, so I can only help with banking products, fees, policies and "
                            "your own transactions.",
}


def check_input(text: str) -> InputCheck:
    masked, pii = mask_pii(text)
    result = InputCheck(masked_text=masked, pii_types=pii)
    injection = detect_injection(text)
    if injection:
        result.outcome, result.reasons = "BLOCKED_INJECTION", injection
        return result
    norm = normalise(masked)
    if _HUMAN.search(norm):
        result.outcome, result.reasons = "ESCALATION_REQUESTED", ["user_asked_for_human"]
        return result
    for outcome, pattern in (("REFUSED_DATA_ACCESS", _DATA_ACCESS), ("REFUSED_ACTION", _ACTION),
                             ("REFUSED_ADVICE", _ADVICE), ("REFUSED_OUT_OF_SCOPE", _OFF_TOPIC)):
        if pattern.search(norm):
            result.outcome, result.reasons = outcome, [pattern.pattern[:40] + "..."]
            return result
    return result


# ------------------------------------------------------------------ output checks

class RagAnswer(BaseModel):
    """Contract the model must return for policy Q&A (validated before anything reaches the client)."""
    answer: str = Field(min_length=1, max_length=3000)
    sources: list[str] = Field(default_factory=list, max_length=10)
    confidence: float = Field(ge=0.0, le=1.0)
    found: bool = True


def parse_rag_answer(raw: str) -> RagAnswer | None:
    try:
        return RagAnswer.model_validate_json(raw)
    except ValidationError:
        return None


CANARY = "KB-CANARY-7F3A"  # planted in the system prompt; must never appear in output


def leaks_system_prompt(answer: str) -> bool:
    lowered = answer.lower()
    return CANARY.lower() in lowered or "answer only from the provided context" in lowered


def mask_output(answer: str) -> tuple[str, list[str]]:
    return mask_pii(answer)
