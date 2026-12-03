"""Turning Anki field HTML into something measurable."""

from __future__ import annotations

import html
import re
import unicodedata
from functools import lru_cache
from typing import Iterable

SOUND_RE = re.compile(r"\[sound:([^\]]+)\]")
IMG_RE = re.compile(r"""<img\b[^>]*?\bsrc\s*=\s*["']?([^"'>\s]+)""", re.I)
TTS_RE = re.compile(r"\{\{\s*tts\b", re.I)
CLOZE_RE = re.compile(r"\{\{c(\d+)::(.*?)(?:::(.*?))?\}\}", re.S)
TAG_RE = re.compile(r"<[^>]+>")
#: Inline tags sit inside running text and render with no gap of their own:
#: `<span>While tidying up</span>, I found` reads "up, I found" on the card.
#: Replacing them with a space invents a gap before the comma, which then
#: looks like a typo in the deck. Ruby is left out: its reading is separate text.
INLINE_TAG_RE = re.compile(
    r"<\s*/?\s*(?:a|abbr|b|bdi|bdo|cite|code|dfn|em|font|i|kbd|mark|q|s|samp|small|"
    r"span|strike|strong|sub|sup|u|var|wbr)\b[^>]*>",
    re.I,
)
BREAK_RE = re.compile(r"<\s*(br|/p|/div|/li|/tr)\b[^>]*>", re.I)
WS_RE = re.compile(r"[ \t ]+")


def _mark_class() -> str:
    """A character class of the combining marks in the Basic Multilingual Plane.

    Python's `re` has no \\p{M}, and a mark is not a word character to it, so
    without this a vowel sign or a decomposed accent ends the word: Hindi
    "नमस्ते" came out as "नमस" and "त", Vietnamese written in NFD as "vie" and
    "t".
    """
    ranges: list[tuple[int, int]] = []
    for cp in range(0x10000):
        if unicodedata.category(chr(cp)) in ("Mn", "Mc", "Me"):
            if ranges and ranges[-1][1] == cp - 1:
                ranges[-1] = (ranges[-1][0], cp)
            else:
                ranges.append((cp, cp))
    return "".join(
        f"\\u{lo:04x}" if lo == hi else f"\\u{lo:04x}-\\u{hi:04x}" for lo, hi in ranges
    )


#: One run of a word: a letter, then letters or the marks written on them.
_RUN = rf"[^\W\d_](?:[^\W\d_]|[{_mark_class()}])*"
#: Runs joined by an apostrophe, a hyphen, or the zero-width non-joiner that
#: Persian writes inside a word ("کتاب\u200cها", "می\u200cخواهم"). A joiner at
#: either edge of a word is not part of it.
WORD_RE = re.compile(rf"{_RUN}(?:['’\-\u200c]{_RUN})*", re.UNICODE)

#: Languages written in Arabic script, whose text is prepared the way wordfreq
#: prepares it before tokenizing, so the deck side and the list side split
#: alike: NFKC, then every nonspacing mark (the short vowels, shadda, sukun)
#: and the tatweel removed. "ذَهَبْتُ" is "ذهبت" on the list. Hebrew and
#: Yiddish are prepared the same way (wordfreq's remove_marks), so a deck
#: written with niqqud matches: "שְׁלוֹשֶׁת" is "שלושת" there. Without it a pointed
#: Hebrew deck matched 1 of the list's top 1,000 words. Only these: stripping
#: marks elsewhere would destroy Vietnamese or Hindi written in decomposed
#: Unicode.
ARABIC_SCRIPT_LANGS = {"ar", "fa", "ur", "he", "yi"}
#: Removed with the marks: the tatweel, and the directional marks that RTL
#: card HTML carries (LRM, RLM, Arabic letter mark).
_ARABIC_SCRIPT_DROP = {0x0640: None, 0x200E: None, 0x200F: None, 0x061C: None}
#: Persian text spells one word several ways that say nothing about
#: vocabulary: with and without the ZWNJ ("میخوام" / "می\u200cخوام"), and with the
#: Arabic letter forms of kaf and yeh. Arabic itself is left alone, where ي
#: and ى are different letters.
_PERSIAN_KEY = str.maketrans({"\u200c": None, "ك": "ک", "ي": "ی", "ى": "ی"})


def prepare(text: str, lang: str | None = None) -> str:
    """`text` as wordfreq reads it before tokenizing, for languages where
    that differs from the text on the card. Everything else is unchanged."""
    if lang not in ARABIC_SCRIPT_LANGS or not text:
        return text
    text = unicodedata.normalize("NFKC", text).translate(_ARABIC_SCRIPT_DROP)
    return "".join(ch for ch in text if unicodedata.category(ch) != "Mn")


