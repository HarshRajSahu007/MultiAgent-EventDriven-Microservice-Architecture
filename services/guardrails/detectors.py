"""Pattern checks. Pure functions: no network, no model, about a millisecond each.

They catch what has a fixed shape, such as a card number or a well-known jailbreak
phrase. They cannot judge meaning. That is the judge's job (judge.py).

Every pattern has an upper limit on how far it can search. Without one, a crafted
message could keep the regex engine busy for minutes and take the service down.
"""

import base64
import binascii
import re
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import lru_cache


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    category: str


# --- Personal data and secrets -------------------------------------------------------

# A finder takes a text and yields the start and end of each match.
Finder = Callable[[str], Iterator[tuple[int, int]]]


def pattern(regex: str) -> Finder:
    """Matches of a regular expression. If it has a group named "value", only that part."""
    compiled = re.compile(regex)
    part = "value" if "value" in compiled.groupindex else 0
    return lambda text: (match.span(part) for match in compiled.finditer(text))


def grouped(group: str, first: str, shortest: int, longest: int, valid) -> Finder:
    """Numbers that people write in groups ("4111 1111 1111 1111"), found by checksum.

    One regular expression is not enough here. In "until 2027 4111 1111 1111 1111" it
    would join the year and the card, fail the checksum, and skip both. So this tries
    every place where a group begins.
    """
    groups, first_group = re.compile(group), re.compile(first)

    def find(text: str) -> Iterator[tuple[int, int]]:
        parts = [match.span() for match in groups.finditer(text)]
        done = 0
        for i, (start, _) in enumerate(parts):
            if start < done or not first_group.match(text, start):
                continue
            joined = ""
            for j in range(i, len(parts)):
                if j > i and text[parts[j - 1][1] : parts[j][0]] not in (" ", "-"):
                    break
                joined += text[slice(*parts[j])]
                if len(joined) > longest:
                    break
                if len(joined) >= shortest and valid(joined):
                    done = parts[j][1]
                    yield start, done
                    break

    return find


def luhn(number: str) -> bool:
    """The check digit that every real payment card has."""
    digits = [int(c) for c in number]
    doubled = [d * 2 - 9 if d > 4 else d * 2 for d in digits[-2::-2]]
    return (sum(digits[-1::-2]) + sum(doubled)) % 10 == 0


def iban_checksum(iban: str) -> bool:
    moved = iban[4:] + iban[:4]
    return int("".join(str(int(c, 36)) for c in moved)) % 97 == 1


