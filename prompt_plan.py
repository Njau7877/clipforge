"""Turn a plain-English edit request (typed or spoken) into clip settings.

No AI service is needed. ClipForge reads the words and maps them to the
settings it already has.
"""
import re

NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
}

ASPECT_LABELS = {
    "9:16": "9:16 vertical",
    "1:1": "1:1 square",
    "4:5": "4:5 portrait",
    "16:9": "16:9 landscape",
}

COLORS = {
    "red": "#ef4444", "blue": "#3b82f6", "green": "#22c55e",
    "yellow": "#eab308", "purple": "#a855f7", "pink": "#ec4899",
    "orange": "#f97316", "cyan": "#22d3ee", "teal": "#14b8a6",
    "gold": "#f59e0b", "white": "#ffffff",
}

# Words that do not describe a topic on their own.
STOP = {
    "the", "a", "an", "and", "or", "with", "for", "that", "this", "of",
    "to", "in", "on", "about", "into", "from", "it", "its", "my", "me",
    "parts", "part", "clips", "clip", "moments", "moment", "stuff",
    "things", "videos", "video", "please", "make", "find", "focus",
    "only", "best", "top", "ones", "one", "where", "when", "he", "she",
    "they", "talks", "talk", "talking", "mentions", "mentioning", "says",
    "saying", "is", "are", "was", "were", "be", "really", "very",
    "seconds", "second", "secs", "sec", "minutes", "minute", "mins",
    "tiktok", "reels", "shorts", "youtube", "vertical", "square",
    "landscape", "portrait", "captions", "caption", "subtitles",
    "silence", "noise", "audio", "sound", "blue", "red", "green",
    "yellow", "purple", "pink", "orange", "cyan", "teal", "gold",
    "white", "color", "colour", "big", "large", "bold", "huge",
    "giant", "quick", "short", "shorter", "long", "longer", "medium",
    "nice", "good", "look", "looking", "pauses", "pause", "cuts",
    "normalize", "normalized", "tracking", "remove",
}

TOPICS = [
    ("funny", r"\b(?:funny|funniest|humou?r|comedy|jokes?|hilarious)\b",
     ["funny", "laugh", "joke", "hilarious", "humor", "lol"]),
    ("money", r"\b(?:money|profit\w*|income|cash|earn\w*|business|sales|wealth|rich)\b",
     ["money", "profit", "income", "cash", "earn", "business", "sales", "wealth"]),
    ("tips", r"\b(?:tips?|advice|how[- ]to|lessons?|secrets?|hacks?|steps?)\b",
     ["tip", "tips", "advice", "how to", "secret", "hack", "step", "steps"]),
    ("story", r"\b(?:story|stories|experience|storytime)\b",
     ["story", "stories", "happened", "once", "experience", "remember"]),
    ("motivation", r"\b(?:motivat\w*|inspir\w*|mindset|success)\b",
     ["mindset", "success", "believe", "dream", "goal", "motivation"]),
]


def _to_int(tok):
    tok = tok.lower()
    if tok.isdigit():
        return int(tok)
    return NUMBER_WORDS.get(tok)


def _color_name(text):
    for name, hx in COLORS.items():
        if re.search(r"\b" + name + r"\b", text):
            return hx
    return None


def _parse_count(text):
    nums = r"\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
    pat = (r"\b(" + nums + r")\b((?:\s+[\w-]+){0,3})\s+"
           r"(?:clips?|videos?|moments?|cuts?|shorts?)\b")
    for m in re.finditer(pat, text):
        gap = m.group(2) or ""
        if re.search(r"\b(?:secs?|seconds?|mins?|minutes?)\b", gap):
            continue
        val = _to_int(m.group(1))
        if val and 1 <= val <= 20:
            return val
    if re.search(r"\ba couple(?: of)?\b(?:\s+[\w-]+){0,2}\s+(?:clips?|videos?|moments?)\b", text):
        return 2
    return None