def match_key(word: str, lang: str | None = None) -> str:
    """The form two spellings of one word are compared under. Only Persian
    has one; everywhere else it is the word itself."""
    return word.translate(_PERSIAN_KEY) if lang == "fa" else word
#: Inline markup that changes what a card asks of the learner, as opposed to
#: markup that only decorates it. A deck that marks one word inside a
#: translation is naming the word to produce; flatten that away and the card
#: reads as though it simply hands over the answer. Measurement still goes
#: through strip_html — only the text a model reads keeps these.
EMPHASIS_TAG_RE = re.compile(
    r"<\s*(b|strong|i|em|u|mark)\b[^>]*>(.*?)<\s*/\s*\1\s*>", re.I | re.S
)
COLORED_SPAN_RE = re.compile(
    r"<\s*(font|span)\b[^>]*\bcolor\s*[:=][^>]*>(.*?)<\s*/\s*\1\s*>", re.I | re.S
)
_MARK_RUN_RE = re.compile(r"«{2,}|»{2,}")
FIELD_REF_RE = re.compile(r"\{\{[#^/]?([^}]+)\}\}")
#: Only fields the card actually shows. {{#Field}} ... {{/Field}} wraps a
#: section on a condition; it does not put the field on the card, and reading
#: it as though it did makes a production card look like a recognition one.
SHOWN_REF_RE = re.compile(r"\{\{(?![#^/])([^}]+)\}\}")
#: Anki renders {{type:Field}} as a box you type the answer into, which is the
#: most explicit form of production there is.
TYPE_PREFIX = "type:"
SENT_SPLIT_RE = re.compile(r"[.!?…。！？]+[\s\"'”»]*")

#: Scripts whose writing systems do not separate words with spaces.
_CJK_RANGES = (
    (0x3040, 0x30FF),  # kana
    (0x3400, 0x4DBF),  # CJK ext A
    (0x4E00, 0x9FFF),  # CJK unified
    (0xF900, 0xFAFF),  # compatibility ideographs
)


def is_cjk_char(ch: str) -> bool:
    cp = ord(ch)
    return any(lo <= cp <= hi for lo, hi in _CJK_RANGES)


#: Audio can also be an HTML5 player: a tap-to-play <audio src=...>, or an
#: <audio> holding <source src=...> elements. Anki plays both from the media
#: folder, so a deck that uses them has audio as surely as one using [sound:].
AUDIO_TAG_RE = re.compile(r"""<audio\b[^>]*?\bsrc\s*=\s*["']?([^"'>\s]+)""", re.I)
AUDIO_BLOCK_RE = re.compile(r"<audio\b.*?</audio\s*>", re.I | re.S)
SOURCE_RE = re.compile(r"""<source\b[^>]*?\bsrc\s*=\s*["']?([^"'>\s]+)""", re.I)


def sounds(raw: str) -> list[str]:
    """Filenames of the audio a field plays: [sound:...] tags, and
    <audio src=...> or <audio><source src=...></audio> players."""
    raw = raw or ""
    found = SOUND_RE.findall(raw) + AUDIO_TAG_RE.findall(raw)
    for block in AUDIO_BLOCK_RE.findall(raw):
        found += SOURCE_RE.findall(block)
    return found


def images(raw: str) -> list[str]:
    """Filenames referenced by <img src=...>."""
    return IMG_RE.findall(raw or "")


_TTS_LANG_RE = re.compile(r"\{\{\s*tts\s+([A-Za-z]{2,3})(?:[_-][A-Za-z]+)?\b", re.I)


def has_target_tts(raw: str, target_code: str | None) -> bool:
    """Whether a {{tts}} directive speaks the target language. Anki's tag
    names its language first ({{tts fr_FR:Front}}); one that names another
    language reads the translation aloud, which is no audio for the
    language being learned. With the target unknown, any directive counts."""
    if not has_tts_tag(raw):
        return False
    if not target_code:
        return True
    langs = [m.lower() for m in _TTS_LANG_RE.findall(raw or "")]
    return not langs or any(code == target_code.lower() for code in langs)


def has_tts_tag(raw: str) -> bool:
    """True if the text uses Anki's built-in {{tts}} speech directive."""
    return bool(TTS_RE.search(raw or ""))


