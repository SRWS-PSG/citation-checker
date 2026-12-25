"""Decode common LaTeX notation in bibliographic fields."""

import html
import re
import unicodedata

_ACCENTS = {
    "'": "\u0301", '"': "\u0308", "v": "\u030c", "c": "\u0327", "k": "\u0328",
    "H": "\u030b", "u": "\u0306", "r": "\u030a", "=": "\u0304", ".": "\u0307",
    "~": "\u0303", "\x60": "\u0300", "^": "\u0302",
}
_LETTERS = dict(zip(
    "ss o O l L ae AE oe OE aa AA i j dh th DH TH".split(),
    "ßøØłŁæÆœŒåÅıȷðþÐÞ",
))
_LETTERS.update(zip(
    ("alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron "
     "pi rho sigma tau upsilon phi chi psi omega Gamma Delta Theta Lambda Xi Pi Sigma "
     "Upsilon Phi Psi Omega varepsilon varphi vartheta").split(),
    "αβγδεζηθικλμνξοπρστυφχψωΓΔΘΛΞΠΣΥΦΨΩϵϕϑ",
))
_LETTERS.update({
    "textendash": "-", "textemdash": "-", "times": "×", "pm": "±", "textquoteright": "’",
})
_TOKEN = re.compile(
    r"""\\(?P<accent>['"=.~\x60^]|[vckHur](?![a-zA-Z]))\s*"""
    r"(?:\{(?P<braced>\\[ij]|[a-zA-Z])\}|(?P<bare>\\[ij](?![a-zA-Z])|[a-zA-Z]))"
    r"|\\(?P<space>[,;: ])|\\[-/]"
    r"|\\(?P<literal>[&%_#{}$])|\\(?P<word>[A-Za-z]+)(?:\{\}|\s)?|[{}$~]"
)


def _replace(match: re.Match[str]) -> str:
    if accent := match["accent"]:
        base = match["braced"] or match["bare"]
        return base.lstrip("\\") + _ACCENTS[accent]
    if match["word"]:
        return _LETTERS.get(match["word"], "")
    return match["literal"] or (" " if match["space"] or match[0] == "~" else "")


def latex_to_text(value: str | None) -> str:
    """Keep textual content while removing groups and formatting commands."""
    text = _TOKEN.sub(_replace, value or "")
    text = re.sub("-{2,3}", "-", text).replace("\x60\x60", '"').replace("''", '"')
    return unicodedata.normalize("NFC", " ".join(html.unescape(text).split()))
