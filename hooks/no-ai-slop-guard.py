#!/usr/bin/env python3
"""no-ai-slop PreToolUse guard.

Reads a PreToolUse hook payload on stdin. If the tool is a guarded output
surface (Notion / Slack / Gmail / Artifact / prose .md file / prose string
literals in a source file) and the content
about to be posted contains a deterministic AI-slop violation, the tool call
is DENIED with every violation in the reason, so the assistant rewrites the
draft clean and re-calls before anything is published. Clean content passes
silently.

The deny is the deterministic gate. The reason instructs a full
no-ai-slop rewrite (phrase + structural), so structural slop is caught in the
same pass on every guarded surface — not only exact-phrase hits.

Data files (edit these, not the code):
  slop-phrases.txt                         shipped auto-block phrases
  .no-ai-slop-phrases.txt                  project auto-block phrases
  ~/.claude/no-ai-slop-phrases.local.txt   personal auto-block phrases
  prose-path-denylist.txt                  path patterns the .md guard skips
"""
import datetime
import fnmatch
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PHRASES_FILE = os.path.join(HERE, "slop-phrases.txt")
DENYLIST_FILE = os.path.join(HERE, "prose-path-denylist.txt")
BASELINE_FILE = os.path.join(HERE, "signs-refresh-baseline.txt")
PROJECT_PHRASES_FILE = ".no-ai-slop-phrases.txt"
PERSONAL_PHRASES_FILE = "~/.claude/no-ai-slop-phrases.local.txt"
STATE_FILE = "~/.claude/no-ai-slop-refresh-state.json"
REFRESH_INTERVAL_DAYS = 30

PROSE_EXTS = {".md", ".mdx", ".txt"}

# Markup files are scored on the text a reader sees: tags and <style> blocks
# are dropped, <script> blocks are reduced to their prose string literals.
# A slide deck or a page written as .html is prose with markup around it, and
# skipping the extension let a 24-slide deck through unscored.
MARKUP_EXTS = {".html", ".htm"}
# Data files published beside an Artifact page: scored by string literal, the
# same way as source, so keys and structure are never judged.
DATA_EXTS = {".json"}
# A supporting file larger than this is an asset bundle, not copy.
SUPPORT_FILE_MAX_BYTES = 2_000_000

# Source files are scanned for prose STRING LITERALS only (see
# extract_prose_literals). Copy routinely lives in template literals and JSX,
# where it reaches a reader as prose but never looked like prose to this guard.
SOURCE_EXTS = {
    ".mjs", ".cjs", ".js", ".jsx", ".ts", ".tsx", ".py", ".go", ".rb",
    ".java", ".rs", ".php", ".swift", ".kt", ".c", ".h", ".cpp", ".cs",
    ".scala", ".vue", ".svelte",
}

# Prose spelled as entities reads as prose but carries none of the characters
# the density checks count. Decoded before scoring so "a &mdash; b" and
# "a — b" are judged identically. "&amp;" decodes LAST so that a literal
# "&amp;mdash;" stays an escaped entity rather than becoming an em dash.
HTML_ENTITIES = (
    ("&mdash;", "—"), ("&#8212;", "—"),
    ("&#x2014;", "—"), ("&#X2014;", "—"),
    ("&ndash;", "–"), ("&#8211;", "–"),
    ("&#x2013;", "–"), ("&#X2013;", "–"),
    ("&hellip;", "…"), ("&#8230;", "…"),
    ("&lsquo;", "‘"), ("&rsquo;", "’"),
    ("&ldquo;", "“"), ("&rdquo;", "”"),
    ("&nbsp;", " "), ("&#160;", " "),
    ("&amp;", "&"),
)