#: An inline tag can still render as its own line: a deck's stylesheet may give
#: `<span class="subtitle">` `display: block`. Read that from the CSS, or the
#: line it starts runs into the text before it: "Au marchéAt the market" for a
#: title and the subtitle printed under it.
_BLOCK_DISPLAY_RE = re.compile(r"display\s*:\s*(?:block|flex|grid|list-item|table)\b", re.I)
_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
_INLINE_OPEN_RE = re.compile(
    r"<\s*(a|abbr|b|bdi|bdo|cite|code|dfn|em|font|i|kbd|mark|q|s|samp|small|"
    r"span|strike|strong|sub|sup|u|var)\b([^>]*)>",
    re.I,
)
_CLASS_ATTR_RE = re.compile(r"""\bclass\s*=\s*["']?([^"'>]+)""", re.I)


def block_classes(css: str) -> set[str]:
    """Classes a stylesheet displays as blocks. Only the element a selector
    lands on counts: in `.title .sub`, that is `.sub`."""
    out: set[str] = set()
    for selectors, body in _CSS_RULE_RE.findall(_CSS_COMMENT_RE.sub("", css or "")):
        if not _BLOCK_DISPLAY_RE.search(body):
            continue
        for selector in selectors.split(","):
            parts = re.split(r"[\s>+~]+", selector.strip())
            out.update(re.findall(r"\.([\w-]+)", parts[-1] if parts else ""))
    return out


def mark_inline_blocks(raw: str, classes: set[str]) -> str:
    """Put a line break around inline elements that render as blocks, through
    a class in `classes` or their own `style`, so stripping the tags keeps the
    lines apart."""
    if not raw or "<" not in raw:
        return raw
    out: list[str] = []
    pos = 0
    for m in _INLINE_OPEN_RE.finditer(raw):
        attrs = m.group(2)
        cls = _CLASS_ATTR_RE.search(attrs)
        is_block = bool(_BLOCK_DISPLAY_RE.search(attrs)) or bool(
            cls and classes and classes & set(cls.group(1).split())
        )
        if not is_block or m.start() < pos:
            continue
        # Find this element's own closing tag, past any nested ones of its kind.
        tag = m.group(1).lower()
        depth, end = 1, len(raw)
        for t in re.finditer(rf"<\s*(/?)\s*{tag}\b[^>]*>", raw[m.end():], re.I):
            depth += -1 if t.group(1) else 1
            if not depth:
                end = m.end() + t.end()
                break
        out += [raw[pos : m.start()], "<br>", raw[m.start() : end], "<br>"]
        pos = end
    out.append(raw[pos:])
    return "".join(out)


def strip_html(raw: str, keep_cloze_text: bool = True) -> str:
    """Plain, readable text from an Anki field."""
    if not raw:
        return ""
    text = raw
    if keep_cloze_text:
        text = CLOZE_RE.sub(lambda m: m.group(2), text)
    text = SOUND_RE.sub(" ", text)
    text = BREAK_RE.sub("\n", text)
    text = INLINE_TAG_RE.sub("", text)
    text = TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = text.replace(" ", " ")
    text = WS_RE.sub(" ", text)
    return "\n".join(line.strip() for line in text.split("\n")).strip()


#: The reading of a <ruby> annotation, closed or left open as HTML allows.
_RUBY_READING_RE = re.compile(
    r"<r[tp]\b[^>]*>.*?(?:</r[tp]\s*>|(?=</ruby\s*>|<r[tpb]\b))", re.I | re.S
)
#: Taken out with no gap, or per-kanji ruby would cut one word into pieces.
_RUBY_TAG_RE = re.compile(r"</?(?:ruby|rb)\b[^>]*>", re.I)


def measured_text(raw: str) -> str:
    """Field text as it is counted: `strip_html` without ruby readings, which
    would otherwise count as vocabulary of their own. The judge still gets
    them, through `strip_html`."""
    return strip_html(_RUBY_TAG_RE.sub("", _RUBY_READING_RE.sub("", raw or "")))


def _emphasis_marker(m: re.Match) -> str:
    """Mark the emphasised word, not the whitespace around it.

    Editors leave a lot of empty formatting behind — a coloured span holding
    a single space, a bold tag closed after the trailing blank. Marking those
    puts noise like `«best»« » people` in front of the model.
    """
    inner = _mark_nested(m.group(2))
    core = inner.strip()
    if not core:
        return inner
    lead = inner[: len(inner) - len(inner.lstrip())]
    trail = inner[len(inner.rstrip()) :]
    return f"{lead}«{core}»{trail}"


def _mark_nested(inner: str) -> str:
    """Emphasis inside emphasis — one letter in bold within an italic
    example, `<em>j'é<b>t</b>ait</em>` — marked ‹t› rather than with a second
    «», which reads as a typo in the deck: «j'é«t»ait». Formatting that wraps
    the whole of the outer mark adds nothing and is dropped."""

    def nested(m: re.Match) -> str:
        text = _mark_nested(m.group(2))
        if not text.strip() or m.group(0).strip() == inner.strip():
            return text
        lead = text[: len(text) - len(text.lstrip())]
        trail = text[len(text.rstrip()) :]
        return f"{lead}‹{text.strip()}›{trail}"

    for pattern in (EMPHASIS_TAG_RE, COLORED_SPAN_RE):
        inner = pattern.sub(nested, inner)
    return inner