def _parse_focus(text):
    words = []
    labels = []
    for label, pat, keys in TOPICS:
        if re.search(pat, text):
            labels.append(label)
            words.extend(keys)
    for m in re.finditer(
            r"\b(?:about|regarding|talking about|mentioning|mentions|"
            r"focus(?:ing)? on)\s+([a-z0-9' -]{2,60})", text):
        chunk = re.split(r"[.,;!?]", m.group(1))[0]
        toks = [w for w in re.findall(r"[a-z0-9']+", chunk)
                if len(w) >= 3 and w not in STOP][:4]
        words.extend(toks)
    words = list(dict.fromkeys(words))
    if not words:
        return "", None
    label = " + ".join(labels) if labels else words[0]
    return " ".join(words), label


def parse_prompt(prompt):
    """Return a dict with only the settings the request asks for."""
    raw = (prompt or "").strip()
    p = raw.lower()
    out = {}
    if not p:
        return out

    # Aspect ratio. A later explicit clue wins (for example "square").
    if re.search(r"\b(?:tiktok|reels?|youtube shorts?|vertical|phone|9\s*[:x]\s*16)\b", p):
        out["aspect"] = "9:16"
    if re.search(r"\b(?:square|1\s*[:x]\s*1)\b", p):
        out["aspect"] = "1:1"
    if re.search(r"\b(?:4\s*[:x]\s*5|portrait)\b", p):
        out["aspect"] = "4:5"
    if re.search(r"\b(?:landscape|horizontal|widescreen|16\s*[:x]\s*9)\b", p):
        out["aspect"] = "16:9"
    posting_word = re.search(r"\b(?:post|publish|upload|share)\w*\b", p)
    if (re.search(r"\byoutube\b", p) and not re.search(r"\bshorts?\b", p)
            and "aspect" not in out and not posting_word):
        out["aspect"] = "16:9"

    # Length in seconds, or a size word.
    m = re.search(r"\b(\d{1,3})\s*(?:-|\s)?(?:sec(?:ond)?s?|s)\b", p)
    if m and 5 <= int(m.group(1)) <= 180:
        out["duration"] = int(m.group(1))
    if "duration" not in out:
        if re.search(r"\b(?:very short|shorter|short|quick|snappy|fast[- ]paced|bite[- ]sized)\b", p):
            out["duration"] = 20
        elif re.search(r"\blong(?:er)?\b", p):
            out["duration"] = 60
        elif re.search(r"\bmedium\b", p):
            out["duration"] = 30

    # Number of clips.
    n = _parse_count(p)
    if n:
        out["count"] = n

    # Captions.
    if re.search(r"\b(?:no|without|skip(?: the)?|hide|remove(?: the)?)\s+"
                 r"(?:captions?|subtitles?|captions? text|on[- ]screen text)\b", p):
        out["captions"] = False
    elif re.search(r"\b(?:captions?|subtitles?|on[- ]screen text)\b", p):
        out["captions"] = True
    if re.search(r"\b(?:big|large|bold|huge|giant|bolder|bigger|larger)\s+"
                 r"(?:captions?|subtitles?|text|words?)\b", p) or re.search(r"\bbig words\b", p):
        out["caption_size"] = "big"
        out.setdefault("captions", True)

    # Caption position: top, middle or bottom.
    pos_m = re.search(
        r"\b(top|middle|center|centre|bottom)[- ]?(?:aligned\s+)?(?:captions?|subtitles?|text)\b", p)
    if not pos_m:
        pos_m = re.search(
            r"\b(?:captions?|subtitles?|text)\b[^.,;!?]{0,25}?\b(?:at|on|in|to)\s+"
            r"(?:the\s+)?(top|middle|center|centre|bottom)\b", p)
    if pos_m:
        pos = pos_m.group(1).lower()
        out["caption_pos"] = "middle" if pos in ("middle", "center", "centre") else pos

    # Silence removal.
    if re.search(r"\b(?:keep|leave|include)\s+(?:the\s+)?(?:pauses?|silence|gaps?|breaks?)\b"
                 r"|\bnatural pauses?\b|\b(?:no|without) silence removal\b"
                 r"|\bdon'?t (?:cut|remove) (?:the )?(?:pauses?|silence)\b", p):
        out["remove_silence"] = False
    elif re.search(r"\b(?:remove|cut|strip|delete|kill|trim)\s+(?:the\s+)?"
                   r"(?:silence|pauses?|dead air|gaps?|empty parts?)\b"
                   r"|\bno (?:pauses?|dead air|gaps?|silence)\b|\bjump[- ]?cuts?\b"
                   r"|\btight(?:er)?\b", p):
        out["remove_silence"] = True

    # Audio normalization.
    if re.search(r"\b(?:no|without|skip)\s+(?:audio\s+)?(?:normaliz\w*|loudness)\b"
                 r"|\bkeep\s+(?:the\s+)?audio\s+(?:as is|unchanged|the same)\b"
                 r"|\bdon'?t touch (?:the )?audio\b", p):
        out["normalize"] = False
    elif re.search(r"\b(?:normalize|normalise|loudnorm|louder|clean(?: up)? (?:the )?audio"
                   r"|fix (?:the )?audio|boost (?:the )?(?:audio|volume|sound)"
                   r"|balance (?:the )?audio)\b", p):
        out["normalize"] = True

    # Face tracking / dynamic reframe.
    if re.search(r"\b(?:no|without|disable)\s+(?:face tracking|dynamic reframe|auto[- ]?crop|tracking)\b"
                 r"|\bstatic (?:crop|frame|center)\b|\bcent(?:er|re)[- ]crop\b"
                 r"|\bdon'?t track\b", p):
        out["dynamic"] = False
    elif re.search(r"\b(?:face tracking|track(?:ing)? (?:the |my |his |her )?"
                   r"(?:face|speaker|subject)|follow(?:ing)? (?:the |my |his |her )?"
                   r"(?:face|speaker|subject)|dynamic reframe|auto[- ]?crop)\b", p):
        out["dynamic"] = True

    # Background fill: crop to the subject, or blur-pad the whole frame.
    if re.search(r"\b(?:no|without|skip)\s+(?:the\s+)?blur\w*\b"
                 r"|\b(?:sharp|full[- ]?screen|tight)\s+crop\b", p):
        out["fill"] = "crop"
    elif re.search(r"\bblur(?:red|ry)?\s+(?:background|bg|fill|pads?|sides?|bars?|edges?)\b"
                   r"|\bblur (?:the )?(?:background|it)\b"
                   r"|\bpad(?:ded)? (?:with )?(?:a )?blur\w*\b"
                   r"|\bfit (?:the )?(?:whole|full) (?:frame|video|picture|image)\b"
                   r"|\b(?:keep|show) (?:the )?(?:whole|full) (?:frame|video|picture)\b", p):
        out["fill"] = "blur"

    # Output quality.
    if re.search(r"\b(?:1080p?|full[- ]?hd|fhd|high[- ]?(?:quality|resolution|res)"
                 r"|highest quality|sharper)\b", p):
        out["quality"] = "1080"
    elif re.search(r"\b(?:720p?|standard (?:quality|resolution|res)|low(?:er)? quality"
                   r"|small(?:er)? file)\b", p):
        out["quality"] = "720"

    # Context / setup before the payoff.
    if re.search(r"\b(?:no|skip(?: the)?|without(?: the)?|cut(?: the)?)\s+"
                 r"(?:intro|context|setup)\b"
                 r"|\bstart (?:at|from|with) (?:the )?(?:point|punchline|best part|main part)\b"
                 r"|\bcut to the chase\b", p):
        out["include_context"] = False
    elif re.search(r"\b(?:include|add|keep|use)\s+(?:the\s+)?(?:context|setup|intro)\b"
                   r"|\bcontext before\b|\bsetup before\b", p):
        out["include_context"] = True

    # Brand color.
    m = re.search(r"#([0-9a-fA-F]{6})\b", raw)
    if m:
        out["brand_color"] = "#" + m.group(1).lower()
    else:
        hx = _color_name(p)
        if hx:
            out["brand_color"] = hx

    # Title.
    m = re.search(r"\btitle(?:d)?\s*(?:is|:)?\s*[\"'\u201c]([^\"'\u201d]{2,70})[\"'\u201d]", raw, re.I)
    if not m:
        m = re.search(r"\btitle(?:d)?\s*(?:is|:)\s*([^.,;]{2,70})", raw, re.I)
    if m:
        out["title"] = m.group(1).strip()

    # Auto-post to connected platforms.
    targets = []
    for key, pat in (("tiktok", r"\btiktok\b"),
                     ("youtube", r"\byoutube\b"),
                     ("instagram", r"\binstagram\b|\binsta\b|\breels?\b"),
                     ("facebook", r"\bfacebook\b|\bfb\b")):
        if re.search(pat, p):
            targets.append(key)
    if re.search(r"\b(?:no|don'?t|do not|skip|without)\s+(?:the\s+)?(?:auto[- ]?)?"
                 r"(?:post(?:ing)?|publish(?:ing)?)\b", p):
        out["autopost"] = False
    elif re.search(r"\b(?:auto[- ]?post\w*|autopost\w*|auto[- ]?publish\w*"
                   r"|post automatically|publish automatically)\b", p):
        out["autopost"] = True
    elif re.search(r"\b(?:post|publish|share)\s+(?:it |them |the clips? |clips? |this |the videos? |videos? )?"
                   r"(?:automatically\s+)?(?:to|on)\s+(?:my\s+)?(?:tiktok|youtube|instagram|insta|reels?"
                   r"|facebook|fb|connected|all)\b", p):
        out["autopost"] = True
    if out.get("autopost"):
        out["post_targets"] = targets or ["all"]

    # Zoom effects.
    if re.search(r"\bno zoom\b|\bwithout zoom\b|\bstatic (?:frame|shot)\b", p):
        out["zoom"] = "none"
    elif re.search(r"\bpulse zoom\b|\bzoom pulses?\b", p):
        out["zoom"] = "pulse"
    elif re.search(r"\bzoom(?:s|ed|ing)?\b|\bhook zoom\b|\bzoom in\b", p):
        out["zoom"] = "hook"

    # Motion graphics (lower third, progress bar, animated titles).
    if re.search(r"\bno motion\b|\bwithout motion\b|\bno (?:lower third|progress bar|animated)\b", p):
        out["motion"] = False
    elif re.search(r"\bmotion graphics?\b|\blower third\b|\bprogress bar\b|\banimated titles?\b", p):
        out["motion"] = True

    # Caption style.
    if re.search(r"\bmeme (?:captions?|style)\b|\bcaptions? (?:in )?meme (?:style)?\b", p):
        out["meme_style"] = True
        out["caption_style"] = "meme"
    elif re.search(r"\bneon captions?\b", p):
        out["caption_style"] = "neon"
    elif re.search(r"\bminimal captions?\b", p):
        out["caption_style"] = "minimal"

    # Transitions.
    if re.search(r"\bno transitions?\b|\bwithout transitions?\b", p):
        out["transition"] = "none"
    elif re.search(r"\btransitions?\b|\bfade(?:s| in| out)?\b", p):
        out["transition"] = "fade"

    # Color grading.
    if re.search(r"\bno color (?:grade|grading)\b|\bneutral (?:color|colours?)\b", p):
        out["color_grade"] = "none"
    elif re.search(r"\bcinematic\b", p):
        out["color_grade"] = "cinematic"
    elif re.search(r"\bwarm (?:color|tone|grade)?\b|\bwarmth\b", p):
        out["color_grade"] = "warm"
    elif re.search(r"\bvibrant\b|\bcolorful\b|\bpunchy\b|\bsaturated\b", p):
        out["color_grade"] = "vibrant"

    # Viral sound effects.
    if re.search(r"\bno sound (?:effect|fx)\b|\bwithout (?:sound|sfx)\b", p):
        out["sound_effect"] = "none"
    elif re.search(r"\blaugh(?:ter)?\b|\blol\b|\bgiggle\b", p):
        out["sound_effect"] = "laugh"
    elif re.search(r"\bapplause\b|\bclap(?:ping)?\b", p):
        out["sound_effect"] = "applause"
    elif re.search(r"\bwhoosh\b", p):
        out["sound_effect"] = "whoosh"
    elif re.search(r"\bpop\b", p):
        out["sound_effect"] = "pop"
    elif re.search(r"\bding\b", p):
        out["sound_effect"] = "ding"
    elif re.search(r"\bimpact\b", p):
        out["sound_effect"] = "impact"


    # Viral visual effects.
    if re.search(r"\bno (?:shake|flash|visual effect|fx)\b", p):
        out["visual_effect"] = "none"
    elif re.search(r"\bshake\b|\bshaky\b", p):
        out["visual_effect"] = "shake"
    elif re.search(r"\bflash\b", p):
        out["visual_effect"] = "flash"

    # Topic focus ("funny parts", "about pricing").
    focus, label = _parse_focus(p)
    if focus:
        out["focus"] = focus
        out["focus_label"] = label

    return out


