"""Visual styling helpers and Telegram Premium custom emoji mapping for RestBot."""

from __future__ import annotations

import re

# Mapping: standard Unicode emoji -> Telegram custom_emoji_id
PREMIUM_EMOJI_MAP: dict[str, str] = {
    "🌴": "5449372007432985754",
    "✅": "5298780919207844086",
    "❌": "5210952531676504517",
    "⚠️": "5463139580934892960",
    "⚠": "5463139580934892960",
    "🚫": "5017546864392668003",
    "🎉": "5372899977288754102",
    "🗑": "5445267414562389170",
    "🗑️": "5445267414562389170",
    "🤔": "5350705145376156068",
    "⏱": "5382194935057372936",
    "⏱️": "5382194935057372936",
    "⏳": "5451732530048802485",
    "⏰": "5413704112220949842",
    "🔔": "5242628160297641831",
    "📅": "5413879192267805083",
    "♾": "5224381726180028000",
    "♾️": "5224381726180028000",
    "☀️": "5402477260982731644",
    "☀": "5402477260982731644",
    "🌍": "5399898266265475100",
    "📋": "5197269100878907942",
    "📜": "5427326683331991317",
    "📝": "5334882760735598374",
    "✏️": "5395444784611480792",
    "✏": "5395444784611480792",
    "📩": "5253742260054409879",
    "👤": "5373012449597335010",
    "🛡": "5251203410396458957",
    "🛡️": "5251203410396458957",
    "⚙️": "5341715473882955310",
    "⚙": "5341715473882955310",
    "🔄": "5264727218734524899",
    "🚶": "5235693192568905268",
    "💬": "5386691718571646404",
    "🧹": "5280603307646149925",
    "💡": "5422439311196834318",
    "📌": "5397782960512444700",
    "🏓": "5269563867305879894",
    "💾": "5462956611033117422",
    "😺": "5370996619581856274",
    "😸": "5370679174254041760",
    "😿": "5386666691797195065",
}

# Longest keys first so sequences with FE0F match before base codepoint.
_EMOJI_PATTERN = re.compile(
    "|".join(re.escape(k) for k in sorted(PREMIUM_EMOJI_MAP.keys(), key=len, reverse=True))
)
_TAG_SPLIT_RE = re.compile(r"(<[^>]+>)")


def stylize(html_text: str) -> str:
    """Replace mapped standard emojis with Telegram <tg-emoji> tags outside HTML tags."""
    if not html_text:
        return html_text

    parts = _TAG_SPLIT_RE.split(html_text)
    in_pre_or_code = 0
    in_tg_emoji = 0

    for idx, part in enumerate(parts):
        if not part:
            continue
        if part.startswith("<") and part.endswith(">"):
            lower = part.lower()
            if lower.startswith("<pre") or lower.startswith("<code"):
                in_pre_or_code += 1
            elif lower.startswith("</pre") or lower.startswith("</code"):
                in_pre_or_code = max(0, in_pre_or_code - 1)
            elif lower.startswith("<tg-emoji"):
                in_tg_emoji += 1
            elif lower.startswith("</tg-emoji"):
                in_tg_emoji = max(0, in_tg_emoji - 1)
            continue

        if in_pre_or_code > 0 or in_tg_emoji > 0:
            continue

        parts[idx] = _EMOJI_PATTERN.sub(
            lambda m: f'<tg-emoji emoji-id="{PREMIUM_EMOJI_MAP[m.group(0)]}">{m.group(0)}</tg-emoji>',
            part,
        )

    return "".join(parts)