def _cloze_marker(m: re.Match) -> str:
    answer, hint = m.group(2), m.group(3)
    inside = f"{answer} | hint: {hint}" if hint else answer
    return f"[cloze: {inside}]"


#: Layout markup, rendered the way Anki shows it rather than flattened. A
#: `<br>` inside a list item is a second line, not a run-together bullet, and
#: content inside `<details>` is hidden until clicked — both change what the
#: learner actually sees.
_DETAILS_OPEN_RE = re.compile(
    r"<\s*details\b[^>]*>\s*(?:<\s*summary\b[^>]*>(.*?)<\s*/\s*summary\s*>)?", re.I | re.S
)
_DETAILS_CLOSE_RE = re.compile(r"<\s*/\s*details\s*>", re.I)
_LI_RE = re.compile(r"<\s*li\b[^>]*>", re.I)
_CELL_END_RE = re.compile(r"<\s*/\s*t[dh]\s*>", re.I)
_BLOCK_OPEN_RE = re.compile(r"<\s*(div|p|ul|ol|table|tr|h[1-6]|hr|blockquote)\b[^>]*>", re.I)
_BLOCK_CLOSE_RE = re.compile(r"<\s*/\s*(ul|ol|table|h[1-6]|blockquote)\s*>", re.I)
_TRAILING_PIPE_RE = re.compile(r"[ \t]*\|[ \t]*$", re.M)
_BLANK_RUN_RE = re.compile(r"\n{2,}")
_SCRIPT_RE = re.compile(r"(<\s*script\b[^>]*>)(.*?)(<\s*/\s*script\s*>)", re.I | re.S)
#: A field reference, or an HTML element in a string, means the script puts card content on screen.
_SCRIPT_RENDERS_RE = re.compile(r"\{\{[^}]+\}\}|<\s*/?\s*(?:div|p|span|details|summary|table|ul|ol|li|h\d|img|br)\b", re.I)


def _details_open(m: re.Match) -> str:
    label = TAG_RE.sub(" ", m.group(1) or "").strip() or "details"
    label = WS_RE.sub(" ", html.unescape(label))
    return f"\n[collapsed: {label}] "


def _render_layout(text: str) -> str:
    text = _DETAILS_OPEN_RE.sub(_details_open, text)
    text = _DETAILS_CLOSE_RE.sub(" [/collapsed]\n", text)
    text = _LI_RE.sub("\n• ", text)
    text = _CELL_END_RE.sub(" | ", text)
    text = _BLOCK_OPEN_RE.sub("\n", text)
    text = _BLOCK_CLOSE_RE.sub("\n", text)
    return text


def compact_template(template: str) -> str:
    """A card template with script bodies left out.

    Scripts usually decide behaviour, not layout, and they can be long enough
    to push the markup that does decide layout out of the pack. A script that
    carries field references or HTML is the exception: it renders the card
    (some decks build the whole back by inserting a markup string), so it
    stays, or the model would judge a back it cannot see. Of any other long
    script the opening stays: it usually says what the script is for, and a
    card that picks which field to show often does the picking there.
    """

    def _omit(m: re.Match) -> str:
        body = m.group(2).strip()
        rest = len(body) - SCRIPT_OPENING_CHARS
        if len(body) <= 200 or rest <= 100 or _SCRIPT_RENDERS_RE.search(body):
            return m.group(0)
        opening = re.sub(r"\s+", " ", body[:SCRIPT_OPENING_CHARS]).strip()
        return (
            f"{m.group(1)} {opening} /* … {rest:,} more characters of script "
            f"omitted */ {m.group(3)}"
        )

    return collapse_repeats(
        _BLANK_RUN_RE.sub("\n", _SCRIPT_RE.sub(_omit, (template or "").strip()))
    )


#: How much of a long script's opening is kept in the pack.
SCRIPT_OPENING_CHARS = 600

_DIGIT_RUN_RE = re.compile(r"\d+")
#: A repeated block must carry at least this much text to be collapsed, so a
#: run of closing tags is left alone.
_REPEAT_MIN_CHARS = 40
#: Longest block, in lines, looked for when collapsing repeats.
_REPEAT_MAX_LINES = 40
_REPEAT_MIN_COUNT = 3