# A literal shorter than this is an identifier, a key, or a format fragment.
SOURCE_LITERAL_MIN_CHARS = 20
# Five consecutive words. Keeps identifiers, SQL fragments and CSS out.
# Whitespace between words is required: without it "align-items:center;
# justify-content:space-between" counts as five words and CSS reads as prose.
PROSE_RUN_RE = re.compile(
    r"(?:\b[A-Za-z][A-Za-z'’-]*\b[,;:]?[ \t]+){4,}\b[A-Za-z][A-Za-z'’-]*\b"
)
# Escape-aware: a delimiter preceded by a backslash does not close the literal,
# so "he said \"x\" today" stays one string rather than three fragments. The
# alternation branches are mutually exclusive on their first character, so this
# stays linear-time. Nested template-literal interpolation (`a ${`b`} c`) still
# truncates at the inner backtick; that under-reads a literal and can only miss
# copy, never manufacture a block.
STRING_LITERAL_RE = re.compile(
    r"'''(?P<tsq>.*?)'''"
    r"|\"\"\"(?P<tdq>.*?)\"\"\""
    r"|`(?P<btq>(?:[^`\\]|\\.)*)`"
    r"|'(?P<sq>(?:[^'\\\n]|\\.)*)'"
    r"|\"(?P<dq>(?:[^\"\\\n]|\\.)*)\"",
    re.S,
)

# tool_name patterns for surfaces the guard covers. The settings/plugin matcher
# is the first filter; this is the authoritative second filter.
GUARDED_TOOL_RE = re.compile(
    r"(?:^|__)(?:Write|Edit|Artifact)$"
    r"|[Nn]otion.*(?:create|update|append|comment)"
    r"|claude_docs.*__(?:batch|update|create)$"
    r"|[Ss]lack.*(?:send|post|reply|message)"
    r"|create_draft|update_draft|draft_email|send_email"
    r"|gmail_send|gmail_createDraft|gmail_sendDraft",
    re.IGNORECASE,
)

# keys whose string values carry user-facing prose across the guarded tools
CONTENT_KEYS = {
    "text", "message", "body", "content", "markdown", "md", "comment",
    "new_string", "new_str", "html", "caption", "summary", "description", "rich_text",
    "value", "plain_text", "title",
}

EM_DASH_DENSITY_MIN_COUNT = 2
EM_DASH_DENSITY_CHARS = 350
EM_DASH_PARAGRAPH_MIN_COUNT = 3
ING_ANALYSIS_TAIL_WORDS = (
    "highlighting", "underscoring", "showcasing", "demonstrating", "signaling",
)

# Up to three leading spaces is still a valid markdown heading.
MARKDOWN_HEADING_RE = re.compile(r"^ {0,3}#{1,6}\s")
# U+1F1E6 start covers regional-indicator (flag) emoji.
HEADING_EMOJI_RE = re.compile(
    r"[\U0001F1E6-\U0001FAFF\u2600-\u27BF\uFE0F]"
)
# Comma then spaces, or at most ONE newline (soft wrap) \u2014 never a paragraph break.
ING_ANALYSIS_TAIL_RE = re.compile(
    r",(?:[ \t]+|[ \t]*\n[ \t]*)(?:{words})\s+\w+".format(
        words="|".join(ING_ANALYSIS_TAIL_WORDS)
    ),
    re.IGNORECASE,
)

REWRITE_INSTRUCTION = (
    "Rewrite the draft to remove them, then re-issue the same call. "
    "Apply the no-ai-slop skill on the rewrite (phrase AND structural "
    "patterns — binary contrasts, fake-profound kickers, dramatic "
    "fragmentation, etc.), make the minimum effective edit, and preserve "
    "the author's voice. Do not strip legitimate meaning."
)


def load_lines(path):
    try:
        with open(path, encoding="utf-8") as fh:
            out = []
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#"):
                    out.append(line)
            return out
    except OSError:
        return []