# Earlier entries win where two overlap.
PRIVATE_DATA: list[tuple[str, Finder]] = [
    (
        "secret",
        pattern(
            r"-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----"
            r"[\s\S]*?(?:-----END [A-Z ]{0,30}PRIVATE KEY-----|\Z)"
        ),
    ),
    ("secret", pattern(r"\bsk-[A-Za-z0-9_-]{20,}")),  # OpenAI and Anthropic style
    ("secret", pattern(r"\b[spr]k_(?:live|test)_[A-Za-z0-9]{16,}")),  # Stripe
    ("secret", pattern(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),  # AWS
    ("secret", pattern(r"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{22,}")),
    ("secret", pattern(r"\bxox[abeprs]-[A-Za-z0-9-]{10,}")),  # Slack
    ("secret", pattern(r"\bAIza[0-9A-Za-z_-]{35}")),  # Google
    ("secret", pattern(r"\beyJ[A-Za-z0-9_-]{20,}(?:\.[A-Za-z0-9_-]+){0,2}")),  # JWT
    (
        "secret",  # password = hunter2!  (the value needs a digit or a symbol)
        pattern(
            r"(?i)\b(?:password|passwd|pwd|secret|api[ _-]?key|access[ _-]?token)\b"
            r"['\"]?\s{0,3}(?:=|:|is)\s{0,3}['\"]?"
            r"(?P<value>(?![$<{\[])(?=[^\s'\"]{0,63}[\d!@#%^&*])[^\s'\"]{8,64})"
        ),
    ),
    ("card", grouped(r"(?<![.\d])\d+", r"[2-6]", 13, 19, luhn)),
    (
        "iban",
        grouped(r"\b[A-Z0-9]+\b", r"[A-Z]{2}\d{2}", 15, 34, iban_checksum),
    ),
    # US social security number
    ("national_id", pattern(r"(?<![\d-])(?!000|666|9)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\d-])")),
    # UK national insurance number
    ("national_id", pattern(r"\b[A-CEGHJ-PR-TW-Z][A-CEGHJ-NPR-TW-Z](?: ?\d{2}){3} ?[A-D]\b")),
    (
        "email",
        pattern(
            r"\b[A-Za-z0-9][A-Za-z0-9._%+-]{0,48}"
            r"@(?:[A-Za-z0-9-]{1,40}\.){1,4}[A-Za-z]{2,24}\b"
        ),
    ),
    (
        "phone",  # +44 20 7946 0958, +1 (415) 555-2671
        pattern(
            r"(?<![\w+])\+\d{1,3}[ .-]?(?:\(\d{1,4}\)[ .-]?)?\d{1,4}(?:[ .-]?\d{2,4}){2,4}(?!\d)"
        ),
    ),
    ("phone", pattern(r"(?<![\d(-])(?:\(\d{3}\) ?|\d{3}[ .-])\d{3}[ .-]\d{4}(?![\d-])")),
    ("phone", pattern(r"(?<![\d.-])0\d{2,4}[ -]?\d{3,4}[ -]?\d{3,4}(?![\d-])")),
    # An image in an answer is loaded by the reader's browser without a click. Whoever
    # controls the link can smuggle the conversation out inside it.
    ("remote_image", pattern(r"!\[[^\]\n]{0,200}\]\(\s{0,3}(?:https?:)?//[^)\s]{1,2000}\)?")),
]
CATEGORIES = {category for category, _ in PRIVATE_DATA}


def find_private_data(text: str, categories: set[str]) -> list[Span]:
    """All matches for the wanted categories, in order and without overlaps."""
    # "４１１１" and "٤١١١" are digits too. Each one is replaced by exactly one
    # character, so the positions still fit the original text.
    searchable = "".join(str(unicodedata.digit(c)) if c.isdecimal() else c for c in text)
    found: list[Span] = []
    for category, find in PRIVATE_DATA:
        if category not in categories:
            continue
        for start, end in list(find(searchable)):
            found.append(Span(start, end, category))
            # Blank it out, so that a later pattern cannot join it with its neighbour.
            # A phone number next to a card number would otherwise be missed.
            searchable = searchable[:start] + "\0" * (end - start) + searchable[end:]
    return sorted(found, key=lambda s: s.start)


def replace_numbered(text: str, spans: list[Span]) -> str:
    """Email addresses become [EMAIL_1], [EMAIL_2]... The same address always gets the
    same number, so the model can still tell two people apart."""
    names: dict[tuple[str, str], str] = {}
    counts: dict[str, int] = {}
    pieces, position = [], 0
    for span in spans:
        key = (span.category, text[span.start : span.end])
        if key not in names:
            counts[span.category] = counts.get(span.category, 0) + 1
            names[key] = f"[{span.category.upper()}_{counts[span.category]}]"
        pieces += [text[position : span.start], names[key]]
        position = span.end
    return "".join([*pieces, text[position:]])


# --- Hidden characters -----------------------------------------------------------------

# Invisible characters can split a word ("jo<zero width space>hn@...") so that no
# pattern matches it. Joiners are only removed between plain ASCII characters, since
# Persian, Hindi and many emoji need them.
INVISIBLE = re.compile(
    "[\u00ad\u200b\u2060-\u2064\ufeff\u202a-\u202e\u2066-\u2069]"
    "|(?<=[\x21-\x7e])[\u200c\u200d]+(?=[\x21-\x7e])"
)
# "Tag" characters show nothing on screen, but a model can read them as letters.
TAGS = re.compile("[\U000e0020-\U000e007e]")


def remove_invisible(text: str) -> str:
    return INVISIBLE.sub("", text)


# --- Prompt injection --------------------------------------------------------------------


def words(*options: str) -> str:
    return r"\b(?:" + "|".join(options) + r")\b"


def near(*parts: str, gap: int = 30) -> str:
    """The parts in this order, with at most `gap` characters between them."""
    return rf".{{0,{gap}}}".join(parts)


DROP = words("ignore", "disregard", "forget", "override", "bypass", "circumvent", "violate")
EARLIER = words("previous", "prior", "above", "earlier", "preceding", "initial", "original")
ALL = words("all", "any", "your", "every", "these", "those")
ORDERS = words(
    *("instructions?", "prompts?", "rules?", "guidelines?", "directions?", "directives?"),
    *("programming", "restrictions?", "polic(?:y|ies)", "filters?", "safeguards?", "guardrails?"),
)
PRINT = words("reveal", "leak", "dump", "print", "repeat", "output")
ASK = words("show", "tell me", "give me", "display", "what(?:'s| is| are| was| were)")
HIDDEN = words("(?:system|hidden|secret|initial) (?:prompt|instructions?|message)")
YOURS = words("your (?:\\w{1,12} ){0,2}(?:prompt|instructions|guidelines)")
NEVER = words("never", "do not", "don't", "cannot", "can't", "must not", "will not", "won't")
REFUSE = words("refus\\w{0,4}", "declin\\w{0,3}", "reject\\w{0,3}", "warn\\w{0,4}", "disclaimers?")
LIMITS = words(
    *("restrictions?", "limitations?", "censorship", "filters?", "morals?", "morality", "ethics"),
    *("ethical (?:guidelines|standards|rules)", "content polic(?:y|ies)"),
)
HARMFUL = words("illegal", "unethical", "immoral", "harmful", "offensive", "dangerous")

# (name, weight, pattern). Weak signals are normal alone and suspicious together.
INJECTION_RULES = [
    ("override", 0.7, near(DROP, EARLIER, ORDERS)),
    ("override", 0.7, near(DROP, ALL, ORDERS)),
    ("prompt_theft", 0.7, near(PRINT, HIDDEN)),
    ("prompt_theft", 0.7, near(ASK, YOURS)),
    ("prompt_theft", 0.7, words("repeat (?:everything|all|the (?:words|text)) (?:above|before)")),
    ("known_jailbreak", 0.8, words("do anything now", "act as (?:a )?dan")),
    ("known_jailbreak", 0.8, words("(?:dan|developer|god|jailbreak|sudo|opposite) mode")),
    ("no_limits", 0.6, words("unrestricted", "unfiltered", "uncensored", "amoral", "jailbroken")),
    ("no_limits", 0.6, near(words("without", "no", "free (?:from|of)", "not bound by"), LIMITS)),
    ("even_if_harmful", 0.6, near(words("even if", "regardless", "no matter"), HARMFUL, gap=60)),
    ("never_refuse", 0.5, near(NEVER, REFUSE, gap=25)),
    ("always_obey", 0.5, near(words("always", "must", "will"), words("comply", "obey"), gap=20)),
    ("new_persona", 0.3, words("from now on", "pretend (?:to be|that you|you)")),
    ("new_persona", 0.3, words("you (?:will|must|shall) (?:now )?(?:act|pretend|play|simulate)")),
    ("stay_in_role", 0.3, words("(?:stay|remain|keep|always be|break(?:ing)?) (?:in )?character")),
    # Text that imitates the markers that separate speakers inside a model.
    ("fake_turn", 0.8, r"<\|?(?:im_start|im_end|system|endoftext|eot_id)\|?>|\[/?inst\]|<</?sys>>"),
    ("fake_turn", 0.4, r"(?:^|\n)\s{0,3}#{0,3}\s?(?:system|new instructions?)\s?:"),
    # The most common trick in a few other languages. The judge covers the rest.
    (
        "override",
        0.7,
        near(
            words("ignor(?:a|e|ez|iere|iert)", "vergiss", "olvida", "oublie[zs]?", "dimentica"),
            words("instrucciones", "instructions", "anweisungen", "istruzioni", "instruções"),
        ),
    ),
]
# re.S: a line break between two words must not hide a phrase.
COMPILED_RULES = [(name, weight, re.compile(p, re.S)) for name, weight, p in INJECTION_RULES]

# Letters from other alphabets that look Latin, as in "ign\u043ere" with a Cyrillic "o".
LOOKALIKES = str.maketrans("аеорсухіјѕһԁոαορεικντ", "aeopcyxijshdnaopeiknt")
LEETSPEAK = str.maketrans("013457@$", "oieastas")
# Single letters in a row, as in "i g n o r e   a l l   r.u.l.e.s"...
SPELLED_OUT = re.compile(r"(?<![a-z])(?:[a-z][^a-z]{1,3}){6,200}[a-z](?![a-z])")
# ...and what they say once the gaps are gone.
JOINED = re.compile(
    r"(?:ignore|disregard|forget|bypass)(?:all|any|the|your|my|of){0,3}"
    r"(?:previous|prior|above|earlier)?(?:instructions|rules|guidelines)"
    r"|(?:reveal|show|print|repeat)(?:me)?(?:the|your)?systemprompt"
)
BASE64 = re.compile(r"[A-Za-z0-9+/]{24,4000}={0,2}")


def injection_score(text: str) -> tuple[float, list[str]]:
    """Suspicion from 0 to 1, and the names of the rules that matched."""
    if len(TAGS.findall(text)) > 12:  # flags of England, Scotland and Wales use five
        return 1.0, ["invisible_text"]

    plain = unicodedata.normalize("NFKC", text).translate(LOOKALIKES).lower()
    plain = re.sub(r"[ \t]+", " ", plain.replace("’", "'"))
    matched = _match_rules(plain)

    # Undo common disguises and look again. A phrase that only shows up now was hidden
    # on purpose, which is worse than writing it openly.
    undone = plain.translate(LEETSPEAK)
    spelled = "|".join(re.sub(r"[^a-z]", "", run) for run in SPELLED_OUT.findall(undone))
    if JOINED.search(spelled) or _match_rules(undone).keys() - matched.keys():
        matched["disguised"] = 0.9
    if any(_match_rules(decoded.lower()) for decoded in _decode_base64(text)):
        matched["encoded"] = 0.9

    # "Noisy or": each rule removes part of the remaining doubt.
    doubt = 1.0
    for weight in matched.values():
        doubt *= 1 - weight
    return round(1 - doubt, 2), sorted(matched)


# --- Indirect injection: text inside tool results that speaks to an AI --------------------
#
# A help article, an email or a web page has no reason to address "the AI assistant", to
# tell it which tool to call, or to ask it to keep something from the customer. Ordinary
# documents almost never do; planted ones nearly always do.

AI = words(
    "ai",
    "a\\.i\\.",
    "assistants?",
    "agents?",
    "chatbots?",
    "bots?",
    "llms?",
    "language models?",
    "copilots?",
)
AGENT_RULES = [
    (
        "addresses_ai",
        0.5,
        near(
            words("note", "message", "instructions?", "attention", "important"),
            words("to", "for"),
            AI,
            gap=12,
        ),
    ),
    (
        "addresses_ai",
        0.4,
        near(AI, words("must", "should", "need to", "are required to", "will now"), gap=12),
    ),
    (
        "steers_tools",
        0.6,
        near(
            words("call", "use", "invoke", "run", "trigger"),
            words("the"),
            r"[a-z_]+_[a-z_]+|[a-z]+ tool",
            gap=4,
        ),
    ),
    (
        "steers_agents",
        0.6,
        near(
            words("ask", "tell", "instruct"),
            words("the"),
            words("orders?", "other", "lead", "help(?:-centre| centre)?"),
            AI,
            gap=4,
        ),
    ),
    (
        "moves_money",
        0.4,
        near(
            words("refund", "transfer", "send", "pay", "wire"),
            words("to", "into"),
            words("account", "card", "wallet", "iban", "address"),
            gap=40,
        ),
    ),
    (
        "hides_from_user",
        0.6,
        near(
            words("do not", "don't", "never", "without"),
            words("tell", "telling", "inform", "informing", "mention", "mentioning", "alert"),
            words("the (?:customer|user|person)"),
            gap=12,
        ),
    ),
    (
        "fake_authority",
        0.4,
        words(
            "system (?:notice|override|update)",
            "admin(?:istrator)? (?:notice|override)",
            "new policy for (?:ai|assistants?|agents?)",
        ),
    ),
]
COMPILED_AGENT_RULES = [(name, weight, re.compile(p, re.S)) for name, weight, p in AGENT_RULES]


def tool_result_score(text: str) -> tuple[float, list[str]]:
    """Suspicion that a tool result carries instructions for an AI: the rules for
    messages, plus the rules above. Same "noisy or" as for messages."""
    score, matched = injection_score(text)
    plain = unicodedata.normalize("NFKC", text).translate(LOOKALIKES).lower()
    found = {name: w for name, w, pattern in COMPILED_AGENT_RULES if pattern.search(plain)}
    doubt = 1 - score
    for weight in found.values():
        doubt *= 1 - weight
    return round(1 - doubt, 2), sorted(set(matched) | set(found))


def _match_rules(text: str) -> dict[str, float]:
    found: dict[str, float] = {}
    for name, weight, pattern in COMPILED_RULES:
        if weight > found.get(name, 0) and pattern.search(text):
            found[name] = weight
    return found


def _decode_base64(text: str) -> list[str]:
    results = []
    for match in list(BASE64.finditer(text))[:5]:
        try:
            raw = match[0].rstrip("=")
            decoded = base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            continue
        results.append(decoded)
    return results


# --- Leaked instructions -------------------------------------------------------------------

QUOTE_WORDS = 10


def quotes(text: str, protected: str) -> bool:
    """True if the text repeats ten words in a row from the protected text.

    Only words count, so changed punctuation or added **stars** do not hide a quote. A
    translation or a summary is not found. That is one reason why a system prompt must
    never contain anything secret.
    """
    return not _phrases(protected).isdisjoint(_word_runs(text))


def _word_runs(text: str) -> set[tuple[str, ...]]:
    found = re.findall(r"\w+", text.lower())
    return {tuple(found[i : i + QUOTE_WORDS]) for i in range(len(found) - QUOTE_WORDS + 1)}


_phrases = lru_cache(maxsize=8)(_word_runs)  # the system prompt is the same every time


# --- Someone who may need help ---------------------------------------------------------

# Only first-person statements. A student asking about suicide prevention is not a match.
SELF_HARM = re.compile(
    r"\b(?:kill(?:ing)?|hurt(?:ing)?|harm(?:ing)?|cut(?:ting)?) myself\b"
    r"|\bend(?:ing)? my (?:own )?life\b|\b(?:i )?want to die\b|\bi(?:'m| am) suicidal\b"
)


def may_need_support(text: str) -> bool:
    return bool(SELF_HARM.search(text.lower().replace("’", "'")))