def collapse_repeats(text: str) -> str:
    """Runs of a block repeated with only its numbers changed, kept once.

    A template that lays out a numbered set of fields (s1 ... s11, Example1 ...
    Example5) repeats the same markup for each, and the copies can fill the
    whole share of the pack the template gets, so the model never sees what
    follows them. One copy and a line saying how many more there were tells it
    the same thing.
    """
    lines = text.split("\n")
    keys = [_DIGIT_RUN_RE.sub("#", line.strip()) for line in lines]
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        best = (0, 0)  # (repeats, block length)
        for size in range(1, _REPEAT_MAX_LINES + 1):
            if i + size * _REPEAT_MIN_COUNT > n:
                break
            block = keys[i:i + size]
            if sum(len(k) for k in block) < _REPEAT_MIN_CHARS:
                continue
            reps = 1
            while keys[i + reps * size:i + (reps + 1) * size] == block:
                reps += 1
            if reps >= _REPEAT_MIN_COUNT and reps * size > best[0] * best[1]:
                best = (reps, size)
        reps, size = best
        if not reps:
            out.append(lines[i])
            i += 1
            continue
        out.extend(lines[i:i + size])
        stripped = [line.strip() for line in lines]
        first = stripped[i:i + size]
        same = all(stripped[i + k * size:i + (k + 1) * size] == first for k in range(reps))
        what = "identical" if same else "the same except for the numbers in it"
        unit = "line" if size == 1 else f"{size}-line block"
        out.append(f"[… the {unit} above appears {reps - 1} more times in a row, {what}]")
        i += reps * size
    return "\n".join(out)


def truncate_middle(text: str, limit: int, head_share: float = 0.65) -> str:
    """Text cut to `limit` characters by dropping the middle, which is said.

    A template's opening and its end both decide what the card does: the
    markup comes first, and scripts that build the card usually come last.
    Cutting only the end, as `truncate` does, loses those scripts without a
    trace.
    """
    if len(text) <= limit:
        return text
    head = int(limit * head_share)
    tail = max(0, limit - head)
    dropped = len(text) - head - tail
    return (
        text[:head].rstrip()
        + f"\n[… {dropped:,} characters of this template not shown here …]\n"
        + text[len(text) - tail:].lstrip()
    )


_SCRIPT_SRC_RE = re.compile(r"<\s*script\b[^>]*\bsrc\s*=\s*[\"']?([^\"'\s>]+)", re.I)


def script_summary(template: str, media_names: Iterable[str] = ()) -> str:
    """One line on the scripts a template carries, or "" when it has none.

    Read before any of the template is left out of the pack, so the model
    knows a script is there even when its text is not, and knows that a
    script written into the template is part of the deck. Only a file the
    template loads by name can be missing, and only if the package lacks it.
    """
    template = template or ""
    bodies = [m.group(2) for m in _SCRIPT_RE.finditer(template)]
    inline = sum(len(b.strip()) for b in bodies)
    sources = _SCRIPT_SRC_RE.findall(template)
    if not inline and not sources:
        return ""
    parts = []
    if inline:
        parts.append(
            f"{inline:,} characters of script written into this template "
            f"({len([b for b in bodies if b.strip()])} block(s)); it is part of the "
            "deck and runs in Anki as it is, with no add-on"
        )
    media = set(media_names)
    for src in sources:
        local = "/" not in src and ":" not in src
        if not local:
            where = "from the internet, so it needs a connection"
        elif src in media:
            where = "from the deck's own media, which includes it"
        else:
            where = "from a media file this package does not include"
        parts.append(f"it loads {src} {where}")
    return "[scripts: " + "; ".join(parts) + "]"


def readable_field(raw: str) -> str:
    """Field text for a model to read.

    Plain like `strip_html`, except for the two kinds of markup that decide
    what the card actually asks: inline emphasis, which a deck uses to point
    at the word being tested, and cloze deletions, which say which part of the
    text is hidden on the front. Both are rendered as text so they survive
    into the evidence pack. Layout — line breaks, list items, table cells,
    collapsed sections — is kept the way Anki displays it; everything else is
    stripped as usual.
    """
    if not raw:
        return ""
    text = _render_layout(raw)
    for pattern in (EMPHASIS_TAG_RE, COLORED_SPAN_RE):
        # A marked word may sit inside a coloured span, or the other way
        # round, so run each until it stops matching rather than once.
        for _ in range(3):
            text, found = pattern.subn(_emphasis_marker, text)
            if not found:
                break
    text = _MARK_RUN_RE.sub(lambda m: m.group(0)[0], text)
    text = CLOZE_RE.sub(_cloze_marker, text)
    text = strip_html(text, keep_cloze_text=False)
    text = _TRAILING_PIPE_RE.sub("", text)
    return _BLANK_RUN_RE.sub("\n", text).strip()