def load_refresh_baseline():
    try:
        with open(BASELINE_FILE, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#"):
                    return datetime.date.fromisoformat(line)
    except (OSError, ValueError):
        return None
    return None


def load_refresh_state():
    try:
        with open(os.path.expanduser(STATE_FILE), encoding="utf-8") as fh:
            state = json.load(fh)
        if not isinstance(state, dict):
            raise ValueError
        last_refresh = (
            datetime.date.fromisoformat(state["last_refresh"])
            if "last_refresh" in state
            else None
        )
        last_nudge = (
            datetime.date.fromisoformat(state["last_nudge"])
            if "last_nudge" in state
            else None
        )
        return state, last_refresh, last_nudge
    except (OSError, TypeError, ValueError):
        return {}, None, None


def refresh_nudge():
    baseline = load_refresh_baseline()
    state, last_refresh, last_nudge = load_refresh_state()
    refresh_dates = [value for value in (baseline, last_refresh) if value]
    if not refresh_dates:
        return None

    effective = max(refresh_dates)
    today = datetime.date.today()
    age = (today - effective).days
    if age <= REFRESH_INTERVAL_DAYS or last_nudge == today:
        return None

    state["last_nudge"] = today.isoformat()
    state_path = os.path.expanduser(STATE_FILE)
    try:
        os.makedirs(os.path.dirname(state_path), exist_ok=True)
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
    except OSError:
        pass

    return (
        "no-ai-slop guidelines were last refreshed {effective} ({age} days ago). "
        "Run the plugin's refresh-signs workflow to pull new signs from Wikipedia's "
        "'Signs of AI writing' "
        "(https://en.wikipedia.org/wiki/Wikipedia:Signs_of_AI_writing) and update "
        "the guard's data files."
    ).format(effective=effective.isoformat(), age=age)


def allow():
    # Exit 0 with no decision => tool proceeds normally.
    sys.exit(0)


def deny(reason):
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }))
    sys.exit(0)


def collect_text(obj, skip_keys=()):
    """Recursively gather string values living under known content keys.

    skip_keys names subtrees that hold text the call only locates and does not
    write (a find target). Scoring those blocks a clean replacement for the
    words it removes.
    """
    chunks = []

    def walk(node, under_content_key):
        if isinstance(node, str):
            if under_content_key:
                chunks.append(node)
        elif isinstance(node, dict):
            for k, v in node.items():
                if k.lower() in skip_keys:
                    continue
                if k.lower() == "payload" and isinstance(v, str):
                    # Some connectors accept the payload as a JSON string.
                    try:
                        v = json.loads(v)
                    except (json.JSONDecodeError, ValueError):
                        pass
                walk(v, under_content_key or (k.lower() in CONTENT_KEYS))
        elif isinstance(node, list):
            for item in node:
                walk(item, under_content_key)

    walk(obj, False)
    return "\n".join(chunks)


def read_file_text(path):
    """Read a referenced file's text (for tools whose body lives in a file,
    e.g. Artifact). Best-effort; returns '' if unreadable."""
    if not path:
        return ""
    p = os.path.abspath(os.path.expanduser(path))
    try:
        with open(p, encoding="utf-8", errors="ignore") as fh:
            return fh.read()
    except OSError:
        return ""


HTML_DROP_BLOCK_RE = re.compile(r"<style\b[^>]*>.*?</style\s*>", re.S | re.I)
HTML_SCRIPT_RE = re.compile(r"<script\b[^>]*>(.*?)</script\s*>", re.S | re.I)
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
HTML_BLOCK_TAG_RE = re.compile(
    r"</?(?:p|div|section|article|aside|header|footer|main|nav|li|ul|ol|tr|td|th"
    r"|table|h[1-6]|br|hr|blockquote|pre|figure|figcaption|dl|dt|dd|title)\b[^>]*>",
    re.I,
)
HTML_TAG_RE = re.compile(r"<[^>]+>")


def html_to_text(text):
    """Reduce markup to the text a reader sees, plus prose held in scripts.

    Works on a whole document and on a fragment (an Edit's new_string). Block
    tags become paragraph breaks so the per-paragraph checks still see
    paragraphs; inline tags vanish so a phrase split by <b> still matches.
    """
    scripts = [extract_prose_literals(m) for m in HTML_SCRIPT_RE.findall(text)]
    text = HTML_SCRIPT_RE.sub("\n\n", text)
    text = HTML_DROP_BLOCK_RE.sub("\n\n", text)
    text = HTML_COMMENT_RE.sub("", text)
    text = HTML_BLOCK_TAG_RE.sub("\n\n", text)
    text = HTML_TAG_RE.sub("", text)
    return "\n\n".join([text] + [s for s in scripts if s])


def text_for_ext(ext, raw):
    """Pick what to score in a file's text, by extension. None = do not score."""
    if ext in MARKUP_EXTS:
        return html_to_text(raw)
    if ext in PROSE_EXTS:
        return raw
    if ext in SOURCE_EXTS or ext in DATA_EXTS:
        return extract_prose_literals(raw)
    return None