def describe(settings):
    """Return short human-readable chips for a settings dict."""
    items = []
    if "count" in settings:
        n = settings["count"]
        items.append(f"{n} clip" + ("" if n == 1 else "s"))
    if "duration" in settings:
        items.append(f"{settings['duration']}s each")
    if "aspect" in settings:
        items.append(ASPECT_LABELS.get(settings["aspect"], str(settings["aspect"])))
    if "captions" in settings:
        items.append("captions on" if settings["captions"] else "captions off")
    if settings.get("caption_size") == "big":
        items.append("big captions")
    if "remove_silence" in settings:
        items.append("remove silence" if settings["remove_silence"] else "keep pauses")
    if "dynamic" in settings:
        items.append("face tracking" if settings["dynamic"] else "center crop")
    if "normalize" in settings:
        items.append("audio normalized" if settings["normalize"] else "audio as is")
    if "include_context" in settings:
        items.append("include setup" if settings["include_context"] else "skip setup")
    if settings.get("fill") == "blur":
        items.append("blur background")
    if str(settings.get("quality")) == "1080":
        items.append("1080p")
    if settings.get("caption_pos") in ("top", "middle"):
        items.append("captions " + settings["caption_pos"])
    if settings.get("autopost"):
        names = [n for n in settings.get("post_targets", []) if n != "all"]
        items.append("auto-post: " + (", ".join(names) if names else "all connected"))
    if settings.get("zoom") and settings.get("zoom") != "none":
        items.append("zoom: " + str(settings["zoom"]))
    if settings.get("motion"):
        items.append("motion graphics")
    if settings.get("caption_style") and settings.get("caption_style") != "default":
        items.append(settings["caption_style"] + " captions")
    if settings.get("meme_style"):
        items.append("meme style")
    if settings.get("transition") and settings.get("transition") != "none":
        items.append("fade transitions")
    if settings.get("color_grade") and settings.get("color_grade") != "none":
        items.append(settings["color_grade"] + " grade")
    if settings.get("sound_effect") and settings.get("sound_effect") != "none":
        items.append("sfx: " + str(settings["sound_effect"]))
    if settings.get("visual_effect") and settings.get("visual_effect") != "none":
        items.append("fx: " + str(settings["visual_effect"]))
    if settings.get("focus"):
        items.append("focus: " + str(settings.get("focus_label") or settings["focus"]))
    if settings.get("title"):
        items.append("title: " + str(settings["title"]))
    if settings.get("brand_color"):
        items.append("color " + str(settings["brand_color"]))
    return items