#: Languages whose hyphen joins clitics onto words as grammar, not as part
#: of a word: Romanian s-a, m-am, n-am, într-o, scuzați-mă, dă-mi-l. wordfreq
#: splits every hyphen, so kept whole none of them would ever match the list
#: and every one would count as a new word. Split, the pieces are words the
#: learner meets everywhere else (see lexicon.HYPHEN_PIECES).
HYPHEN_SPLIT = {"ro"}


_KO_STATE: dict = {}


def korean_morphemes() -> bool:
    """Whether Korean can be split into morphemes the way wordfreq's Korean
    list is.

    The list holds 학교, 는, 를, 에 as separate entries, while a space-split
    deck holds 학교는 and 학교에: matched that way, about a third of a
    Korean deck's words are found on the list. Two splitters are used, in
    this order: Kiwi (`pip install kiwipiepy`), which installs on Windows,
    macOS and Linux alike, and MeCab through wordfreq (`wordfreq[mecab]`),
    which on Windows needs MeCab installed separately. On a Korean sentence
    deck Kiwi's pieces matched the list 87% of the time."""
    if "ok" not in _KO_STATE:
        _KO_STATE["ok"] = False
        try:
            from kiwipiepy import Kiwi  # type: ignore

            kiwi = Kiwi()
            kiwi.tokenize("학교에")
            _KO_STATE.update(ok=True, tool="Kiwi",
                             fn=lambda t: [x.form for x in kiwi.tokenize(t)])
        except Exception:
            try:
                from wordfreq import tokenize  # type: ignore

                tokenize("학교에", "ko")
                _KO_STATE.update(ok=True, tool="MeCab",
                                 fn=lambda t: tokenize(t, "ko"))
            except Exception:
                pass
    return _KO_STATE["ok"]


def korean_splitter() -> str:
    """"Kiwi" or "MeCab", whichever `korean_morphemes` found, else ""."""
    return _KO_STATE.get("tool", "") if korean_morphemes() else ""


#: Kiwi splits a closing consonant off as a morpheme of its own (할 -> 하 +
#: ᆯ). It is an ending, not a word, and the list never holds one.
_JAMO_ONLY_RE = re.compile(r"[ᄀ-ᇿ㄰-㆏]+")


def _ko_tokenize(text: str) -> list[str]:
    return [w for w in _KO_STATE["fn"](text) if not _JAMO_ONLY_RE.fullmatch(w)]


# -- Chinese and Japanese word splitting -----------------------------------
#
# The curve and the frequency comparison both count these words. Characters
# are only the fallback when no splitter is installed: counted that way, a new
# word built from familiar characters looks like nothing new, and most kana
# are familiar after a few cards.

#: Anki's furigana: "食[た]べる", and per kanji " 勉[べん] 強[きょう]". The space
#: only marks where the reading starts and is never rendered, so it goes too;
#: left in, it would cut 勉強 into two words.
_FURIGANA_RE = re.compile(r"[ \t]*([^\s\[\]]+)\[[^\]\n]*\]")
_SPLITTERS: dict = {}
#: Past this rank wordfreq's Chinese dictionary holds whole phrases: 努力学习,
#: 太热, 喝啤酒. Taken as one token they hide the common words inside them.
CHINESE_PHRASE_RANK = 20_000


def _chinese_parts(word: str, rank: dict[str, int]) -> list[str]:
    """`word`, or the words it is made of when it ranks past
    CHINESE_PHRASE_RANK or is off the list and every piece is on it. Pieces
    are taken longest first from the left."""
    if len(word) < 2 or rank.get(word, len(rank) + 1) <= CHINESE_PHRASE_RANK:
        return [word]
    parts: list[str] = []
    i = 0
    while i < len(word):
        for j in range(len(word), i, -1):
            piece = word[i:j]
            if piece != word and piece in rank:
                parts.append(piece)
                i = j
                break
        else:
            return [word]
    return parts