def artifact_support_files(tool_input, cwd):
    """Yield (published_path, text) for each local file in an Artifact call's
    `files`. The page a reader opens can live entirely in these: a deck sends
    its index as file_path and every slide through `files`.

    Entries that copy from another artifact, remove a path (null) or point at
    a file that is missing, unreadable, too large or not text are skipped.
    """
    files = tool_input.get("files")
    root = tool_input.get("root") or ""
    base = os.path.join(cwd or "", root) if not os.path.isabs(root) else root
    entries = []
    if isinstance(files, dict):
        for published, src in files.items():
            if isinstance(src, dict):
                src = src.get("from")
            entries.append((published, src))
    elif isinstance(files, list):
        for item in files:
            src = item.get("path") if isinstance(item, dict) else item
            entries.append((src, src))
    for published, src in entries:
        if not isinstance(src, str) or not src:
            continue
        path = os.path.expanduser(src)
        if not os.path.isabs(path):
            path = os.path.join(base, path)
        scannable = MARKUP_EXTS | PROSE_EXTS | SOURCE_EXTS | DATA_EXTS
        _, ext = os.path.splitext(path.lower())
        if ext not in scannable:
            # The reader gets the published name. A source called page.tmp
            # or build/out that publishes as index.html is still a page.
            _, ext = os.path.splitext(str(published).lower())
        if ext not in scannable:
            continue
        try:
            if os.path.getsize(path) > SUPPORT_FILE_MAX_BYTES:
                continue
        except OSError:
            continue
        scored = text_for_ext(ext, read_file_text(path))
        if scored and scored.strip():
            yield str(published), decode_entities(scored)


def decode_entities(text):
    for entity, char in HTML_ENTITIES:
        text = text.replace(entity, char)
    return text


def extract_prose_literals(text):
    """Return the string-literal contents of source code that read as prose.

    Scoring a whole source file would judge identifiers and code structure as
    writing. Only literals holding a run of five or more words are returned, so
    what gets judged is the copy a reader eventually sees.
    """
    chunks = []
    for match in STRING_LITERAL_RE.finditer(text):
        value = next(
            (group for group in match.groups() if group is not None), None
        )
        if not value or len(value) < SOURCE_LITERAL_MIN_CHARS:
            continue
        if PROSE_RUN_RE.search(value):
            chunks.append(value)
    return "\n\n".join(chunks)


def path_is_denied(file_path, denylist):
    ap = os.path.abspath(os.path.expanduser(file_path)).lower()
    base = os.path.basename(ap)
    for pat in denylist:
        p = pat.lower()
        if fnmatch.fnmatch(ap, p) or fnmatch.fnmatch(base, p):
            return True
        if "*" not in p and p in ap:
            return True
    return False


def find_hits(text, phrases):
    if not phrases:
        return []
    hits = []
    low = text.lower()
    for phrase in phrases:
        p = phrase.lower()
        # word-boundary match so "harness" never matches inside "harnessing"
        # for multiword phrases, \b around the whole phrase
        pattern = r"\b" + re.escape(p) + r"\b"
        if re.search(pattern, low):
            hits.append(phrase)
    return hits


def check_phrases(text, data):
    project_dir = os.environ.get("CLAUDE_PROJECT_DIR") or data.get("cwd", "")
    phrase_sources = [
        ("shipped list", PHRASES_FILE),
        (
            "project list",
            os.path.join(project_dir, PROJECT_PHRASES_FILE) if project_dir else "",
        ),
        ("personal list", os.path.expanduser(PERSONAL_PHRASES_FILE)),
    ]
    violations = []
    for source, path in phrase_sources:
        hits = find_hits(text, load_lines(path)) if path else []
        if hits:
            violations.append(
                "AI-slop phrase(s) detected from {source}: {hits}.".format(
                    source=source,
                    hits=", ".join(repr(hit) for hit in hits),
                )
            )
    return violations


