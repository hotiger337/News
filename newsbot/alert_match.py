"""Compare breaking headlines just before Telegram delivery, including translations."""

import json
import re
import unicodedata
from functools import lru_cache


WINDOW = 6 * 3600
MARKER = re.compile(
    r"^\s*(?:\[\s*(?:속보|breaking(?: news)?)\s*\]|\(urgent\)|"
    r"(?:속보|breaking(?: news)?)\s*[:–—-])\s*",
    re.I,
)
NUMBER = r"[+−-]?(?:\d+(?:[.,:/-]\d+)*|\.\d+)"
WORDS = re.compile(NUMBER + r"|[^\W\d_]+|[^\w\s]")
PUNCTUATION = frozenset(""".,:;!…·"'‘’“”()[]【】「」『』""")
PARTICLE = re.compile(r"([가-힣]{2,})(?:은|는|이|가|을|를)$")


@lru_cache(maxsize=512)
def terms(text):
    text = MARKER.sub("", unicodedata.normalize("NFKC", text).casefold())
    # An agency name and its established short form often alternate across feeds.
    text = re.sub(r"(?<![가-힣])한은(?=[은이가을를는]?\b)", "한국은행", text)
    text = re.sub(r"(?<=[가-힣])(?:했습니다|하였다|했다)(?=\W|$)", "", text)
    text = re.sub(
        r"(?<![\d.])\d+\.\d+(?=\s*%)",
        lambda match: match[0].rstrip("0").rstrip("."),
        text,
    )
    text = text.removeprefix("the ")
    return tuple(word for word in WORDS.findall(text) if word not in PUNCTUATION)


def same_terms(left, right):
    if left == right:
        return True

    # Korean spacing varies even within compound nouns. Keep word and number
    # boundaries elsewhere (e.g. "1 2" and "12" are different facts).
    def spacing(words):
        return re.sub(r"(?<=[가-힣]) (?=[가-힣])", "", " ".join(words))

    if spacing(left) == spacing(right):
        return True
    # A newsroom may omit a case particle. Two explicitly different roles,
    # swapped actors, and any different content word remain distinct.
    return len(left) == len(right) and all(
        a == b or PARTICLE.sub(r"\1", a) == b or PARTICLE.sub(r"\1", b) == a
        for a, b in zip(left, right)
    )


def same_headline(left, right):
    a, b = terms(left), terms(right)
    if min(len("".join(a)), len("".join(b))) < 8 or min(len(a), len(b)) < 2:
        return False
    if same_terms(a, b):
        return True

    # "경찰, … 용의자 체포" and "… 용의자를 경찰이 체포했다" name
    # the same actor. Require an explicit subject marker when moving it.
    def moved_subject(title, other):
        lead, comma, body = title.partition(",")
        actor = terms(lead)
        if not comma or len(actor) != 1 or not re.fullmatch(r"[가-힣]{2,}", actor[0]):
            return False
        for i, word in enumerate(other):
            if word in (actor[0] + "이", actor[0] + "가"):
                if same_terms(terms(body), other[:i] + other[i + 1:]):
                    return True
        return False

    if moved_subject(left, b) or moved_subject(right, a):
        return True

    # News desks sometimes lead with the second of two identical clauses.
    # Compare intact clauses so a reversal of the actors in a claim survives.
    def clauses(text):
        return [terms(part) for part in re.split(r"…+|\.{3,}|·{2,}", text)]

    first, second = clauses(left), clauses(right)
    return (
        len(first) == len(second) == 2
        and all(a and b and same_terms(a, b) for a, b in zip(first, reversed(second)))
    )


def repeats(data, ko, prior, prior_ko):
    # A changed RSS revision excerpt may carry the actual update under an
    # unchanged headline. Keep it when the feeds supply distinct detail.
    if (
        data.get("detail") and prior.get("detail")
        and terms(data["detail"]) != terms(prior["detail"])
    ):
        return False
    if data["lang"] == prior["lang"]:
        return same_headline(data["title"], prior["title"])
    left = data["title"] if data["lang"] == "ko" else ko
    right = prior["title"] if prior["lang"] == "ko" else prior_ko
    if not left or not right or not same_headline(left, right):
        return False

    # A translation can omit a figure. Check the original reports as well.
    def numbers(title):
        return [word for word in terms(title) if re.fullmatch(NUMBER, word)]

    return numbers(data["title"]) == numbers(prior["title"])


def group_previous_alert(store, row, channel):
    data = json.loads(row["data"])
    if row["previous"]:
        previous = store.item(row["previous"])
        if previous["urgent"] and not repeats(
            data, row["ko"], json.loads(previous["data"]), previous["ko"]
        ):
            # An actual revision can return to a fact reported before the last update.
            return False
    candidates = store.db.execute(
        """select id,data,ko from items where urgent and channel=? and id<>?
           and found between ? and ? and state in ('sent','sending','uncertain')
           order by state='sent' desc, id""",
        (str(channel), row["id"], row["found"] - WINDOW, row["found"] + WINDOW),
    )
    for candidate in candidates:
        prior = json.loads(candidate["data"])
        if abs(data["published"] - prior["published"]) > WINDOW:
            continue
        if repeats(data, row["ko"], prior, candidate["ko"]):
            with store.db:
                store.replace_representative(row["id"], candidate["id"])
            return True
    return False