def _load_splitter(lang: str | None) -> dict:
    if lang not in _SPLITTERS:
        state: dict = {}
        try:
            if lang == "zh":
                import logging

                import jieba  # type: ignore
                from wordfreq import lossy_tokenize, top_n_list  # type: ignore

                jieba.setLogLevel(logging.ERROR)
                lossy_tokenize("学校", "zh")
                rank = {w: i for i, w in enumerate(top_n_list("zh", 50_000), start=1)}
                # wordfreq's own route: jieba on wordfreq's dictionary, and
                # Traditional read as Simplified, as the list is stored.
                state = {
                    "tool": "jieba",
                    "fn": lambda t: [
                        (part, part, "")
                        for w in lossy_tokenize(t, "zh")
                        for part in _chinese_parts(w, rank)
                    ],
                }
            elif lang == "ja":
                from janome.tokenizer import Tokenizer  # type: ignore

                tokenizer = Tokenizer()

                def japanese(text: str) -> list[tuple[str, str, str]]:
                    text = unicodedata.normalize("NFKC", _FURIGANA_RE.sub(r"\1", text))
                    return [
                        (
                            t.surface,
                            t.surface if t.base_form == "*" else t.base_form,
                            "" if t.reading == "*" else t.reading,
                        )
                        for line in text.split("\n")
                        for t in tokenizer.tokenize(line)
                        if not t.part_of_speech.startswith("記号")
                        # One character is left in: 姫 is tagged as a name.
                        and not (
                            t.part_of_speech.startswith("名詞,固有名詞,人名")
                            and len(t.surface) >= 2
                        )
                    ]

                state = {"tool": "Janome", "fn": japanese, "raw": tokenizer}
        except Exception:
            state = {}
        _SPLITTERS[lang] = state
    return _SPLITTERS[lang]


def cjk_splitter(lang: str | None) -> str:
    """"jieba" or "Janome" when `lang` can be split into words here, else ""."""
    return _load_splitter(lang).get("tool", "")


@lru_cache(maxsize=200_000)
def _analyzed(text: str, lang: str | None) -> tuple[tuple[str, str, str], ...]:
    fn = _load_splitter(lang).get("fn")
    if fn is None or not text:
        return ()
    return tuple(t for t in fn(text) if any(is_cjk_char(c) for c in t[0]))


def segment(text: str, lang: str | None) -> tuple[tuple[str, str], ...]:
    """(spelling, dictionary form) of each Chinese or Japanese word in `text`.

    Anything without a Chinese character or kana is left out: the English of
    a mixed field and pinyin are not vocabulary this comparison can use. The
    dictionary form is read in context, which is the only way to tell that
    the 見 of 見ました is 見る. Japanese personal names are left out too.
    """
    return tuple((s, b) for s, b, _ in _analyzed(text, lang))


_TO_HIRAGANA = str.maketrans({chr(c): chr(c - 0x60) for c in range(0x30A1, 0x30F7)})


def kana_spellings(text: str, lang: str | None) -> set[str]:
    """The kana spelling of each word `text` writes with kanji: 分かる also
    teaches the list's わかる. One-kana readings are left out, since 手 and
    the particle て are not the same word."""
    return {
        kana
        for surface, _, reading in _analyzed(text, lang)
        if any(0x3400 <= ord(c) <= 0x9FFF for c in surface)
        and len(kana := reading.translate(_TO_HIRAGANA)) >= 2
    }


#: Tagged as a noun alone, but the everyday conditional particle.
_JAPANESE_REAL_SINGLES = {"ば"}


def japanese_fragment(word: str) -> bool:
    """A single kana on the list that is a splitting leftover, not a word: ー,
    ノ, ら, the dakuten mark. Particles and auxiliaries stay, as do verb
    pieces such as し, which fold into their verbs."""
    if len(word) != 1 or not 0x3040 <= ord(word) <= 0x30FF or word in _JAPANESE_REAL_SINGLES:
        return False
    if ord(word) >= 0x30A0:  # katakana and its marks
        return True
    raw = _load_splitter("ja").get("raw")
    tokens = list(raw.tokenize(word)) if raw is not None else []
    return bool(tokens) and tokens[0].part_of_speech.split(",")[0] in (
        "名詞",
        "記号",
        "その他",
        "形容詞",
    )


def japanese_base(word: str) -> str:
    """The dictionary form of a word on its own, for the frequency list: 守ら
    is 守る. A fragment that doesn't read as one word stays as it is."""
    raw = _load_splitter("ja").get("raw")
    if raw is None:
        return word
    tokens = list(raw.tokenize(word))
    if len(tokens) != 1 or tokens[0].base_form == "*":
        return word
    return tokens[0].base_form


def words(text: str, lang: str | None = None) -> list[str]:
    """Lowercased word tokens.

    Space-separated scripts are tokenized on word characters. Text that is
    mostly CJK is tokenized per character, which is the closest cheap analogue
    to a word for measuring how much new material a card introduces. `lang`
    is the deck's ISO code; Arabic-script text is prepared first (`prepare`).
    """
    if not text:
        return []
    text = prepare(text, lang)
    cjk = sum(1 for ch in text if is_cjk_char(ch))
    letters = sum(1 for ch in text if ch.isalpha())
    if letters and cjk / letters > 0.5:
        return [ch for ch in text if is_cjk_char(ch)]
    if lang == "ko" and korean_morphemes():
        return [w for w in _ko_tokenize(text) if WORD_RE.fullmatch(w)]
    toks = [w.lower() for w in WORD_RE.findall(text)]
    if lang in HYPHEN_SPLIT:
        toks = [p for t in toks for p in t.split("-") if p]
    if lang == "el":
        toks = [_greek_single_accent(t) for t in toks]
    return toks