def check_em_dash_density(text, _data):
    count = text.count("—")
    dense_document = (
        count >= EM_DASH_DENSITY_MIN_COUNT
        and count * EM_DASH_DENSITY_CHARS > len(text)
    )
    if not dense_document and count < EM_DASH_PARAGRAPH_MIN_COUNT:
        return []
    paragraphs = re.split(r"\n\s*\n", text)
    max_paragraph_count = max(paragraph.count("—") for paragraph in paragraphs)
    dense_paragraph = max_paragraph_count >= EM_DASH_PARAGRAPH_MIN_COUNT
    if not dense_document and not dense_paragraph:
        return []
    return [
        "Em-dash density detected: {count} em dashes across {chars} characters; "
        "densest paragraph has {paragraph_count}.".format(
            count=count,
            chars=len(text),
            paragraph_count=max_paragraph_count,
        )
    ]


def check_heading_emoji(text, _data):
    heading_count = 0
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if MARKDOWN_HEADING_RE.match(line) and HEADING_EMOJI_RE.search(line):
            heading_count += 1
    if not heading_count:
        return []
    return [
        "Emoji in Markdown heading detected on {count} line(s).".format(
            count=heading_count
        )
    ]


def check_ing_analysis_tails(text, _data):
    matches = ING_ANALYSIS_TAIL_RE.findall(text)
    if not matches:
        return []
    return [
        "-ing analysis tail(s) detected: {matches}.".format(
            matches=", ".join(repr(match) for match in matches)
        )
    ]


def main():
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        allow()

    tool_name = data.get("tool_name", "") or ""
    tool_input = data.get("tool_input", {}) or {}

    if not GUARDED_TOOL_RE.search(tool_name):
        allow()

    short = tool_name.split("__")[-1]
    extra_sources = []
    if short in ("Write", "Edit"):
        # Write/Edit: prose extensions whole, source extensions by prose
        # literal, and never a denylisted path.
        file_path = tool_input.get("file_path", "") or ""
        _, ext = os.path.splitext(file_path.lower())
        if ext not in PROSE_EXTS | SOURCE_EXTS | MARKUP_EXTS:
            allow()
        if path_is_denied(file_path, load_lines(DENYLIST_FILE)):
            allow()
        # Decode before picking literals: an entity can stand in for the
        # whitespace the prose run requires, and would otherwise drop the
        # literal before it is ever scored.
        text = decode_entities(collect_text(tool_input))
        if ext in SOURCE_EXTS:
            text = extract_prose_literals(text)
        elif ext in MARKUP_EXTS:
            text = html_to_text(text)
    elif short == "Artifact":
        # The Artifact body lives in a file referenced by file_path, not inline
        # in tool_input, so scan that file in addition to title/description.
        body_path = tool_input.get("file_path", "") or ""
        body = read_file_text(body_path)
        _, body_ext = os.path.splitext(body_path.lower())
        if body_ext in MARKUP_EXTS:
            body = html_to_text(body)
        text = decode_entities(collect_text(tool_input) + "\n" + body)
        # Supporting files are scored one by one so a hit names its file.
        extra_sources = list(
            artifact_support_files(tool_input, data.get("cwd", "") or "")
        )
    elif re.search(r"claude_docs", tool_name, re.IGNORECASE):
        # A find/blocks target holds the words being replaced, not written.
        text = decode_entities(collect_text(tool_input, skip_keys=("target",)))
    else:
        text = decode_entities(collect_text(tool_input))

    if not text.strip() and not extra_sources:
        allow()

    violations = []
    checks = (
        check_phrases,
        check_em_dash_density,
        check_heading_emoji,
        check_ing_analysis_tails,
    )
    if text.strip():
        for check in checks:
            violations.extend(check(text, data))
    for label, source_text in extra_sources:
        for check in checks:
            violations.extend(
                "In {label}: {v}".format(label=label, v=v)
                for v in check(source_text, data)
            )

    if not violations:
        nudge = refresh_nudge()
        if nudge:
            print(json.dumps({
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "additionalContext": nudge,
                }
            }))
            sys.exit(0)
        allow()

    surface = short or tool_name
    if re.search(r"claude_docs", tool_name, re.IGNORECASE):
        surface = "Claude Docs"
    reason = (
        "Content headed to {surface} has these violations:\n- {violations}\n\n"
        "{instruction}"
    ).format(
        surface=surface,
        violations="\n- ".join(violations),
        instruction=REWRITE_INSTRUCTION,
    )
    deny(reason)


if __name__ == "__main__":
    main()