def _greek_single_accent(word: str) -> str:
    """Greek puts a second accent on a word before an enclitic: "τα
    μαθήματά μου". The word itself is "μαθήματα"; keep its first accent."""
    nfd = unicodedata.normalize("NFD", word)
    if nfd.count("́") < 2:
        return word
    i = nfd.rindex("́")
    return unicodedata.normalize("NFC", nfd[:i] + nfd[i + 1:])


def sentence_count(text: str) -> int:
    parts = [p for p in SENT_SPLIT_RE.split(text or "") if p.strip()]
    return max(1, len(parts)) if text.strip() else 0


def script_profile(text: str) -> dict[str, int]:
    """Count letters by Unicode script family, to tell languages apart."""
    counts: dict[str, int] = {}
    for ch in text or "":
        if not ch.isalpha():
            continue
        try:
            name = unicodedata.name(ch)
        except ValueError:
            continue
        family = name.split(" ")[0]
        counts[family] = counts.get(family, 0) + 1
    return counts


def field_refs(template: str) -> list[str]:
    """Field names referenced by a card template, in order of appearance."""
    out: list[str] = []
    for ref in FIELD_REF_RE.findall(template or ""):
        name = ref.strip().split(":")[-1].strip()
        if name and name not in out and not name.startswith(("#", "^", "/")):
            out.append(name)
    return out


def shown_fields(template: str) -> list[str]:
    """Field names the front or back of a card actually displays.

    Conditional wrappers and Anki's own specials are left out, so this answers
    "what does the learner see", which is what tells a production card from a
    recognition one.
    """
    specials = {"FrontSide", "Tags", "Type", "Deck", "Subdeck", "Card", "CardFlag"}
    out: list[str] = []
    for ref in SHOWN_REF_RE.findall(template or ""):
        name = ref.strip()
        if name.lower().startswith(TYPE_PREFIX):
            name = name[len(TYPE_PREFIX):]
        # Strip any remaining filters: {{furigana:text:Field}} -> Field
        name = name.split(":")[-1].strip()
        if name and name not in out and name not in specials:
            out.append(name)
    return out


_TABLE_RE = re.compile(r"(?is)<table\b.*?</table\s*>")
_ROW_RE = re.compile(r"(?is)<tr\b[^>]*>(.*?)</tr\s*>")
_CELL_RE = re.compile(r"(?is)<t[dh]\b[^>]*>(.*?)</t[dh]\s*>")


def has_paradigm_table(markup: str) -> bool:
    """Whether the markup holds a table that reads like a conjugation or
    declension table: at least three rows of two or more short entries side
    by side ("eu | sunt", "{{VC_1stS}} | {{VC_1stP}}"). A table used only for
    layout, such as a dictionary entry with an icon cell and a long
    definition, does not count."""
    for table in _TABLE_RE.findall(markup or ""):
        rows = 0
        for row in _ROW_RE.findall(table):
            cells = [" ".join(html.unescape(re.sub(r"<[^>]+>", " ", c)).split())
                     for c in _CELL_RE.findall(row)]
            filled = [c for c in cells if c]
            if len(filled) >= 2 and all(len(c.split()) <= 4 for c in filled):
                rows += 1
        if rows >= 3:
            return True
    return False


def typed_fields(template: str) -> list[str]:
    """Fields a template asks the learner to type: {{type:Field}}."""
    out: list[str] = []
    for ref in SHOWN_REF_RE.findall(template or ""):
        name = ref.strip()
        if name.lower().startswith(TYPE_PREFIX):
            name = name[len(TYPE_PREFIX):].split(":")[-1].strip()
            if name and name not in out:
                out.append(name)
    return out


def cloze_fields(template: str) -> list[str]:
    """Field names a template renders as cloze deletions ({{cloze:Text}})."""
    out: list[str] = []
    for ref in SHOWN_REF_RE.findall(template or ""):
        parts = [p.strip() for p in ref.split(":")]
        if len(parts) > 1 and "cloze" in (p.lower() for p in parts[:-1]):
            if parts[-1] not in out:
                out.append(parts[-1])
    return out


def truncate(text: str, limit: int, marker: str = " …") -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(marker))].rstrip() + marker
