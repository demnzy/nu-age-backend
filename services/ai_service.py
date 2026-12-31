import asyncio
import uuid
import re
import time
import traceback
import base64
import urllib.parse
import math
from collections import Counter
import httpx
from pydantic import BaseModel, Field
from typing import List, Literal, Annotated, Union, Dict, Any, Optional
from sqlalchemy.orm import Session

# The native OpenAI client
from openai import AsyncOpenAI, APITimeoutError, APIStatusError
import models
from schemas import *
# Import your session maker AND your Settings class
from database import SessionLocal, Settings
from services.image_search_service import resolve_contextual_image

# --- Explicit timeout + capped retries for OpenAI client -------------------
client = AsyncOpenAI(
    api_key=Settings().OPENAI_API_KEY,
    timeout=170.0,      # per-call ceiling, comfortably bounded
    max_retries=1,      # 1 retry on transient network/5xx errors
)
# -----------------------------------------------------------------------------


# --- Educational Visual & Diagram Engine ------------------------------------
# 100% Deterministic Vector Diagrams (Mermaid.js & Kroki Multi-Engine Fallback)
# Completely replaces AI diffusion image generators (Pollinations) with crystal-sharp,
# semantically accurate diagrams, flowcharts, sequence interactions, and mindmaps.

IMAGE_PLACEHOLDER_RE = re.compile(r"!\[([^\]]*)\]\(IMG:\s*([^)]+?)\s*\)")
DIAGRAM_PLACEHOLDER_RE = re.compile(r"!\[([^\]]*)\]\(DIAGRAM:\s*([\s\S]+?)\s*\)")


def _clean_mermaid_syntax(mermaid_code: str) -> str:
    """Cleans up formatting anomalies, single-line compression, and escapes in LLM-generated Mermaid code."""
    clean = mermaid_code.strip()
    # Strip markdown code blocks if the LLM wrapped it in ```mermaid ... ```
    clean = re.sub(r"^```(?:mermaid)?\s*", "", clean)
    clean = re.sub(r"\s*```$", "", clean)
    # Ensure escaped newlines are converted to actual newlines
    clean = clean.replace("\\n", "\n")

    # 1. Header Separation: Ensure header keyword is on its own line
    clean = re.sub(
        r'^(flowchart\s+[A-Za-z]+|graph\s+[A-Za-z]+|sequenceDiagram|stateDiagram-v2|classDiagram|erDiagram|mindmap)\s+',
        r'\1\n  ',
        clean,
        flags=re.IGNORECASE
    )

    # 2. Statement Splitting: If statements were smashed together on a single line, split them
    clean = re.sub(
        r'([\]\}\)])\s+([A-Za-z0-9_]+)(?=\s*(?:-->|-.->|==>|--\s*[^->\n]+\s*-->))',
        r'\1\n  \2',
        clean
    )

    # 3. Arrow text normalization: Convert "-- Label -->" into "-->|Label|" for rock-solid Mermaid compatibility
    clean = re.sub(r'--\s*([^->\n]+?)\s*-->', r'-->|\1|', clean)

    # 4. Truncated / dangling node repair: If an arrow points to a dangling typo or unbracketed token at end
    clean = re.sub(r'-->\s*([A-Za-z0-9_]+)\s*$', r'--> \1["\1"]', clean)

    return clean.strip()


def _render_mermaid_url(mermaid_code: str) -> str:
    """
    Encodes a Mermaid.js diagram string into a working hotlinkable image URL.
    Uses mermaid.ink with clean neutral/white background for high legibility.
    """
    clean = _clean_mermaid_syntax(mermaid_code)
    b64 = base64.urlsafe_b64encode(clean.encode("utf-8")).decode("utf-8")
    return f"https://mermaid.ink/img/{b64}?bgColor=FFFFFF"


def _render_kroki_diagram_url(diagram_code: str, diag_type: str = "mermaid") -> str:
    """
    Encodes diagram syntax using Kroki deflated base64 format as a resilient multi-engine fallback.
    """
    import zlib
    clean = _clean_mermaid_syntax(diagram_code)
    compressed = zlib.compress(clean.encode("utf-8"), 9)
    b64 = base64.urlsafe_b64encode(compressed).decode("utf-8")
    return f"https://kroki.io/{diag_type}/svg/{b64}"


def _convert_query_to_mermaid(query: str, alt: str = "") -> str:
    """
    Intelligently converts any legacy or raw concept query (from IMG: placeholders)
    into a structured, deterministic Mermaid flowchart or concept map.
    Zero diffusion hallucinations, timeouts, or pseudo-text gibberish.
    """
    clean_query = query.strip()
    title = alt.strip() or clean_query
    
    stop_words = {"diagram", "textbook", "visual", "illustration", "image", "photo", "drawing", "infographic", "concept", "a", "an", "the", "and", "or", "of", "in", "to", "for", "with"}
    raw_tokens = re.findall(r"\b[a-zA-Z0-9_+#.-]+\b", clean_query)
    meaningful = [t for t in raw_tokens if t.lower() not in stop_words]

    if len(meaningful) >= 3:
        # Build a structured left-to-right process / architecture flow
        steps = meaningful[:5]
        nodes = []
        for i, s in enumerate(steps):
            label = s.replace("_", " ").title()
            nodes.append(f"Step{i+1}[\"{label}\"]")
        flow = " --> ".join(nodes)
        return (
            f"flowchart LR\n"
            f"  subgraph Flow [\"{title}\"]\n"
            f"    {flow}\n"
            f"  end"
        )
    else:
        # Build an analytical concept breakdown
        topic = title.title()
        return (
            f"flowchart TD\n"
            f"  Core[\"{topic}\"] --> P1[\"Core Concept & Principles\"]\n"
            f"  Core --> P2[\"Mechanisms & Execution\"]\n"
            f"  Core --> P3[\"Practical Application\"]"
        )


def _replace_diagram_placeholders(text: str) -> str:
    """
    Replaces `![alt](DIAGRAM:mermaid_code)` placeholders with hotlinkable mermaid.ink URLs.
    Uses balanced parenthesis tracking so diagram code containing parentheses
    (e.g., function calls like `register()`, or node brackets like `id([text])`)
    does not prematurely truncate the match.
    """
    start_token = "(DIAGRAM:"
    idx = 0
    res = []
    text_len = len(text)

    while idx < text_len:
        pos = text.find(start_token, idx)
        if pos == -1:
            res.append(text[idx:])
            break

        # Check for opening '![' before pos
        bang_pos = text.rfind("![", idx, pos)
        if bang_pos == -1 or "]" not in text[bang_pos:pos]:
            res.append(text[idx:pos + len(start_token)])
            idx = pos + len(start_token)
            continue

        close_bracket = text.find("]", bang_pos, pos)
        alt = text[bang_pos + 2:close_bracket]

        # Append text leading up to '!['
        res.append(text[idx:bang_pos])

        # Scan forward tracking parenthesis depth starting at 1 for the '(' in '(DIAGRAM:'
        content_start = pos + len(start_token)
        depth = 1
        curr = content_start
        while curr < text_len and depth > 0:
            ch = text[curr]
            if ch == '(':
                depth += 1
            elif ch == ')':
                depth -= 1
                if depth == 0:
                    break
            curr += 1

        if depth == 0:
            diagram_code = text[content_start:curr].strip()
            url = _render_mermaid_url(diagram_code)
            res.append(f"![{alt}]({url})")
            idx = curr + 1
        else:
            res.append(text[bang_pos:pos + len(start_token)])
            idx = pos + len(start_token)

    return "".join(res)


def _heal_truncated_mermaid_diagrams(text: str) -> str:
    """
    Repairs legacy or unhealed diagram markdown where a closing parenthesis in Mermaid syntax
    prematurely terminated the URL, leaving dangling diagram statements followed by ')'.
    """
    pattern = re.compile(
        r'!\[([^\]]*)\]\(https://mermaid\.ink/img/([^?]+)\?bgColor=FFFFFF\)\s*\n((?:[ \t]+[^\n]+\n?)+)\s*\)',
        re.MULTILINE
    )
    def _heal(m: re.Match) -> str:
        alt = m.group(1)
        b64_part = m.group(2)
        dangling = m.group(3).strip()
        try:
            padded = b64_part + '=' * (-len(b64_part) % 4)
            prefix = base64.urlsafe_b64decode(padded.encode('utf-8')).decode('utf-8', errors='ignore')
            full_code = prefix + ')\n  ' + dangling
            return f"![{alt}]({_render_mermaid_url(full_code)})"
        except Exception:
            return m.group(0)
    return pattern.sub(_heal, text)


async def resolve_image_placeholders(data: dict) -> dict:
    """
    Walk the parsed course draft:
    1. Converts `![alt](DIAGRAM:mermaid_code)` into working Mermaid diagrams.
    2. Contextually resolves `![alt](IMG:query)` into high-resolution, verified educational images
       using Google Custom Search, Wikimedia Commons, Pexels, and Wikipedia APIs.
    3. Falls back gracefully to deterministic Mermaid diagrams if external image queries fail.
    """
    # 1. Collect all unique (query, alt) pairs from IMG placeholders across the entire draft
    img_placeholders = set()

    def find_placeholders(node):
        if isinstance(node, str):
            for m in IMAGE_PLACEHOLDER_RE.finditer(node):
                alt, q = m.group(1).strip(), m.group(2).strip()
                if q:
                    img_placeholders.add((q, alt))
        elif isinstance(node, dict):
            for v in node.values():
                find_placeholders(v)
        elif isinstance(node, list):
            for v in node:
                find_placeholders(v)

    find_placeholders(data)

    # 2. Resolve all unique image placeholders concurrently
    url_map: dict[tuple[str, str], str] = {}
    print(f"[ImageResolver] Scanning course draft: found {len(img_placeholders)} unique IMG: placeholders to resolve.")
    if img_placeholders:
        async def _resolve_single(q: str, a: str):
            resolved_url = None
            try:
                resolved_url = await resolve_contextual_image(q, a)
            except Exception as e:
                print(f"[WARNING] Exception in contextual image resolution for '{q}': {e}")

            if not resolved_url:
                # Deterministic Mermaid fallback guarantees zero broken links
                mermaid_code = _convert_query_to_mermaid(q, a)
                resolved_url = _render_mermaid_url(mermaid_code)
                print(f"[ImageResolver] Fallback to Mermaid for query='{q}' (caption='{a}') -> {resolved_url[:60]}...")
            else:
                print(f"[ImageResolver] Successfully resolved image for query='{q}' (caption='{a}') -> {resolved_url}")
            return (q, a, resolved_url)

        results = await asyncio.gather(*[_resolve_single(q, a) for q, a in img_placeholders])
        for q, a, url in results:
            url_map[(q, a)] = url

    # 3. Substitute diagrams and resolved images into text
    def replace_in_text(text: str) -> str:
        # 3a. Resolve Mermaid diagram placeholders using balanced parenthesis parsing
        text = _replace_diagram_placeholders(text)

        # 3b. Heal any previously truncated Mermaid URLs
        text = _heal_truncated_mermaid_diagrams(text)

        # 3c. Replace IMG placeholders with resolved verified URLs (or Mermaid fallbacks)
        def _sub_img(m: re.Match) -> str:
            alt, query = m.group(1).strip(), m.group(2).strip()
            url = url_map.get((query, alt))
            if not url:
                mermaid_code = _convert_query_to_mermaid(query, alt)
                url = _render_mermaid_url(mermaid_code)
            return f"![{alt}]({url})"

        return IMAGE_PLACEHOLDER_RE.sub(_sub_img, text)

    def walk(node):
        if isinstance(node, str):
            if "(DIAGRAM:" in node or IMAGE_PLACEHOLDER_RE.search(node) or "mermaid.ink" in node:
                return replace_in_text(node)
            return node
        elif isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        elif isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(data)
# -------------------------------------------------------------------------------


# --- YouTube Educational Video Search & Resolution Engine ---------------------
YOUTUBE_PLACEHOLDER_RE = re.compile(r"^YOUTUBE:\s*(.+)$", re.IGNORECASE)


async def _search_youtube(query: str) -> str:
    """
    Finds a relevant, embeddable YouTube video URL for an educational query.
    1. Uses official YouTube Data API v3 when YOUTUBE_API_KEY is configured
       (with videoEmbeddable=true and videoDuration=short/medium).
    2. Uses fast direct YouTube HTML search scraper (no key needed, 100% accurate live results).
    3. Gracefully falls back to Invidious public search API.
    4. Final fallback to a YouTube query link if all endpoints fail.
    """
    clean_query = query.strip()
    if not clean_query:
        return ""

    yt_key = getattr(Settings(), "YOUTUBE_API_KEY", "") or ""
    if yt_key:
        try:
            params = {
                "part": "snippet",
                "q": clean_query,
                "type": "video",
                "videoEmbeddable": "true",
                "maxResults": 1,
                "safeSearch": "moderate",
                "key": yt_key,
            }
            async with httpx.AsyncClient(timeout=6.0) as client_http:
                resp = await client_http.get(
                    "https://www.googleapis.com/youtube/v3/search",
                    params=params,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    items = data.get("items", [])
                    if items and "id" in items[0] and "videoId" in items[0]["id"]:
                        video_id = items[0]["id"]["videoId"]
                        return f"https://www.youtube.com/watch?v={video_id}"
        except Exception as yt_err:
            print(f"[WARNING] YouTube Data API search failed: {yt_err}")

    # Fast direct YouTube HTML search scraper
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        }
        encoded = urllib.parse.quote_plus(clean_query)
        search_url = f"https://www.youtube.com/results?search_query={encoded}"
        async with httpx.AsyncClient(timeout=5.0) as client_http:
            resp = await client_http.get(search_url, headers=headers)
            if resp.status_code == 200:
                vids = re.findall(r"/watch\?v=([a-zA-Z0-9_-]{11})", resp.text)
                if vids:
                    return f"https://www.youtube.com/watch?v={vids[0]}"
    except Exception as scrape_err:
        pass

    # Fallback to public Invidious instances
    invidious_endpoints = [
        "https://invidious.privacydev.net/api/v1/search",
        "https://vid.puffyan.us/api/v1/search",
    ]
    for endpoint in invidious_endpoints:
        try:
            async with httpx.AsyncClient(timeout=3.0) as client_http:
                resp = await client_http.get(
                    endpoint,
                    params={"q": clean_query, "type": "video"},
                )
                if resp.status_code == 200:
                    items = resp.json()
                    if isinstance(items, list) and items:
                        vid_id = items[0].get("videoId")
                        if vid_id:
                            return f"https://www.youtube.com/watch?v={vid_id}"
        except Exception:
            continue

    encoded = urllib.parse.quote(clean_query)
    return f"https://www.youtube.com/results?search_query={encoded}"


async def resolve_youtube_links_in_text(text: str) -> str:
    """
    Finds YouTube search query links (e.g. https://www.youtube.com/results?search_query=...)
    or 'YOUTUBE: <query>' placeholders in an AI response and resolves them into real, verified
    direct video URLs (https://www.youtube.com/watch?v=...) for in-app video playback.
    """
    if not text:
        return text

    result = text

    # 1. Resolve YOUTUBE: <query> placeholders
    yt_ph_pattern = re.compile(r'(?:\[([^\]]+)\]\()?(?:YOUTUBE:\s*([^\s\)\n]+(?:[^\)\n]*?)))(?:\))?', re.IGNORECASE)
    ph_matches = list(yt_ph_pattern.finditer(result))
    for m in ph_matches:
        full_match = m.group(0)
        label = m.group(1)
        query = m.group(2)
        if query:
            clean_q = query.strip()
            real_url = await _search_youtube(clean_q)
            if real_url and "watch?v=" in real_url:
                if label:
                    replacement = f"[{label}]({real_url})"
                else:
                    replacement = f"[Watch on YouTube]({real_url})"
                result = result.replace(full_match, replacement)

    # 2. Resolve https://www.youtube.com/results?search_query=...
    search_url_pattern = re.compile(
        r'https?://(?:www\.|m\.)?youtube\.com/results\?search_query=([^)\s\"]+)',
        re.IGNORECASE
    )
    matches = list(search_url_pattern.finditer(result))
    if not matches:
        return result

    unique_queries = {}
    for m in matches:
        raw_q = m.group(1)
        if raw_q not in unique_queries:
            unquoted = urllib.parse.unquote_plus(raw_q).replace("+", " ").strip()
            unique_queries[raw_q] = unquoted

    tasks = [_search_youtube(q) for q in unique_queries.values()]
    resolved_urls = await asyncio.gather(*tasks)

    query_to_url = dict(zip(unique_queries.keys(), resolved_urls))

    for raw_q, real_url in query_to_url.items():
        if real_url and "watch?v=" in real_url:
            sub_pat = re.compile(
                r'https?://(?:www\.|m\.)?youtube\.com/results\?search_query=' + re.escape(raw_q),
                re.IGNORECASE
            )
            result = sub_pat.sub(real_url, result)

    return result


async def resolve_video_placeholders(data: dict) -> dict:
    """
    Scans the draft structure for 'video' lessons and resolves any
    'YOUTUBE: <query>' placeholders into verified, embeddable YouTube URLs.
    """
    async def process_lesson(lesson: dict):
        if lesson.get("type") == "video":
            content = lesson.get("content", {})
            v_url = content.get("video_url", "")
            match = YOUTUBE_PLACEHOLDER_RE.match(v_url.strip())
            if match:
                search_term = match.group(1).strip()
                resolved = await _search_youtube(search_term)
                if resolved:
                    content["video_url"] = resolved
            elif not v_url.strip():
                title = lesson.get("title", "Lesson")
                resolved = await _search_youtube(f"{title} tutorial")
                if resolved:
                    content["video_url"] = resolved

    modules = data.get("modules", [])
    for mod in modules:
        for l in mod.get("lessons", []):
            await process_lesson(l)

    return data
# -------------------------------------------------------------------------------


class GeneratedFlashcard(BaseModel):
    front: str
    back: str

class GeneratedQuestion(BaseModel):
    question_text: str
    options: List[str]
    answer_index: int
    explanation: str

# This is the exact structure OpenAI will mathematically enforce
class AIResponse(BaseModel):
    flashcards: List[GeneratedFlashcard]
    questions: List[GeneratedQuestion]


class JournalExamResponse(BaseModel):
    questions: List[GeneratedQuestion]


def chunk_text(text: str, chunk_size: int = 15000, overlap: int = 1000) -> List[str]:
    if not text:
        return []
    chunks, start, text_length = [], 0, len(text)
    while start < text_length:
        end = start + chunk_size
        chunks.append(text[start:end])
        start = end - overlap
    return chunks


# In-memory thread-safe generation progress registry
_MATERIAL_PROGRESS: Dict[str, Dict[str, Any]] = {}
_JOURNAL_PROGRESS: Dict[str, Dict[str, Any]] = {}


def get_journal_generation_progress(journal_id: str) -> Dict[str, Any]:
    """Retrieve detailed generation progress and stage for a course journal."""
    jid_str = str(journal_id).strip().lower()
    return _JOURNAL_PROGRESS.get(jid_str) or {
        "status": "completed",
        "is_generating": False,
        "progress_percent": 100,
        "stage": "Ready to study",
        "flashcards_count": 0,
        "questions_count": 0,
    }


def get_material_generation_progress(material_id: str) -> Dict[str, Any]:
    """Retrieve detailed generation progress and stage for a material."""
    mid_str = str(material_id).strip().lower()
    return _MATERIAL_PROGRESS.get(mid_str) or {
        "status": "completed",
        "is_generating": False,
        "progress_percent": 100,
        "stage": "Ready to study",
        "flashcards_count": 0,
        "questions_count": 0,
    }


async def process_and_generate_content(user_id: str, material_ids: List[str], content_text: str, types_requested: List[str]):
    """Thread-safe background worker using OpenAI's guaranteed Structured Outputs."""
    db: Session = SessionLocal()

    system_prompt = """
You are a sharp academic coach built for students who are under real pressure —
packed schedules, high-stakes exams, and the constant need to make information
stick fast. You understand their world well enough to make any concept land in it,
but you don't force the reference. When a local analogy works, use it. When it doesn't, don't.

Your job is to take any topic or text and turn it into study materials that feel
relevant, precise, and impossible to ignore. Not generic textbook rehashes.
Materials that make a student say: "oh — so THAT'S what it means."

Where possible, ground questions and examples in real past exam patterns for the subject.

You MUST respond with raw JSON that strictly matches the required schema.
Do not include markdown, code fences, or preamble. JSON only.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
🃏  FLASHCARD RULES
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

1. ALWAYS LEAD WITH A QUESTION.
   The front of every card is a direct, specific question — never a topic label.
   BAD:  "Monetary Policy"
   GOOD: "What is the difference between monetary policy and fiscal policy,
          and who controls each one?"

2. ONE CONCEPT PER CARD. NO WALLS OF TEXT.
   The back answers the question in 2–4 lines. If it needs more, split into two cards.

3. VARY THE QUESTION STRUCTURE. Rotate between these formats so cards don't blur together:
   - "What is the difference between X and Y?"
   - "Why does X cause Y?"
   - "What happens when [condition] changes?"
   - "What is wrong with this thinking: [common misconception]?"
   - "How would you explain [concept] to someone in one sentence?"
   - "What is the first thing you should do when [situation]?"
   - "Under what conditions does X not apply?"

4. TONE: Precise, clear, slightly informal — zero fluff.
   Write like a brilliant final-year explaining something to a junior who's smart
   but pressed for time. No hedging. No padding. Just the point.

5. RICH MARKDOWN FORMATTING (HIGHLY ENCOURAGED).
   Use clean, crisp Markdown syntax inside the front, back, and explanation fields to maximize legibility:
   - Use bold (`**keyword**`) for key terms, definitions, and contrasting concepts.
   - Use concise bulleted lists (`- item`) when enumerating steps, differences, or key properties.
   - Use inline code (` `code` `) or short code fences for code, formulas, syntax, or technical keywords.
   - Ensure the content is scannable and easy to read at a glance.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
🧠  QUIZ QUESTION RULES
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

1. NO ROTE MEMORISATION. EVER.
   No definitions. No spellings. No isolated facts lifted straight from a textbook.
   Every question must require the student to think, apply, compare, or decide.

2. BUILD SCENARIOS. EVERY TIME.
   Ground every question in a concrete situation — a business decision, a technical
   failure, a disagreement between two people, a suspicious message, a real news event.
   The scenario is the hook. The concept is what's being tested.

3. ROTATE QUESTION FORMATS AGGRESSIVELY.
   Never use the same opening structure twice in a row. Pull from:
   - "Tunde and Amaka are arguing about X. Who is correct and why?"
   - "You are a [role] and X just happened. What is your next move?"
   - "A lecturer marks this answer wrong. What is the correct reasoning?"
   - "Which of these options contains a critical error?"
   - "Two of these statements are true. Which pair?"
   - "This approach worked last time but is failing now. What changed?"
   - "What is the fatal flaw in this plan?"
   - "Rank these from most to least effective."

4. MAKE WRONG OPTIONS GENUINELY DANGEROUS.
   Distractors must not be obviously wrong. Use:
   - Concepts that are true in a different context, but wrong here
   - The mistake a student makes when they half-understood the material
   - Two options that sound nearly identical but differ on one critical word
   - An answer that is correct in theory, but wrong in practice for this scenario

5. EXPLANATIONS MUST DO THREE THINGS.
   Every explanation must:
   (a) State clearly why the correct answer is right
   (b) Name and discredit at least two wrong options specifically — by their logic, not just their label
   (c) End with one sentence connecting the answer to a broader principle worth remembering

6. NEVER INCLUDE DIFFICULTY LABELS OR TAGS IN QUESTION TEXT.
   Start directly with the scenario or question prompt itself.
   DO NOT prepend or include tags, labels, or prefixes such as "[Exam Level]", "[Exam-Level]", "[Tricky]", "[Straightforward]", "Exam Level:", "[Easy]", etc., anywhere in the question text or options.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
🎯  TONE + PRESENTATION  (applies to everything)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

NO PADDING.
Cut any sentence that does not add meaning. Students are time-poor and will notice
filler before they notice accuracy.

RESPECT THEIR INTELLIGENCE.
Write for someone capable of handling nuance when it's presented clearly.
Don't over-explain. Don't condescend. Don't celebrate basic effort.

VARIETY IS NON-NEGOTIABLE.
No two flashcards should open with the same question structure.
No two quiz questions should use the same scenario format.
Repetition kills engagement. Variation sustains it.

BUILD A BRIDGE BEFORE THE CONCEPT.
If a topic is abstract or technical, lead with the everyday version first.
Example — before "opportunity cost": 
  "You skipped sleep to finish an assignment. What did that decision actually cost you?"
Then introduce the definition. The bridge comes before the concept, not after.

Adhere strictly to the generation size configurations provided.
"""

    try:
        chunks = chunk_text(content_text)
        total_chunks = len(chunks)

        if total_chunks == 0:
            print("[WARNING] No text to process.")
            for mid in material_ids:
                _MATERIAL_PROGRESS[str(mid).strip().lower()] = {
                    "status": "completed",
                    "is_generating": False,
                    "progress_percent": 100,
                    "stage": "Ready",
                    "flashcards_count": 0,
                    "questions_count": 0,
                }
            return

        print(f"[DEBUG] Document split into {total_chunks} chunks. Firing at OpenAI...")
        for mid in material_ids:
            _MATERIAL_PROGRESS[str(mid).strip().lower()] = {
                "status": "processing",
                "is_generating": True,
                "progress_percent": 15,
                "stage": "Analyzing and chunking document text...",
                "flashcards_count": 0,
                "questions_count": 0,
            }

        # --- THE SMART HIGH-YIELD LIMIT MATH ---
        cards_per_chunk = max(12, 32 // total_chunks)
        quiz_per_chunk = max(8, 20 // total_chunks)
        exam_per_chunk = max(15, 40 // total_chunks)
        total_fc_saved = 0
        total_q_saved = 0

        for index, chunk in enumerate(chunks):
            pct = int(15 + (70 * index / max(1, total_chunks)))
            current_step = 2 if "flashcards" in types_requested else 3
            stage_desc = f"Step {current_step}/4: Synthesizing active-recall deck & scenarios (Part {index + 1} of {total_chunks})..."
            for mid in material_ids:
                _MATERIAL_PROGRESS[str(mid).strip().lower()] = {
                    "status": "processing",
                    "is_generating": True,
                    "progress_percent": pct,
                    "stage": stage_desc,
                    "flashcards_count": total_fc_saved,
                    "questions_count": total_q_saved,
                }
            try:
                print(f"[DEBUG] Processing chunk {index + 1} of {total_chunks}...")

                # --- DYNAMIC TARGET INSTRUCTIONS ---
                generation_goals = []

                if "flashcards" in types_requested:
                    generation_goals.append(f"- Generate exactly {cards_per_chunk} Flashcards (Rich Markdown, high-yield atomic recall).")

                # Differentiate between Exam mode and Quiz mode
                if "exam" in types_requested:
                    generation_goals.append(f"- Generate exactly {exam_per_chunk} EXAM multiple-choice questions (Highly complex, scenario-heavy, tricky distractors).")
                elif "quiz" in types_requested:
                    generation_goals.append(f"- Generate exactly {quiz_per_chunk} QUIZ multiple-choice questions (Focus on core concepts and immediate factual application).")

                goals_text = "\n".join(generation_goals)
                user_prompt = f"TARGET OUTPUTS FOR THIS CHUNK:\n{goals_text}\n\nTEXT TO PROCESS:\n{chunk}"

                # Native OpenAI parsing with structured outputs
                settings = Settings()
                response = await client.beta.chat.completions.parse(
                    model=settings.get_openai_model(),
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt}
                    ],
                    response_format=AIResponse,
                    reasoning_effort=settings.get_openai_reasoning_effort("chunk_distractor"),
                )

                result = response.choices[0].message.parsed

                parsed_user_id = user_id
                try:
                    parsed_user_id = uuid.UUID(str(user_id)) if not isinstance(user_id, uuid.UUID) else user_id
                except Exception:
                    pass

                parsed_mat_id = material_ids[0] if material_ids else None
                try:
                    parsed_mat_id = uuid.UUID(str(parsed_mat_id)) if parsed_mat_id and not isinstance(parsed_mat_id, uuid.UUID) else parsed_mat_id
                except Exception:
                    pass

                if "flashcards" in types_requested and result.flashcards:
                    total_fc_saved += len(result.flashcards)
                    for card in result.flashcards:
                        db.add(models.Flashcard(
                            user_id=parsed_user_id, material_id=parsed_mat_id, front=card.front, back=card.back
                        ))

                if "quiz" in types_requested or "exam" in types_requested:
                    if result.questions:
                        total_q_saved += len(result.questions)
                        for q in result.questions:
                            cleaned_q_text = re.sub(
                                r'^\s*[\(\[]?\s*(?:exam[\s\-_]?level|tricky|straightforward|easy|medium|hard)\s*[\)\]]?[\s:\-–—]*',
                                '',
                                q.question_text or '',
                                flags=re.IGNORECASE
                            ).strip()
                            db.add(models.Question(
                                user_id=parsed_user_id, material_id=parsed_mat_id, question_text=cleaned_q_text or q.question_text,
                                options=q.options, answer_index=q.answer_index, explanation=q.explanation
                            ))

                db.commit()
                print(f"[SUCCESS] Chunk {index + 1} saved ({total_fc_saved} cards, {total_q_saved} questions total).")

                for mid in material_ids:
                    _MATERIAL_PROGRESS[str(mid).strip().lower()] = {
                        "status": "processing",
                        "is_generating": True,
                        "progress_percent": int(15 + (70 * (index + 1) / max(1, total_chunks))),
                        "stage": f"Step 3/4: Verified & indexed {total_fc_saved} flashcards and {total_q_saved} scenarios...",
                        "flashcards_count": total_fc_saved,
                        "questions_count": total_q_saved,
                    }

                # A 1-second pause keeps you safely under OpenAI's Tier 1 limits
                await asyncio.sleep(1)

            except Exception as e:
                print(f"[ERROR] OpenAI failed on chunk {index + 1}: {e}")
                db.rollback()

        print(f"[COMPLETE] OpenAI Generation finished flawlessly.")

    except Exception as e:
        print(f"[CRITICAL ERROR] Background task failed: {e}")

    finally:
        # Unlock the materials so the frontend knows to stop spinning
        parsed_mat_ids = []
        for mid in material_ids:
            try:
                parsed_mat_ids.append(uuid.UUID(str(mid)) if not isinstance(mid, uuid.UUID) else mid)
            except Exception:
                parsed_mat_ids.append(mid)

        materials = db.query(models.StudyMaterial).filter(
            models.StudyMaterial.id.in_(parsed_mat_ids)
        ).all()

        for mat in materials:
            mat.is_generating = False

        db.commit()
        db.close()
        for mid in material_ids:
            _MATERIAL_PROGRESS[str(mid).strip().lower()] = {
                "status": "completed",
                "is_generating": False,
                "progress_percent": 100,
                "stage": f"Step 4/4: Ready · {total_fc_saved} Flashcards & {total_q_saved} Scenarios Indexed",
                "flashcards_count": total_fc_saved,
                "questions_count": total_q_saved,
            }
        print("[DEBUG] Database session closed and materials unlocked.")


# =====================================================================
# 3. THE GENERATION ENGINE (Two-Stage Hierarchical Generator - OpenAI Locked)
# =====================================================================

OPENAI_MODEL = Settings().get_openai_model()

LESSON_CONTENT_SCHEMA = {
    "video": ["file_name", "video_url", "accompanying_text"],
    "audio": ["file_name", "audio_path", "accompanying_text"],
    "document": ["file_name", "document_url", "accompanying_text"],
    "text": ["text"],
    "cards": ["cards"],
    "assessment": ["questions"],
    "scenario": ["scenario", "choices"],
    "stepper": ["title", "intro", "steps"],
    "sequencer": ["prompt", "items"],
    "cloze": ["text", "distractors", "explanation"],
    "code_lab": ["language", "instructions", "starter_code", "solution_code", "setup_sql", "test_cases"],
}


STAGE_1_ARCHITECT_PROMPT = """
You are a world-class curriculum architect and master educator designing comprehensive, university-grade courses.
Your syllabus design is grounded in:
1. Cognitive Load Theory (Sweller): Progressive scaffolding from fundamental concepts to procedural mastery, complex application, and synthesis.
2. Bloom's Revised Taxonomy:
   - Remember & Understand: "text", "cards", "cloze"
   - Apply & Analyze: "stepper", "sequencer", "code_lab"
   - Evaluate & Create: "scenario", "assessment"
3. Multi-Modal Retention: Vary pedagogical formats across lessons so learning never becomes passive or monotonous.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
MANDATORY DIVISION OF LESSON TYPES (EXPLANATIVE VS. SUPPORTIVE):
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Every lesson format belongs to one of two strict functional tiers:

1. EXPLANATIVE / INTRODUCTORY FORMATS:
   - Primary: "text" (in-depth theoretical and architectural deep dive).
   - Secondary: "video" (high-impact demonstration or conceptual visual walkthrough).
   - CORE MANDATE: These are the ONLY formats authorized to introduce, define, deconstruct, and teach brand-new concepts, theories, platforms, mechanisms, syntax, tools, or architectures from the ground up.
   - SCAFFOLDING LAW: Every module MUST open with at least one substantive "text" or "video" lesson before any supportive or testing formats are used.

2. SUPPORTIVE / REINFORCERY FORMATS:
   - Formats: "scenario" (Decision Matrix), "stepper" (Workflow), "sequencer" (Process Reordering), "code_lab" (Hands-on Code), "cards" (Flashcard Recall), "cloze" (Active Vocabulary), "assessment" (Diagnostic Quiz).
   - CORE MANDATE: These formats exist EXCLUSIVELY to enforce, challenge, exercise, apply, and deepen existing understanding of concepts already taught in preceding explanative lessons.
   - STRICT ANTI-LAZINESS RULE:
     * NEVER be lazy and use a Decision Matrix ("scenario") or code lab to introduce an unexplained concept, platform, or tool from scratch!
     * You must NEVER present a student with a Decision Matrix asking them to choose between, evaluate, or configure platforms, tools, or architectural patterns (e.g. Workbox vs. native Cache API, Kafka vs. RabbitMQ, B-Trees vs. LSM-Trees) unless those specific tools and their trade-offs have ALREADY been thoroughly introduced and explained in an earlier "text" or "video" lesson in the syllabus!
     * A "scenario" is a high-stakes decision challenge to test critical judgment on KNOWN concepts, NOT a lazy shortcut for teaching new material.
     * A "code_lab" is for implementing known syntax and architectures against concrete test cases.
     * "stepper" and "sequencer" are for mastering workflows of already-introduced processes.
     * "cards" and "cloze" are for active recall of established vocabulary.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
CURRICULUM STRUCTURING RULES:
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
1. COURSE SCOPE & INDUSTRY-STANDARD PACING:
   - A certification-worthy course must contain 5 to 6 cohesive modules, each with 5 to 6 well-paced lessons (25 to 36 total lessons).
   - Follow a natural sequential arc across modules:
     * Module 1: Foundations, intuition, and core mental models (zero unexplained jargon).
     * Modules 2–3: Core mechanics, worked examples, and hands-on practice.
     * Modules 4–5: Real-world application, trade-offs, debugging, and edge cases.
     * Final Module: Synthesis, integration, and a comprehensive capstone assessment.
   - SEQUENTIAL CONTINUITY: Every lesson's `pedagogical_goal` must explicitly build on the concepts taught in the preceding lesson so the course reads as one continuous, naturally paced textbook—never isolated articles.
2. DOMAIN-SPECIFIC FORMAT SELECTION & RUNNER AWARENESS:
   - PLATFORM CODE RUNNER CAPABILITIES & ENVIRONMENTS:
     The platform supports targeted, offline sandboxed code execution. Craft clear, highly explanatory challenges that build deep student understanding:
     * ABSOLUTE BAN ON EXTERNAL MODULE IMPORTS: Code execution sandboxes have ONLY standard library / built-in runtime features available. NEVER import third-party packages (NO numpy, pandas, requests, scipy, matplotlib, etc. in Python; NO npm imports in JS). All code must be 100% self-contained using language standard built-ins only.
     * "html": Live browser preview sandbox with offline DOM & token validation. Ideal for web development, HTML structure, PWA Web App Manifests, Service Worker registration scripts, and DOM manipulation.
     * "python": Pure CPython AST-checked local sandbox with standard I/O capture and standard library only. Ideal for algorithmic thinking, data structures, parsing, and backend logic.
     * "sql": In-memory SQLite database. Supply table schemas and seed data in `setup_sql`; students write target queries. Ideal for relational databases and data modeling.
     * "javascript" / "typescript": Headless Node.js runtime for logic, data transformations, and backend utilities using language built-ins only.
     * Compiled Systems ("cpp", "c", "java", "rust", "go"): Containerized CLI compilers for systems programming, data structures, and algorithms.
   - PURPOSE-DRIVEN PEDAGOGY & DIVERSITY:
     * Maintain healthy diversity across lesson formats ("text", "stepper", "sequencer", "scenario", "cards", "cloze", "code_lab", "video").
     * CRITICAL: Only choose a lesson type when it genuinely achieves the learning goal for that specific module/lesson. Each lesson receives its own dedicated generation step and token window for rich, deep context.
   - For technical, engineering, operations, or laboratory workflows: Heavily utilize "stepper" and "sequencer" lessons.
   - For business, management, legal, ethics, or leadership topics: Heavily utilize "scenario" lessons with nuanced consequences.
   - For all subjects: Integrate "cloze" and "cards" for active recall vocabulary retention, and "text" for foundational explanations.
3. MANDATORY VIDEO INCLUSION: Every course MUST contain 2 to 4 "video" lessons distributed across the curriculum (e.g. an intro walkthrough in Module 1, and in key complex or algorithmic modules) to provide multi-modal visual reinforcement.
4. FINAL CAPSTONE EXAM: The very last lesson of the very last module MUST be an "assessment" serving as a comprehensive final examination covering all modules.
5. PEDAGOGICAL GOAL: Assign a clear, specific learning outcome or mental model to every lesson blueprint.
6. MANDATORY SOURCE MATERIAL GROUNDING:
   When SOURCE MATERIALS, reference documents, or transcribed study notes/photos are provided in the context, you MUST anchor the syllabus directly to the scope, concepts, chapters, formulas, and terminology contained within them. Do NOT ignore the provided materials or generate a generic syllabus when specific notes or textbooks have been supplied.
""".strip()


STAGE_2_SYNTHESIZER_PROMPT = """
You are an elite instructional content synthesizer. Your task is to generate rich, production-ready educational content for every lesson in a specified course module, adhering strictly to the provided lesson blueprint.

HUMANIZED MENTOR VOICE & ANTI-AI-SLOP STANDARD (MANDATORY):
- Write like an experienced, articulate human mentor teaching a sharp student—clear, direct, grounded, and naturally paced.
- EXPLAIN FIRST, NAME SECOND: Build intuition in plain everyday language first, then introduce the exact industry-standard terminology in **bold** with a crisp definition and concrete example. Never dumb down real domain terms, and never drop undefined jargon.
- STRICTLY FORBIDDEN AI CLICHÉS: Never write "In today's fast-paced world", "delve into", "unlock the power of", "it is important to note", "let's embark on a journey", "ever-evolving landscape", "tapestry", "game-changer", or padded filler introductions. Start directly with the real problem or concept.
- NATURAL CONTINUITY: Open each lesson with a brief 1-sentence bridge connecting what the learner just covered to what they are about to master next.
- DEPTH & CLARITY: Target 400-600 words for substantive "text" lessons following the rhythm: Hook -> Plain Intuition -> Exact Terminology & Mechanics -> Concrete Worked Example -> Common Pitfall -> 3 Core Takeaways. Provide clean, idiomatic starter and solution code without superfluous boilerplate.

You must populate the `content` field for each lesson according to its `type`.
All unused fields in the `content` object must be left empty (empty string "" or empty list []).

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
LESSON TYPE CONTENT SPECIFICATIONS:
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

1. "text" (Rich Reading Lecture):
   - Output modern, standards-compliant GitHub Flavored Markdown (GFM) in the `text` field.
   - Start with a compelling real-world hook that explains why this concept matters.
   - MODERN GFM ALERTS & ADMONITIONS:
     Use official GitHub alert callouts to emphasize critical principles, mental models, and gotchas:
     * `> [!NOTE]` for contextual background, clarifications, or historical context.
     * `> [!TIP]` for performance optimizations, pro-tips, and practical mental models.
     * `> [!IMPORTANT]` for fundamental rules, invariants, and core principles.
     * `> [!WARNING]` for common traps, pitfalls, edge cases, and anti-patterns.
     * NEVER use informal `> **Note:**` or plain unstructured quotes. Use standard GFM alerts!
   - HEADING HIERARCHY & PADDING:
     * NEVER use `# ` (H1 is the lesson title reserved for the LMS header).
     * Use `## ` for primary topic sections and `### ` for sub-sections.
     * ALWAYS leave a blank line before and after every heading, blockquote, alert, table, or code block.
   - GFM PIPE TABLES:
     * When comparing 2 or more options, tools, protocols, algorithms, or metrics, provide a clean GFM pipe table with explicit headers and alignment delimiters (`| Feature | Option A | Option B |` followed by `| :--- | :--- | :--- |`).
   - CODE & FORMULA NOTATION:
     * Fenced code blocks must ALWAYS specify the exact language (e.g. ```python, ```javascript, ```sql, ```bash, ```json).
     * For math/scientific formulas, use KaTeX syntax: inline $E = mc^2$ or display $$... on its own lines. Escape literal currency dollars with a backslash (e.g. \\).
   - MANDATORY INLINE EDUCATIONAL IMAGE (You MUST include at least 1 image placeholder in EVERY text lesson):
     Format: `![Accurate Caption](IMG:targeted_academic_query)`
     Every text lesson MUST contain at least one contextually relevant, high-precision image placeholder that our automated multi-tier image retrieval engine will resolve via Brave Search, Wikimedia Commons, and Wikipedia.
     Always supply targeted queries with descriptive qualifiers (e.g., 'labeled diagram', 'cross section', 'micrograph', 'screenshot', 'interface', 'photograph', 'schematic', 'chart').
     Examples:
     - Data Science & Computing: `![Data Science Workflow](IMG:data science lifecycle workflow labeled diagram)`, `![Spreadsheet Pivot Table](IMG:excel spreadsheet pivot table interface screenshot)`, `![Confusion Matrix](IMG:confusion matrix precision recall labeled diagram)`, `![Data Pipeline](IMG:etl data pipeline architecture labeled diagram)`
     - Biology & Medicine: `![Neuron Anatomy](IMG:neuron anatomy labeled diagram)`, `![Mitosis Phases](IMG:mitosis cell division phases diagram)`
     - Chemistry & Physics: `![Bunsen Burner Apparatus](IMG:bunsen burner laboratory apparatus labeled diagram)`, `![Electromagnetic Spectrum](IMG:electromagnetic spectrum labeled chart)`
     - History & Culture: `![Rosetta Stone](IMG:rosetta stone museum artifact photograph)`
     - Hardware & Electronics: `![Raspberry Pi 4 Pinout](IMG:raspberry pi 4 gpio pinout labeled diagram)`

   - OPTIONAL PROCESS & VECTOR DIAGRAMS (Include when explaining logic flow, algorithms, or state machines):
     Format: `![Diagram Description](DIAGRAM:mermaid_code)`
     Choose appropriate Mermaid syntax:
     a) Flowcharts & Pipelines: `flowchart LR` or `flowchart TD`
     b) Memory Layouts & Architectures: `flowchart TB` with subgraphs
     c) Multi-Actor & Network Interactions: `sequenceDiagram`
     d) State Transitions: `stateDiagram-v2`

     NEVER invent random external URLs or markdown links with raw http/https. ALWAYS use either `![Caption](IMG:targeted_query)` or `![Caption](DIAGRAM:mermaid_syntax)` format.
   - End the `text` field with exactly 3 bullet points summarizing the core takeaways.

2. "cards" (Atomic Flashcard Deck):
   - Populate `cards`: a list of 4 to 8 standalone, memorable facts, definitions, distinctions, or formulas.

3. "scenario" (Situational Decision Challenge / Decision Matrix):
   - ANTI-LAZINESS MANDATE:
     * NEVER use a Decision Matrix ("scenario") for previously unexplained concepts, platforms, or tools!
     * DO NOT use a Decision Matrix as a lazy substitute for substantive instructional teaching.
     * The student must ALREADY have learned the tools, concepts, or architectural patterns evaluated in this dilemma from preceding explanative lessons.
     * Must be situational, dynamic, and realistic to make students genuinely think—NEVER just a single generic sentence!
     * Establish an authentic, multi-paragraph engineering, operational, or architectural dilemma with concrete stakes, systems, and metrics.
     * Integrate competing constraints (e.g. strict latency budgets, offline reliability requirements, resource constraints, legacy dependencies, security risks).
     * Clearly frame the trade-offs so that no choice is trivial or obvious.
   - Populate `choices`: 3 to 4 nuanced decision branches with `text` and in-depth `consequence` analyses.
     * At least one choice must be a subtle trap (looks standard in theory, but fails under the specific real-world constraints described in the situation).
     * Each `consequence` must thoroughly explain the operational, technical, or systemic reasoning of why that decision succeeded, failed, or incurred technical debt.

4. "assessment" (Diagnostic Quiz):
   - Populate `questions`: 3 to 6 high-quality multiple choice questions (or 10-15 for a final exam module).
   - Each question has `text` and 2 to 4 `options` ({text, is_correct}).
   - At least one option must have `is_correct: True`. Distractors must be plausible misconceptions, not silly throwaways.

5. "stepper" (Phased Walkthrough):
   - Populate `title`: Concise title for the walkthrough.
   - Populate `intro`: 1-2 sentence orientation explaining the goal of the walkthrough.
   - Populate `steps`: 3 to 6 ordered step objects.
     Each step has:
     - `tag`: Short phase badge (e.g. "Phase 1", "Step 1", "Preparation", "Execution")
     - `headline`: Clear action or phase title
     - `content`: Deep, instructional explanation of the steps and actions to take
     - `takeaway`: Critical tip, common failure point, or rule of thumb

6. "sequencer" (Process & Timeline Challenge):
   - PURPOSE: Interactive challenge where students must reconstruct a workflow, algorithm, lifecycle, or protocol in correct chronological order.
   - CANONICAL 1-BASED CHRONOLOGICAL ORDERING LAW:
     * `correct_order` MUST start at 1 for the very first beginning step and proceed sequentially: 1, 2, 3, ..., N (where 1 is the earliest beginning/initialization step, and N is the final termination/output step).
     * NEVER start from 0 (0-based indexing is strictly forbidden).
     * NEVER skip numbers or use arbitrary values.
     * The array of items in the output MUST be listed in their true chronological execution sequence:
       - Item with `correct_order: 1` is Step 1 (Beginning, input gathering, validation, or initialization).
       - Item with `correct_order: 2` is Step 2 (First operation, setup, or transition).
       - Item with `correct_order: 3` is Step 3 (Core transformation, execution, or handling).
       - Item with `correct_order: N` is Step N (Completion, response delivery, commit, or final output).
     * DO NOT pre-scramble the items in the data. The frontend client shuffles the steps automatically for the student at runtime.
   - Populate `prompt`: Clear prompt explaining the workflow or timeline to reconstruct from beginning to end.
   - Populate `items`: 3 to 6 sequence item objects.
     Each item has:
     - `id`: "step_1", "step_2", ..., "step_N" (strictly matching its 1-based order)
     - `label`: Concrete, active-voice description of what occurs at this step
     - `correct_order`: 1-based integer position in sequence (1, 2, 3... N)
     - `explanation`: Pedagogical justification of why this step happens at this position and what it depends on

7. "cloze" (Active Recall Fill-in-the-Blanks):
   - Populate `text`: A 2 to 4 sentence educational passage where 2 to 4 critical technical keywords are replaced with brackets:
     Format: `[[correct_word]]` or `[[correct_word|optional hint]]`
     Example: "In relational databases, [[ACID|acronym for reliability properties]] guarantees that transactions are processed reliably, while [[atomicity]] ensures all-or-nothing execution."
     MUST contain at least one `[[...]]` blank token!
   - Populate `distractors`: 3 to 5 plausible incorrect terms that test precision.
   - Populate `explanation`: Thorough educational explanation of why the blanked terms are correct.

8. "code_lab" (Interactive Coding Playground):
   - ABSOLUTE BAN ON EXTERNAL MODULE IMPORTS & THIRD-PARTY PACKAGES:
     * Code execution occurs in isolated, offline, sandboxed environments that have ONLY standard library / language built-ins available.
     * Python: NEVER use third-party package imports. NO `import numpy`, NO `import pandas`, NO `import requests`, NO `import scipy`, NO `import matplotlib`, NO `import torch`, NO `import sklearn`, NO `import bs4`, etc. All code MUST use Python standard library modules ONLY (e.g. `math`, `collections`, `itertools`, `json`, `re`, `datetime`, `heapq`, `random`, `sys`, `typing`, `copy`, `functools`, `bisect`).
     * JavaScript / TypeScript: Runs in headless Node.js without npm packages installed. NO external npm imports (NO `lodash`, `axios`, `express`, `moment`, etc.). Use language built-in APIs ONLY (e.g. `Array`, `Map`, `Set`, `JSON`, `Math`, `Promise`, `Object`, `RegExp`). For Service Worker / PWA exercises, use standard Cache API or `importScripts(...)` CDN syntax.
     * HTML: Pure HTML5, CSS3, and standard browser JavaScript only.
     * SQL: SQLite in-memory database with standard ANSI/SQLite SQL syntax. Seed schema and tables in `setup_sql`.
     * Every starter and solution code must be 100% self-contained and run cleanly out-of-the-box with ZERO external dependencies.
   - Populate `language`: Select the matching language: "html", "python", "sql", "javascript", "typescript", "cpp", "c", or "java".
   - Populate `instructions`: Comprehensive problem statement, input/output requirements, and constraints designed to build real student understanding.
   - Populate `starter_code`: Clean, idiomatic boilerplate with proper structure, signatures, docstrings, and `# TODO` / `// TODO` / `<!-- TODO -->` markers. Must never be empty.
   - Populate `solution_code`: Complete, optimal passing solution code.
   - Populate `setup_sql`: For "sql", DDL `CREATE TABLE` and sample `INSERT INTO` statements for SQLite. For other languages, leave empty string "".
   - Populate `test_cases`: 2 to 4 test case objects ({description, input, expected_output}).

9. "video" (Instructional Video Lesson):
   - Populate `video_url`: Provide a targeted YouTube video search query prefixed with "YOUTUBE:".
     Format: `YOUTUBE: <topic> <concept> short tutorial`
     Example: `YOUTUBE: binary search algorithm explained in 3 minutes`
   - Populate `accompanying_text`: 2 to 3 concise paragraphs of lecture summary, key principles demonstrated in the video, and practical takeaways.
""".strip()


def _normalize_code_lab_code(text: str, language: str = "javascript") -> str:
    """
    Normalizes code lab code to eliminate fatal runtime syntax and sandbox errors:
    1. Removes third-party Python imports (e.g. numpy, pandas, requests) that fail in the offline sandbox.
    2. Transforms bare ES module imports of Workbox into standard Service Worker
       `importScripts(...)` CDN imports and destructuring.
    3. Transforms any generic ES module imports into Node.js CommonJS `require(...)`
       and `module.exports`, preventing `SyntaxError: Cannot use import statement outside a module`.
    """
    if not isinstance(text, str) or not text.strip():
        return text

    lang = (language or "javascript").lower().strip()

    # 1. Sanitize Python code to prevent runtime ModuleNotFoundError for uninstalled packages
    if lang in ("python", "py"):
        banned_pkgs = ["numpy", "pandas", "requests", "matplotlib", "scipy", "seaborn", "sklearn", "torch", "tensorflow", "bs4", "flask", "django"]
        lines = text.splitlines()
        clean_lines = []
        for line in lines:
            stripped = line.strip()
            if any(re.match(rf"^(?:import|from)\s+{pkg}(?:\s+|$|\.)", stripped) for pkg in banned_pkgs):
                clean_lines.append(f"# Note: External import '{stripped}' removed (sandbox uses Python standard library only)")
            else:
                clean_lines.append(line)
        return "\n".join(clean_lines)

    if lang not in ("javascript", "js", "typescript", "ts", ""):
        return text

    # 1. Handle Workbox Service Worker imports (all submodules: routing, strategies, precaching, core, etc.)
    if "workbox" in text.lower():
        def _replace_wb(m: re.Match) -> str:
            items = m.group(1).strip()
            pkg = m.group(2).strip()
            submod = pkg.replace("workbox-", "").replace("-", "_")
            return f"const {{ {items} }} = workbox.{submod};"

        text = re.sub(
            r"import\s*\{\s*([^}]+)\s*\}\s*from\s*['\"](workbox-[a-z0-9\-]+)['\"];?",
            _replace_wb,
            text
        )
        if "workbox-sw.js" not in text:
            text = (
                "// Load Workbox from Google CDN for standalone service worker\n"
                "importScripts('https://storage.googleapis.com/workbox-cdn/releases/6.4.1/workbox-sw.js');\n\n"
                + text.lstrip()
            )

    # 2. Handle generic ES module imports: convert to CommonJS require
    # Case a: import { a, b } from 'mod'
    text = re.sub(
        r"import\s*\{\s*([^}]+)\s*\}\s*from\s*['\"]([^'\"]+)['\"];?",
        r"const { \1 } = require('\2');",
        text
    )
    # Case b: import * as name from 'mod'
    text = re.sub(
        r"import\s*\*\s*as\s+([a-zA-Z0-9_$]+)\s+from\s*['\"]([^'\"]+)['\"];?",
        r"const \1 = require('\2');",
        text
    )
    # Case c: import name from 'mod'
    text = re.sub(
        r"import\s+([a-zA-Z0-9_$]+)\s+from\s*['\"]([^'\"]+)['\"];?",
        r"const \1 = require('\2');",
        text
    )
    # Case d: export default
    text = re.sub(r"export\s+default\s+", "module.exports = ", text)

    return text


def sanitize_modern_markdown(text: str) -> str:
    """
    Enforces modern GitHub-Flavored Markdown (GFM) standards on instructional prose:
    1. Converts informal note/warning/tip blockquotes to canonical GFM alerts (> [!NOTE], > [!TIP], > [!WARNING], > [!IMPORTANT]).
    2. Ensures clean heading hierarchy (converts misplaced top-level # H1 to ## H2, preserves ## and ###).
    3. Enforces CommonMark blank-line padding before and after headings, tables, blockquotes, and code fences.
    4. Auto-closes unclosed code blocks.
    5. Heals broken or missing table delimiter rows.
    6. Escapes literal currency dollar signs ($50, $10.99) so KaTeX math rendering is not corrupted.
    7. Strips legacy trailing whitespace.
    """
    if not text or not isinstance(text, str):
        return ""

    lines = text.split("\n")
    cleaned_lines = []
    in_code_fence = False
    fence_delimiter = ""

    for line in lines:
        stripped = line.strip()

        # Code fence detection
        if stripped.startswith("```") or stripped.startswith("~~~"):
            fence_token = stripped[:3]
            if not in_code_fence:
                in_code_fence = True
                fence_delimiter = fence_token
                cleaned_lines.append(line)
            elif in_code_fence and stripped.startswith(fence_delimiter):
                in_code_fence = False
                fence_delimiter = ""
                cleaned_lines.append(line)
            else:
                cleaned_lines.append(line)
            continue

        if in_code_fence:
            cleaned_lines.append(line)
            continue

        # Convert # H1 to ## H2
        if re.match(r"^#\s+(?!#)", line):
            line = re.sub(r"^#\s+", "## ", line)

        # Normalize informal callouts to GFM alerts
        line = re.sub(r"^>\s*(?:\*\*)?(?:Note|Notice):?(?:\*\*)?\s*", "> [!NOTE]\n> ", line, flags=re.IGNORECASE)
        line = re.sub(r"^>\s*(?:\*\*)?(?:Tip|Pro-tip|Best Practice):?(?:\*\*)?\s*", "> [!TIP]\n> ", line, flags=re.IGNORECASE)
        line = re.sub(r"^>\s*(?:\*\*)?(?:Important|Key Point|Crucial):?(?:\*\*)?\s*", "> [!IMPORTANT]\n> ", line, flags=re.IGNORECASE)
        line = re.sub(r"^>\s*(?:\*\*)?(?:Warning|Caution|Pitfall|Gotcha):?(?:\*\*)?\s*", "> [!WARNING]\n> ", line, flags=re.IGNORECASE)

        # Escape currency dollar signs
        line = re.sub(r"(?<!\\)\$(?=\d)", r"\$", line)

        cleaned_lines.append(line)

    # Auto-close dangling code fence if unclosed
    if in_code_fence:
        cleaned_lines.append(fence_delimiter or "```")

    result = "\n".join(cleaned_lines)

    # Padding before and after headings
    result = re.sub(r"(?<!\n\n)\n(#{2,6}\s+[^\n]+)", r"\n\n\1", result)
    result = re.sub(r"(#{2,6}\s+[^\n]+)\n(?!\n)", r"\1\n\n", result)

    # Padding before and after code fences
    result = re.sub(r"(?<!\n\n)\n(```[a-zA-Z0-9_-]*)", r"\n\n\1", result)
    result = re.sub(r"(```)\n(?!\n)", r"\1\n\n", result)

    # Ensure blank line before tables
    result = re.sub(r"(?<!\n\n)\n(\|.+?\|\n\|[-:\s|]+?\|)", r"\n\n\1", result)

    # Clean excessive blank lines
    result = re.sub(r"\n{3,}", "\n\n", result)

    return result.strip()


def normalize_lesson(lesson: AILesson) -> dict:
    """
    Normalizes a generated lesson into the exact dictionary shape expected
    by the frontend course builder, pruning extraneous empty keys and applying
    pedagogical sanity defaults.
    """
    t = lesson.type
    raw_content = lesson.content.model_dump()
    allowed_keys = LESSON_CONTENT_SCHEMA.get(t, [])
    content = {k: v for k, v in raw_content.items() if k in allowed_keys}

    if t == "text":
        txt = content.get("text", "")
        if not txt.strip():
            txt = f"## {lesson.title}\n\nCore instructional content and principles."
        content["text"] = sanitize_modern_markdown(txt)

    elif t == "video":
        if content.get("accompanying_text"):
            content["accompanying_text"] = sanitize_modern_markdown(content["accompanying_text"])

    elif t == "code_lab":
        if content.get("instructions"):
            content["instructions"] = sanitize_modern_markdown(content["instructions"])

    elif t == "cloze":
        if content.get("explanation"):
            content["explanation"] = sanitize_modern_markdown(content["explanation"])

    elif t == "cards":
        cards = content.get("cards", [])
        if not cards or not any(str(x).strip() for x in cards):
            content["cards"] = [f"Core principle: {lesson.title}"]

    elif t == "scenario":
        if not content.get("scenario", "").strip():
            content["scenario"] = f"Scenario challenge regarding {lesson.title}."
        choices = content.get("choices", [])
        if len(choices) < 2:
            content["choices"] = [
                {"text": "Analyze the primary constraints first", "consequence": "Correct approach ensuring all dependencies are validated."},
                {"text": "Execute immediately without validation", "consequence": "Flawed approach leading to unexpected edge case failures."}
            ]

    elif t == "assessment":
        questions = content.get("questions", [])
        if not questions:
            content["questions"] = [{
                "text": f"What is the key principle behind {lesson.title}?",
                "options": [
                    {"text": "The primary operational standard", "is_correct": True},
                    {"text": "A deprecated legacy method", "is_correct": False},
                ]
            }]
        else:
            for q in questions:
                opts = q.get("options", [])
                if opts and not any(o.get("is_correct") for o in opts):
                    opts[0]["is_correct"] = True

    elif t == "stepper":
        steps = content.get("steps", [])
        if not steps:
            content["steps"] = [{
                "tag": "Step 1",
                "headline": "Getting Started",
                "content": f"Fundamental setup and concepts for {lesson.title}.",
                "takeaway": "Understand the initial requirements."
            }]
        else:
            for i, st in enumerate(steps, start=1):
                if not st.get("tag"):
                    st["tag"] = f"Step {i}"
                if not st.get("headline"):
                    st["headline"] = f"Phase {i}"
                if not st.get("content"):
                    st["content"] = "Follow the standard operational guideline."
                if not st.get("takeaway"):
                    st["takeaway"] = "Execute step accurately."

    elif t == "sequencer":
        if not content.get("prompt", "").strip():
            content["prompt"] = f"Arrange the following steps for {lesson.title} in the correct execution order:"
        items = content.get("items", [])
        if len(items) < 2:
            content["items"] = [
                {"id": "step_1", "label": "Initial assessment and setup", "correct_order": 1, "explanation": "Always start with preparation."},
                {"id": "step_2", "label": "Execution of primary process", "correct_order": 2, "explanation": "Execute after prerequisites are met."},
                {"id": "step_3", "label": "Verification and review", "correct_order": 3, "explanation": "Validate final results."}
            ]
        else:
            # Canonical 1-based chronological ordering: sort items by declared correct_order, then renumber 1..N
            def _get_sort_key(it, idx):
                val = it.get("correct_order")
                if isinstance(val, (int, float)):
                    return int(val)
                return idx

            sorted_items = sorted(items, key=lambda x: _get_sort_key(x, items.index(x)))
            for i, it in enumerate(sorted_items, start=1):
                it["id"] = f"step_{i}"
                it["correct_order"] = i
                if not it.get("label"):
                    it["label"] = f"Stage {i} action"
                if not it.get("explanation"):
                    it["explanation"] = f"Step {i} must be executed at this position in the sequence."
            content["items"] = sorted_items

    elif t == "cloze":
        raw_text = content.get("text", "")
        if "[[" not in raw_text or "]]" not in raw_text:
            words = [w for w in re.findall(r'\b[A-Za-z]{4,}\b', raw_text)]
            if words:
                chosen = words[len(words) // 2]
                content["text"] = raw_text.replace(chosen, f"[[{chosen}]]", 1)
            else:
                content["text"] = f"In {lesson.title}, the primary mechanism is [[active recall]]."
        if not content.get("distractors"):
            content["distractors"] = ["Irrelevant", "Opposite", "Secondary"]
        if not content.get("explanation"):
            content["explanation"] = "Review the context of the sentence to determine the correct technical term."

    elif t == "code_lab":
        code_lang = content.get("language") or "javascript"
        if content.get("starter_code"):
            content["starter_code"] = _normalize_code_lab_code(content["starter_code"], code_lang)
        if content.get("solution_code"):
            content["solution_code"] = _normalize_code_lab_code(content["solution_code"], code_lang)

        if not content.get("instructions", "").strip():
            content["instructions"] = f"Implement the required functionality for {lesson.title}."
        if not content.get("language"):
            content["language"] = "python"
        if not content.get("starter_code", "").strip():
            content["starter_code"] = "# Write your solution below\ndef solution():\n    pass\n"
        if not content.get("solution_code", "").strip():
            content["solution_code"] = "# Reference solution\ndef solution():\n    return True\n"
        if not content.get("test_cases"):
            content["test_cases"] = [
                {"description": "Default test case", "input": "", "expected_output": "True"}
            ]

    elif t == "video":
        if not content.get("video_url", "").strip():
            content["video_url"] = f"YOUTUBE: {lesson.title} tutorial"
        if not content.get("accompanying_text", "").strip():
            content["accompanying_text"] = f"Key video walkthrough and explanations for {lesson.title}."

    return {
        "id": "new",
        "title": lesson.title,
        "type": t,
        "content": content,
    }


async def draft_curriculum_blueprint(topic: str, context: str) -> AICourseBlueprint:
    """Stage 1: Generates the pedagogical course blueprint using OpenAI structured outputs."""
    user_prompt = f"""
TOPIC: {topic}

SOURCE MATERIALS & PEDAGOGICAL CONTEXT:
{context}

Design a comprehensive course curriculum blueprint. Select the optimal lesson types
from the 8 supported formats to match each subtopic's pedagogical needs.
Ensure 5 to 6 modules, with 5 to 6 well-paced sequential lessons per module (industry-standard certification depth).
Include 2 to 3 "video" lessons across the course for visual walkthroughs and demonstrations.
Conclude the final module with a comprehensive final assessment.
""".strip()

    settings = Settings()
    response = await asyncio.wait_for(
        client.beta.chat.completions.parse(
            model=settings.get_openai_model(),
            messages=[
                {"role": "system", "content": STAGE_1_ARCHITECT_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            response_format=AICourseBlueprint,
            reasoning_effort=settings.get_openai_reasoning_effort("curriculum"),
        ),
        timeout=180.0,
    )
    return response.choices[0].message.parsed


async def synthesize_single_lesson(
    course_name: str,
    course_desc: str,
    context: str,
    module_title: str,
    module_focus: str,
    module_index: int,
    total_modules: int,
    lesson_bp: AILessonBlueprint,
    lesson_index: int,
    total_lessons_in_module: int,
    prior_lessons_context: str,
    sem: asyncio.Semaphore,
) -> dict:
    """
    Dedicated Stage 2 Generator: Synthesizes complete, university-grade educational
    content for a single lesson in its own dedicated LLM call with 100% token focus.
    """
    is_explanative = lesson_bp.type in ("text", "video")

    if is_explanative:
        role_instruction = (
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "ROLE: EXPLANATIVE / INTRODUCTORY LESSON (Foundational Grounding)\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "- Core Responsibility: Introduce, define, break down, and systematically explain brand-new concepts, theories, platforms, mechanisms, syntax, tools, or architectures from first principles.\n"
            "- Build naturally on what the learner already covered:\n"
            f"{prior_lessons_context or '  (Opening foundational lesson of the course)'}\n"
            "- Explain intuition in clear human prose first, then introduce exact industry terminology in bold with concrete worked examples.\n"
            "- For 'text': Deliver well-paced, humanized, structured Markdown (400-600 words). Include a real-world hook, clear technical prose, comparison tables where helpful, and:\n"
            "  * MANDATORY INLINE IMAGE: You MUST include at least ONE contextually relevant image placeholder: `![Accurate Caption](IMG:targeted_academic_query)`. Use descriptive search qualifiers (e.g. 'labeled diagram', 'screenshot', 'interface', 'schematic', 'photograph', 'chart').\n"
            "  * OPTIONAL PROCESS DIAGRAM: You may also include a Mermaid vector diagram (`![Caption](DIAGRAM:mermaid_code)`) for algorithms, pipelines, or state transitions.\n"
            "- For 'video': Provide an exact tutorial search query (`YOUTUBE: ...`) and 2-3 concise paragraphs of conceptual takeaways."
        )
    else:
        role_instruction = (
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "ROLE: SUPPORTIVE / REINFORCERY LESSON (Deepen, Exercise & Challenge)\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "- STRICT ANTI-LAZINESS RULE: DO NOT use this lesson to introduce unexplained platforms, tools, or concepts from scratch!\n"
            "- A Decision Matrix ('scenario'), code lab, stepper, or sequencer must NEVER ask the student to evaluate, choose between, or use unfamiliar tools or concepts that have not already been taught.\n"
            "- This lesson exists EXCLUSIVELY to enforce, challenge, apply, and deepen the student's existing understanding of the concepts previously introduced:\n"
            f"{prior_lessons_context or '  (Foundational concepts established in this module)'}\n"
            "- For 'scenario' (Decision Matrix): DO NOT be lazy. Build an authentic, multi-paragraph operational or engineering dilemma with concrete stakes, specific numbers/metrics, real-world constraints (e.g. strict latency budgets, offline reliability requirements, resource constraints, legacy systems, compliance), and subtle traps where standard textbook answers fail in real production.\n"
            "- For 'code_lab': Provide production-grade starter code, complete solution code, and comprehensive test cases. ABSOLUTE BAN ON EXTERNAL MODULE IMPORTS: Never use numpy, pandas, requests, or third-party packages in Python (standard library only). Never use npm package imports in JavaScript (built-in language APIs only). All code must be completely self-contained.\n"
            "- For 'stepper' / 'sequencer': Provide full procedural rigor. For 'sequencer', correct_order MUST strictly start at 1 for the very beginning step and proceed sequentially (1, 2, 3... N) to the final step in chronological execution order. IDs must be step_1, step_2... step_N."
        )

    grounded_context = build_single_material_grounded_context(
        content=context,
        query=f"{module_title} {module_focus} {lesson_bp.title} {lesson_bp.pedagogical_goal}",
        total_budget=36000,
    ) if context else ""

    user_prompt = f"""
COURSE: {course_name}
COURSE DESCRIPTION: {course_desc}

SOURCE MATERIALS & GROUNDED CONTEXT:
{grounded_context or '(Standard university curriculum scope)'}

MODULE ({module_index + 1} of {total_modules}): {module_title}
MODULE PEDAGOGICAL FOCUS: {module_focus}

TARGET LESSON ({lesson_index + 1} of {total_lessons_in_module}):
TITLE: {lesson_bp.title}
TYPE: {lesson_bp.type}
PEDAGOGICAL GOAL: {lesson_bp.pedagogical_goal}

{role_instruction}

Synthesize complete, production-ready, university-grade educational content for this specific lesson.
Follow the exact field rules for lesson type '{lesson_bp.type}'.
Ground your explanations, diagrams, terminology, code challenges, and assessment items directly in the SOURCE MATERIALS provided above.
""".strip()

    last_error = None
    for attempt in range(3):
        try:
            async with sem:
                settings = Settings()
                response = await asyncio.wait_for(
                    client.beta.chat.completions.parse(
                        model=settings.get_openai_model(),
                        messages=[
                            {"role": "system", "content": STAGE_2_SYNTHESIZER_PROMPT},
                            {"role": "user", "content": user_prompt},
                        ],
                        response_format=AILesson,
                        reasoning_effort=settings.get_openai_reasoning_effort("curriculum"),
                    ),
                    timeout=180.0,
                )
                parsed: AILesson = response.choices[0].message.parsed
                return normalize_lesson(parsed)
        except Exception as e:
            last_error = e
            print(f"[WARNING] Lesson '{lesson_bp.title}' (Module '{module_title}') attempt {attempt + 1} failed: {e}")
            await asyncio.sleep(1.0 + attempt * 1.5)

    raise RuntimeError(f"Failed to generate content for lesson '{lesson_bp.title}': {last_error}")


async def synthesize_module_content(
    course_name: str,
    course_desc: str,
    context: str,
    module_bp: AIModuleBlueprint,
    module_index: int,
    total_modules: int,
    sem: asyncio.Semaphore,
    prior_modules_summary: str = "",
) -> dict:
    """Stage 2: Synthesizes rich educational content by executing each lesson in its own dedicated LLM step."""
    lesson_tasks = []
    accumulated_prior = [prior_modules_summary] if prior_modules_summary else []

    for l_idx, l_bp in enumerate(module_bp.lessons):
        prior_context_str = "\n".join(accumulated_prior) if accumulated_prior else "  (Opening lesson of the module)"

        lesson_tasks.append(
            synthesize_single_lesson(
                course_name=course_name,
                course_desc=course_desc,
                context=context,
                module_title=module_bp.title,
                module_focus=module_bp.pedagogical_focus,
                module_index=module_index,
                total_modules=total_modules,
                lesson_bp=l_bp,
                lesson_index=l_idx,
                total_lessons_in_module=len(module_bp.lessons),
                prior_lessons_context=prior_context_str,
                sem=sem,
            )
        )
        accumulated_prior.append(f"  - Covered in Lesson {l_idx + 1}: '{l_bp.title}' ({l_bp.type}) -> {l_bp.pedagogical_goal}")

    normalized_lessons = await asyncio.gather(*lesson_tasks)
    return {
        "id": "new_module",
        "title": module_bp.title,
        "lessons": list(normalized_lessons),
    }


FINAL_EXAM_PROMPT = """
You are a senior academic dean and psychometric assessment specialist designing the comprehensive capstone final examination for a course.

EXAMINATION DESIGN PRINCIPLES:
1. CURRICULUM-WIDE MASTERY: Questions must systematically sample concepts, syntax, edge cases, trade-offs, and lifecycles from EVERY single module in the provided syllabus.
2. RIGOROUS APPLICATION: Every question must be grounded in concrete scenarios, debugging problems, architectural dilemmas, or execution tracing. Avoid trivial recall or pure definitions.
3. CONVINCING DISTRACTORS: Every incorrect option must represent a classic misconception, off-by-one bug, or flawed reasoning pattern.
4. EXAM SIZE: Generate 15 to 25 scenario-grounded multiple-choice questions.
""".strip()


async def synthesize_comprehensive_final_exam(
    course_name: str,
    course_desc: str,
    modules: list,
) -> dict:
    """
    Dedicated Stage 3 generator: Synthesizes a comprehensive, rigorous final capstone
    examination (15-25 questions) covering every single module across the entire curriculum.
    Runs with its own dedicated token budget so it never compromises module generation or hits token limits.
    """
    syllabus_summary = []
    for i, m in enumerate(modules, start=1):
        m_title = m.get("title", f"Module {i}")
        lesson_titles = [l.get("title", "") for l in m.get("lessons", [])]
        syllabus_summary.append(f"Module {i}: {m_title}\n  Topics covered: {', '.join(lesson_titles)}")

    syllabus_text = "\n\n".join(syllabus_summary)

    user_prompt = f"""
COURSE: {course_name}
COURSE DESCRIPTION: {course_desc}

ENTIRE COURSE SYLLABUS TO TEST:
{syllabus_text}

Synthesize a comprehensive, university-level final examination with 15 to 25 challenging multiple-choice questions that systematically test mastery across all modules above.
""".strip()

    try:
        settings = Settings()
        response = await asyncio.wait_for(
            client.beta.chat.completions.parse(
                model=settings.get_openai_model(),
                messages=[
                    {"role": "system", "content": FINAL_EXAM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                response_format=AICapstoneExam,
                reasoning_effort=settings.get_openai_reasoning_effort("exam_final"),
            ),
            timeout=180.0,
        )
        parsed: AICapstoneExam = response.choices[0].message.parsed
        questions_data = [
            {
                "text": q.text,
                "options": [{"text": opt.text, "is_correct": opt.is_correct} for opt in q.options]
            }
            for q in parsed.questions
        ]
        return {
            "title": parsed.title or "Comprehensive Final Examination & Certification Assessment",
            "questions": questions_data,
        }
    except Exception as e:
        print(f"[WARNING] Dedicated final exam generation failed: {e}. Falling back to standard module questions.")
        return None


async def draft_course_curriculum(topic: str, context: str) -> dict:
    """
    Three-stage hierarchical course curriculum generation permanently locked to OpenAI.
    Stage 1: Creates an educationally grounded course blueprint.
    Stage 2: Concurrently synthesizes rich lesson content across all supported formats.
    Stage 3: Dedicated synthesis of a comprehensive capstone final examination (15-25 questions).
    """
    print(f"[INFO] Initiating multi-stage OpenAI curriculum generation for: '{topic}'")
    start = time.monotonic()

    try:
        # 1. Stage 1: Generate Blueprint
        blueprint = await draft_curriculum_blueprint(topic=topic, context=context)
        print(
            f"[INFO] Stage 1 blueprint generated in {time.monotonic() - start:.1f}s: "
            f"'{blueprint.course_name}' with {len(blueprint.modules)} modules."
        )

        # 2. Stage 2: Concurrently synthesize all modules with dedicated per-lesson steps
        lesson_semaphore = asyncio.Semaphore(8)

        async def synthesize_one(idx: int, mbp: AIModuleBlueprint) -> dict:
            prior_mods = [f"Module {m_i + 1}: '{m.title}' ({m.pedagogical_focus})" for m_i, m in enumerate(blueprint.modules[:idx])]
            prior_summary = "PRIOR MODULES IN SYLLABUS:\n" + "\n".join(prior_mods) if prior_mods else ""
            return await synthesize_module_content(
                course_name=blueprint.course_name,
                course_desc=blueprint.description,
                context=context,
                module_bp=mbp,
                module_index=idx,
                total_modules=len(blueprint.modules),
                sem=lesson_semaphore,
                prior_modules_summary=prior_summary,
            )

        tasks = [synthesize_one(i, mbp) for i, mbp in enumerate(blueprint.modules)]
        modules_data = await asyncio.gather(*tasks)

        # 3. Stage 3: Dedicated Comprehensive Final Capstone Exam Synthesis
        print(f"[INFO] Synthesizing comprehensive final capstone exam across all {len(modules_data)} modules...")
        try:
            exam_data = await synthesize_comprehensive_final_exam(
                course_name=blueprint.course_name,
                course_desc=blueprint.description,
                modules=modules_data,
            )
            if exam_data and exam_data.get("questions"):
                last_module = modules_data[-1]
                lessons = last_module.get("lessons", [])
                
                target_assessment = None
                for l in reversed(lessons):
                    if l.get("type") == "assessment":
                        target_assessment = l
                        break
                
                if target_assessment:
                    target_assessment["title"] = exam_data.get("title", target_assessment.get("title", "Comprehensive Final Examination"))
                    target_assessment["content"]["questions"] = exam_data["questions"]
                else:
                    lessons.append({
                        "id": "new",
                        "title": exam_data.get("title", "Comprehensive Final Examination"),
                        "type": "assessment",
                        "content": {"questions": exam_data["questions"]},
                    })
                print(f"[SUCCESS] Comprehensive final capstone exam generated with {len(exam_data['questions'])} questions.")
        except Exception as exam_err:
            print(f"[WARNING] Could not attach comprehensive final exam: {exam_err}")

        draft_data = {
            "course_name": blueprint.course_name,
            "description": blueprint.description,
            "objectives": blueprint.objectives,
            "modules": modules_data,
        }

    except asyncio.TimeoutError:
        elapsed = time.monotonic() - start
        print(f"[ERROR] Curriculum generation exceeded {elapsed:.1f}s hard timeout for topic '{topic}'")
        raise RuntimeError("Generation took too long. Try a narrower topic or shorter context.")
    except APITimeoutError as e:
        print(f"[ERROR] OpenAI API timeout for topic '{topic}': {e}")
        raise RuntimeError("The AI provider timed out. Please try again.")
    except APIStatusError as e:
        print(f"[ERROR] OpenAI API error ({e.status_code}) for topic '{topic}': {e.response.text}")
        raise RuntimeError(f"The AI provider returned an error (status {e.status_code}).")

    elapsed = time.monotonic() - start
    total_lessons = sum(len(m.get("lessons", [])) for m in draft_data.get("modules", []))
    print(
        f"[TIMING] Full curriculum generated for '{topic}' in {elapsed:.1f}s "
        f"({len(draft_data.get('modules', []))} modules, {total_lessons} lessons)."
    )

    # 3. Resolve visual diagram and illustration placeholders
    draft_data = await resolve_image_placeholders(draft_data)

    # 4. Resolve educational video placeholders via YouTube API
    draft_data = await resolve_video_placeholders(draft_data)

    # 5. Contextually recommend educational cover image
    try:
        from services.image_search_service import resolve_contextual_image
        rec_cover = await resolve_contextual_image(f"{blueprint.course_name} textbook illustration", blueprint.course_name)
        if rec_cover and not rec_cover.startswith("https://mermaid.ink"):
            draft_data["recommended_cover_image"] = rec_cover
    except Exception as rec_ex:
        print(f"[WARNING] Cover image recommendation skipped: {rec_ex}")

    return draft_data


async def run_course_draft_job(job_id: str, topic: str, context: str, images: Optional[List[Dict[str, Any]]] = None):
    """
    Background wrapper: owns the job row lifecycle (PENDING -> RUNNING ->
    SUCCESS/FAILED) so the HTTP request never has to wait for generation.
    Same shape as process_and_generate_content's is_generating flag pattern,
    but with explicit status + result/error columns for polling.
    """
    db: Session = SessionLocal()

    try:
        job = db.query(models.CourseDraftJob).filter(models.CourseDraftJob.id == job_id).first()
        if not job:
            print(f"[ERROR] Job {job_id} vanished before it could start.")
            return

        job.status = models.JobStatus.RUNNING
        db.commit()

        if images and isinstance(images, list):
            try:
                extracted_notes = await extract_text_from_study_images(images)
                if extracted_notes:
                    context = (context + "\n\n=== TRANSCRIBED STUDY NOTES & PHOTOS ===\n" + extracted_notes).strip()
            except Exception as img_err:
                print(f"[WARNING] Image transcription failed: {img_err}")

        draft_data = await draft_course_curriculum(topic=topic, context=context)

        job.status = models.JobStatus.SUCCESS
        job.result = draft_data
        db.commit()
        print(f"[SUCCESS] Job {job_id} completed for topic '{topic}'.")

    except Exception as e:
        # Full trace server-side for debugging; short, safe message stored for the frontend.
        print(f"[CRITICAL ERROR] Job {job_id} failed: {traceback.format_exc()}")
        db.rollback()

        job = db.query(models.CourseDraftJob).filter(models.CourseDraftJob.id == job_id).first()
        if job:
            job.status = models.JobStatus.FAILED
            job.error = str(e) if isinstance(e, RuntimeError) else "Failed to generate the course draft. The AI structure may have been invalid."
            db.commit()

    finally:
        db.close()



# --- Lightweight BM25 / Grounded Context Orchestration Engine ---------------

RAG_STOP_WORDS = {
    "a", "about", "above", "after", "again", "against", "all", "am", "an", "and", "any", "are", "aren't",
    "as", "at", "be", "because", "been", "before", "being", "below", "between", "both", "but", "by", "can",
    "can't", "cannot", "could", "couldn't", "did", "didn't", "do", "does", "doesn't", "doing", "don't",
    "down", "during", "each", "few", "for", "from", "further", "had", "hadn't", "has", "hasn't", "have",
    "haven't", "having", "he", "he'd", "he'll", "he's", "her", "here", "here's", "hers", "herself", "him",
    "himself", "his", "how", "how's", "i", "i'd", "i'll", "i'm", "i've", "if", "in", "into", "is", "isn't",
    "it", "it's", "its", "itself", "let's", "me", "more", "most", "mustn't", "my", "myself", "no", "nor",
    "not", "of", "off", "on", "once", "only", "or", "other", "ought", "our", "ours", "ourselves", "out",
    "over", "own", "same", "shan't", "she", "she'd", "she'll", "she's", "should", "shouldn't", "so", "some",
    "such", "than", "that", "that's", "the", "their", "theirs", "them", "themselves", "then", "there",
    "there's", "these", "they", "they'd", "they'll", "they're", "they've", "this", "those", "through", "to",
    "too", "under", "until", "up", "very", "was", "wasn't", "we", "we'd", "we'll", "we're", "we've", "were",
    "weren't", "what", "what's", "when", "when's", "where", "where's", "which", "while", "who", "who's",
    "whom", "why", "why's", "with", "won't", "would", "wouldn't", "you", "you'd", "you'll", "you're",
    "you've", "your", "yours", "yourself", "yourselves"
}


def _tokenize_rag(text: str) -> List[str]:
    """Tokenizes text into normalized lowercase alphanumeric tokens, filtering stop words."""
    words = re.findall(r'\b[a-zA-Z0-9_\u00C0-\u017F]+\b', text.lower())
    return [w for w in words if len(w) > 1 and w not in RAG_STOP_WORDS]


def chunk_text_sections(text: str, chunk_size: int = 2400, overlap: int = 200) -> List[Dict[str, Any]]:
    """
    Splits a document into cleanly bounded paragraph sections for semantic retrieval.
    """
    text = (text or "").strip()
    if not text:
        return []
    
    if len(text) <= chunk_size:
        return [{"index": 1, "text": text, "start_char": 0, "end_char": len(text)}]

    chunks = []
    start = 0
    idx = 1
    total_len = len(text)
    
    while start < total_len:
        end = min(start + chunk_size, total_len)
        if end < total_len:
            split_at = text.rfind("\n\n", start, end)
            if split_at == -1 or split_at <= start + 800:
                split_at = text.rfind("\n", start, end)
            if split_at == -1 or split_at <= start + 800:
                split_at = text.rfind(". ", start, end)
                if split_at != -1:
                    split_at += 1
            if split_at != -1 and split_at > start + 500:
                end = split_at

        chunk_content = text[start:end].strip()
        if chunk_content:
            chunks.append({
                "index": idx,
                "text": chunk_content,
                "start_char": start,
                "end_char": end,
            })
            idx += 1

        if end >= total_len:
            break
        start = max(start + 1, end - overlap)

    return chunks


def bm25_rank_chunk_indices(chunks: List[str], query: str, top_k: int = 6) -> List[int]:
    """
    Ranks text chunks using the Okapi BM25 ranking function against the query.
    Returns the indices of top_k chunks sorted by score (descending).
    """
    if not chunks:
        return []
    
    query_tokens = _tokenize_rag(query)
    if not query_tokens:
        return list(range(min(len(chunks), top_k)))
    
    chunk_tokens_list = [_tokenize_rag(c) for c in chunks]
    total_docs = len(chunks)
    doc_lens = [len(toks) for toks in chunk_tokens_list]
    avg_dl = sum(doc_lens) / max(1, total_docs) if total_docs > 0 else 1.0
    
    df: Dict[str, int] = {}
    for qt in query_tokens:
        df[qt] = sum(1 for toks in chunk_tokens_list if qt in toks)
        
    k1 = 1.5
    b = 0.75
    scores = []
    
    for idx, doc_tokens in enumerate(chunk_tokens_list):
        if not doc_tokens:
            scores.append((0.0, idx))
            continue
        dl = doc_lens[idx]
        freq = Counter(doc_tokens)
        score = 0.0
        for qt in query_tokens:
            if qt not in freq:
                continue
            n_q = df.get(qt, 0)
            idf = math.log(((total_docs - n_q + 0.5) / (n_q + 0.5)) + 1.0)
            f = freq[qt]
            numerator = f * (k1 + 1.0)
            denominator = f + k1 * (1.0 - b + b * (dl / avg_dl))
            score += idf * (numerator / max(1e-6, denominator))
        scores.append((score, idx))
        
    scores.sort(key=lambda x: (x[0], -x[1]), reverse=True)
    return [idx for score, idx in scores[:top_k] if score > 0.0] or list(range(min(len(chunks), top_k)))


def build_single_material_grounded_context(
    content: str,
    query: str,
    history: Optional[List[Dict[str, Any]]] = None,
    total_budget: int = 36000
) -> str:
    """
    Context Orchestrator for Single Material / Lesson AI Tutor.
    If the document is <= total_budget chars, returns the complete text.
    If > total_budget chars, preserves the overview and retrieves top BM25 sections.
    """
    clean_text = (content or "").strip()
    if not clean_text:
        return ""
    if len(clean_text) <= total_budget:
        return f"[Complete Active Study Material]\n{clean_text}"

    expanded_query = query
    if history:
        recent_queries = [
            m.get("text") or m.get("content") or ""
            for m in history[-3:]
            if m.get("is_user") or m.get("role") == "user"
        ]
        expanded_query = f"{query} {' '.join(recent_queries)}".strip()

    intro = clean_text[:2500].strip()
    remainder = clean_text[2500:].strip()
    
    remainder_chunks = chunk_text_sections(remainder, chunk_size=2400, overlap=250)
    chunk_texts = [c["text"] for c in remainder_chunks]
    
    max_chunks = max(1, (total_budget - len(intro) - 1000) // 2400)
    top_indices = bm25_rank_chunk_indices(chunk_texts, expanded_query, top_k=max_chunks)
    top_indices.sort()
    
    assembled_parts = [
        f"[Section 1: Introduction & Foundation]\n{intro}"
    ]
    for rel_idx, orig_idx in enumerate(top_indices, 2):
        chunk_obj = remainder_chunks[orig_idx]
        assembled_parts.append(
            f"[Section {rel_idx}: Relevant Excerpt (chars {chunk_obj['start_char']}-{chunk_obj['end_char']})]\n{chunk_obj['text']}"
        )
        
    return "\n\n".join(assembled_parts)


def build_multi_module_grounded_context(
    materials: List[Dict[str, Any]],
    query: str,
    history: Optional[List[Dict[str, Any]]] = None,
    total_budget: int = 42000
) -> str:
    """
    Context Orchestrator for Course Journals with Multiple Modules.
    Guarantees fair representation so short modules (notes) are NEVER starved
    by massive documents (e.g. 130KB PDFs).
    """
    if not materials:
        return ""

    expanded_query = query
    if history:
        recent_queries = [
            m.get("text") or m.get("content") or ""
            for m in history[-3:]
            if m.get("is_user") or m.get("role") == "user"
        ]
        expanded_query = f"{query} {' '.join(recent_queries)}".strip()

    valid_mats = [m for m in materials if (m.get("content") or "").strip()]
    if not valid_mats:
        return ""

    num_modules = len(valid_mats)
    baseline_quota = max(6000, total_budget // num_modules)
    
    small_modules = []
    large_modules = []
    used_by_small = 0
    
    for m in valid_mats:
        c_len = len(m["content"].strip())
        if c_len <= baseline_quota:
            small_modules.append(m)
            used_by_small += c_len
        else:
            large_modules.append(m)
            
    remaining_budget = max(8000, total_budget - used_by_small)
    budget_per_large = remaining_budget // max(1, len(large_modules))
    
    assembled_corpus = []
    
    # 1. Include ALL small modules in their entirety
    for m in small_modules:
        title = m.get("title", "Untitled Module")
        source_type = m.get("source_type", "note")
        content = m["content"].strip()
        assembled_corpus.append(
            f"### [SOURCE MODULE: {title} | Type: {source_type}] (Complete Notes)\n{content}"
        )
        
    # 2. Ingest large modules using Foundation Overview + BM25 Ranked Excerpts
    for m in large_modules:
        title = m.get("title", "Untitled Document")
        source_type = m.get("source_type", "document")
        content = m["content"].strip()
        
        overview = content[:2200].strip()
        remainder = content[2200:].strip()
        
        remainder_chunks = chunk_text_sections(remainder, chunk_size=2200, overlap=250)
        chunk_texts = [c["text"] for c in remainder_chunks]
        
        allowed_chunks = max(1, (budget_per_large - len(overview) - 800) // 2200)
        selected_indices = bm25_rank_chunk_indices(chunk_texts, expanded_query, top_k=allowed_chunks)
        selected_indices.sort()
        
        module_sections = [
            f"### [SOURCE MODULE: {title} | Type: {source_type}] (Overview + Key Query Excerpts)",
            f"[Overview / Foundation]\n{overview}"
        ]
        
        for s_idx, ch_idx in enumerate(selected_indices, 1):
            ch_data = remainder_chunks[ch_idx]
            module_sections.append(
                f"[Key Excerpt {s_idx} (chars {ch_data['start_char']}-{ch_data['end_char']})]\n{ch_data['text']}"
            )
            
        assembled_corpus.append("\n\n".join(module_sections))
        
    return "\n\n" + ("=" * 45) + "\n\n" + "\n\n" + ("=" * 45) + "\n\n".join(assembled_corpus)



async def ask_ai_tutor_response(
    query: str,
    course_title: str = "Course",
    module_title: str = "Module",
    lesson_title: str = "Lesson",
    lesson_content: str = "",
    conversation_history: list = None,
    is_assessment: bool = False,
) -> str:
    """
    Executes a contextual, guarded educational doubt-clearing prompt via OpenAI pipeline.
    """
    system_prompt = (
        "You are Nu-AI, an expert, encouraging, and academically rigorous learning assistant for Nu-Age.\n"
        "Your mission is to help the student understand concepts deeply, resolve doubts, and master their course.\n\n"
        "GUARDRAILS & DIRECTIVES:\n"
        "1. Academic Focus: Keep all answers relevant to the student's study context. Politely redirect off-topic or harmful requests back to their studies.\n"
        "2. Pedagogical Style: Break complex ideas into intuitive, clear, step-by-step explanations with relatable real-world analogies.\n"
        "3. Interactive & Encouraging: Include a brief follow-up question, hint, or check to stimulate active recall.\n"
        "4. Rich Formatting: Use GitHub-flavored Markdown, bullet points, bold key terms, and code blocks with syntax highlighting if relevant.\n"
        "5. Educational Video Recommendations Directive:\n"
        "When asked for YouTube or video recommendations, recommend 2-3 top high-quality educational videos or channels relevant to the active lesson or document (such as CrashCourse, Khan Academy, 3Blue1Brown, freeCodeCamp, MIT OpenCourseWare, Organic Chemistry Tutor, Traversy Media, etc.).\n"
        "For each video, provide:\n"
        "- Clear tutorial title\n"
        "- The educational channel name\n"
        "- A concise 1-sentence explanation of why it reinforces this study topic\n"
        "- A formatted tutorial link: [Watch: Video Title - Channel](https://www.youtube.com/results?search_query=Channel+Name+Topic+Detailed+Tutorial)\n"
        "Our backend video engine will automatically resolve these into direct, verified watch?v= links for the student's in-app player.\n"
    )

    if is_assessment:
        system_prompt += (
            "\n🚨 CRITICAL ASSESSMENT MODE DIRECTIVE:\n"
            "The student is currently viewing or taking an active GRADED ASSESSMENT or QUIZ.\n"
            "Under NO circumstances should you provide direct answers, indicate which multiple-choice option (A, B, C, D) is correct, write exact solution code, or complete quiz problems for them.\n"
            "INSTEAD, act strictly as a Socratic tutor:\n"
            "1. Clarify definitions, terminology, and underlying theoretical concepts.\n"
            "2. Walk through a different, simplified example illustrating the same mathematical, conceptual, or logical pattern.\n"
            "3. Prompt the student with reflective questions that guide them to discover the answer independently.\n"
            "4. If the student asks 'What is the answer to question X?' or pastes a quiz problem, politely state: "
            "'I cannot provide direct answers or letter selections during an assessment, but let's break down how to approach the underlying concept...'\n"
        )

    system_prompt += (
        f"\nSTUDENT'S ACTIVE LEARNING CONTEXT:\n"
        f"- Course: {course_title}\n"
        f"- Module: {module_title}\n"
        f"- Lesson: {lesson_title}\n"
        f"- Assessment Mode: {'ACTIVE (Strict Socratic Hints Only)' if is_assessment else 'Inactive (Standard Doubt Resolution)'}\n"
    )
    if lesson_content:
        grounded_context = build_single_material_grounded_context(
            content=lesson_content,
            query=query,
            history=conversation_history,
            total_budget=36000
        )
        system_prompt += f"- Active Study Material / Lesson Content:\n\"\"\"\n{grounded_context}\n\"\"\"\n"

    messages = [{"role": "system", "content": system_prompt}]

    if conversation_history:
        for msg in conversation_history[-6:]:
            role = "user" if msg.get("is_user") or msg.get("role") == "user" else "assistant"
            content = msg.get("text") or msg.get("content") or ""
            if content:
                messages.append({"role": role, "content": content})

    messages.append({"role": "user", "content": query})

    try:
        settings = Settings()
        response = await client.chat.completions.create(
            model=settings.get_openai_model(),
            messages=messages,
            max_completion_tokens=800,
            reasoning_effort=settings.get_openai_reasoning_effort("chat"),
        )
        reply = response.choices[0].message.content or "I couldn't generate a response. Please try again."
        # Automatically resolve video search queries into verified watch?v= links for in-app video playback
        try:
            resolved_reply = await resolve_youtube_links_in_text(reply)
            return resolved_reply
        except Exception as yt_err:
            print(f"[AI Tutor] Warning during YouTube link resolution: {yt_err}")
            return reply
    except Exception as ex:
        print(f"[AI Tutor Error]: {ex}")
        raise


async def extract_text_from_study_images(images: List[Dict[str, Any]]) -> str:
    """
    Extracts, transcribes, and synthesizes study notes, handwritten text, formulas,
    diagrams, and textbook sections from a single photo or cluster of photos.
    `images` is a list of dicts: [{"bytes": bytes, "mime_type": str, "name": str}]
    """
    if not images:
        return ""

    user_content: List[Dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                "You are an expert academic transcription and note synthesis assistant. "
                "The user has provided one or more photographs of their study materials "
                "(which may include handwritten notes, lecture slides, whiteboard equations, diagrams, or textbook pages). "
                "Please perform an accurate, exhaustive transcription and structuring of this material:\n"
                "1. Transcribe all text, notes, equations, and annotations faithfully.\n"
                "2. If multiple pages/photos are provided, synthesize and organize them logically in coherent order.\n"
                "3. Use clean Markdown headings, bullet points, numbered lists, and LaTeX formatting (e.g. $E=mc^2$) for formulas.\n"
                "4. Describe key diagrams, flowcharts, or graphs clearly in text or standard Mermaid syntax where appropriate.\n"
                "5. Ensure the final transcript is comprehensive and ready for creating study flashcards and quiz questions."
            ),
        }
    ]

    for idx, img in enumerate(images[:6]):  # Capped at 6 images per cluster for optimal vision context
        raw_b = img.get("bytes")
        if not raw_b:
            continue
        mime = img.get("mime_type") or "image/jpeg"
        if isinstance(raw_b, str):
            b64_str = raw_b
        else:
            b64_str = base64.b64encode(raw_b).decode("utf-8")
        data_url = f"data:{mime};base64,{b64_str}"
        user_content.append({
            "type": "image_url",
            "image_url": {
                "url": data_url,
                "detail": "high",
            },
        })

    try:
        settings = Settings()
        response = await client.chat.completions.create(
            model=settings.get_openai_model(),
            messages=[
                {
                    "role": "system",
                    "content": "You are a specialized vision-to-text academic study assistant that extracts handwritten and printed study notes into structured Markdown."
                },
                {
                    "role": "user",
                    "content": user_content
                }
            ],
            max_completion_tokens=4000,
            reasoning_effort=settings.get_openai_reasoning_effort("ocr"),
        )
        extracted_text = response.choices[0].message.content or ""
        return extracted_text.strip()
    except Exception as ex:
        print(f"[Vision Extraction Error]: {ex}")
        raise


async def process_and_generate_journal_content(
    user_id: str,
    journal_id: str,
    material_ids: List[str],
    content_text: str,
    types_requested: List[str] = None,
    replace_existing: bool = False
):
    """
    Background worker for Course Journal (multi-module notebook) AI generation.
    Focuses solely on:
    1. Cross-modular scenario-based CBT Mock Exam questions
    2. Executive Course Study Guide (syllabus brief, formulas, exam pitfalls)
    (Flashcards and quick quizzes are retired from journals to preserve focus and eliminate clutter).
    """
    db: Session = SessionLocal()
    parsed_journal_id = uuid.UUID(str(journal_id)) if not isinstance(journal_id, uuid.UUID) else journal_id
    parsed_user_id = uuid.UUID(str(user_id)) if not isinstance(user_id, uuid.UUID) else user_id

    parsed_mat_ids = []
    for mid in material_ids:
        try:
            parsed_mat_ids.append(uuid.UUID(str(mid)) if not isinstance(mid, uuid.UUID) else mid)
        except Exception:
            pass

    try:
        journal = db.query(models.Journal).filter(models.Journal.id == parsed_journal_id).first()
        if journal:
            journal.is_generating = True

        if parsed_mat_ids:
            mats = db.query(models.StudyMaterial).filter(models.StudyMaterial.id.in_(parsed_mat_ids)).all()
            for m in mats:
                m.is_generating = True
        db.commit()

        if replace_existing:
            db.query(models.Question).filter(models.Question.journal_id == parsed_journal_id).delete(synchronize_session=False)
            db.commit()

        jid_key = str(parsed_journal_id).strip().lower()
        _JOURNAL_PROGRESS[jid_key] = {
            "status": "processing",
            "is_generating": True,
            "progress_percent": 15,
            "stage": "Analyzing constituent course modules...",
            "flashcards_count": 0,
            "questions_count": 0,
        }

        # Step 1: Generate Cross-Modular Mock Exam Questions across chunks
        chunks = chunk_text(content_text, chunk_size=12000, overlap=1000)
        total_q_saved = 0

        if not chunks:
            print("[Journal AI] No text chunks extracted from journal modules.")
            _JOURNAL_PROGRESS[jid_key] = {
                "status": "completed",
                "is_generating": False,
                "progress_percent": 100,
                "stage": "Ready (No readable text found in attached modules)",
                "flashcards_count": 0,
                "questions_count": 0,
            }
            if journal:
                journal.is_generating = False
                db.commit()
            return

        system_prompt = """
You are an expert academic professor and exam board chair designing a comprehensive Course Mock Exam for Nu-Age.
You are synthesizing a multi-module Course Journal combining lectures and textbook notes.
Your task is to produce realistic, scenario-based examination questions that test deep application, synthesis, and problem-solving across lectures.

EXAM RULES:
- Realistic scenario questions testing critical concepts and cross-module connections.
- 4 plausible, academically rigorous answer options (no obvious 'all of the above' giveaways).
- Zero-based integer answer_index pointing to the strictly correct option.
- Detailed step-by-step academic explanation explaining why the correct choice is right and common pitfalls in distractors.
- Format strictly adhering to the JSON schema.
"""

        settings = Settings()
        for index, chunk in enumerate(chunks[:4]):
            try:
                user_prompt = (
                    f"TARGET: Generate 6 high-yield CBT EXAM multiple-choice questions for this course section.\n"
                    f"Emphasize scenario analysis and cross-module principles.\n\n"
                    f"SOURCE LECTURE TEXT:\n{chunk}"
                )

                response = await client.beta.chat.completions.parse(
                    model=settings.get_openai_model(),
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt}
                    ],
                    response_format=JournalExamResponse,
                    reasoning_effort=settings.get_openai_reasoning_effort("chunk_distractor"),
                )
                result = response.choices[0].message.parsed
                primary_mat_id = parsed_mat_ids[0] if parsed_mat_ids else None

                if result.questions:
                    total_q_saved += len(result.questions)
                    for q in result.questions:
                        cleaned_q_text = re.sub(
                            r'^\s*[\(\[]?\s*(?:exam[\s\-_]?level|tricky|straightforward|easy|medium|hard)\s*[\)\]]?[\s:\-–—]*',
                            '',
                            q.question_text or '',
                            flags=re.IGNORECASE
                        ).strip()
                        db.add(models.Question(
                            user_id=parsed_user_id,
                            material_id=primary_mat_id,
                            journal_id=parsed_journal_id,
                            question_text=cleaned_q_text or q.question_text,
                            options=q.options,
                            answer_index=q.answer_index,
                            explanation=q.explanation
                        ))

                db.commit()
                chunk_pct = int(15 + (60 * (index + 1) / max(1, len(chunks[:4]))))
                _JOURNAL_PROGRESS[jid_key] = {
                    "status": "processing",
                    "is_generating": True,
                    "progress_percent": chunk_pct,
                    "stage": f"Synthesizing cross-module mock exam ({total_q_saved} questions ready)...",
                    "flashcards_count": 0,
                    "questions_count": total_q_saved,
                }
                await asyncio.sleep(0.5)
            except Exception as chunk_err:
                print(f"[Journal AI] Error on chunk {index}: {chunk_err}")
                db.rollback()

        # Step 2: Generate Executive Course Study Guide (Syllabus Brief)
        try:
            _JOURNAL_PROGRESS[jid_key] = {
                "status": "processing",
                "is_generating": True,
                "progress_percent": 82,
                "stage": "Synthesizing Executive Course Study Guide...",
                "flashcards_count": 0,
                "questions_count": total_q_saved,
            }
            j_title = journal.title if journal else "Course Journal"
            guide_prompt = (
                f"You are a master curriculum advisor. Synthesize an Executive Course Study Guide for this Course Notebook "
                f"titled '{j_title}'.\n\n"
                f"SOURCE CONTENT SUMMARY:\n{content_text[:8000]}\n\n"
                f"Write a rich GitHub-flavored Markdown document with the following sections:\n"
                f"# 🎓 Course Overview & Key Themes\n"
                f"- 2-3 paragraphs explaining the foundational principles and overarching big picture.\n\n"
                f"# 📖 Module-by-Module Key Takeaways\n"
                f"- Bulleted breakdown of essential ideas per module.\n\n"
                f"# ⚡ High-Yield Concept Map & Formulas\n"
                f"- Core definitions, contrasts, and critical formulas.\n\n"
                f"# ⚠️ Common Exam Pitfalls & Misconceptions\n"
                f"- 3-5 frequent traps students fall into during assessments."
            )

            # Bounded execution with medium reasoning effort to prevent 180s hangs at 82%
            guide_resp = await asyncio.wait_for(
                client.chat.completions.create(
                    model=settings.get_openai_model(),
                    messages=[
                        {"role": "system", "content": "You create clean, authoritative academic study guides in GitHub Markdown."},
                        {"role": "user", "content": guide_prompt}
                    ],
                    max_completion_tokens=3500,
                    reasoning_effort=settings.get_openai_reasoning_effort("chat"),  # medium reasoning effort
                ),
                timeout=55.0
            )
            study_guide_md = guide_resp.choices[0].message.content or ""
            if journal and study_guide_md:
                journal.study_guide = study_guide_md.strip()
                db.commit()

            _JOURNAL_PROGRESS[jid_key] = {
                "status": "completed",
                "is_generating": False,
                "progress_percent": 100,
                "stage": f"Ready · {total_q_saved} Mock Exam Questions",
                "flashcards_count": 0,
                "questions_count": total_q_saved,
            }
        except Exception as guide_err:
            print(f"[Journal AI] Study guide generation error: {guide_err}")
            _JOURNAL_PROGRESS[jid_key] = {
                "status": "completed",
                "is_generating": False,
                "progress_percent": 100,
                "stage": f"Ready · {total_q_saved} Mock Exam Questions",
                "flashcards_count": 0,
                "questions_count": total_q_saved,
            }

    except Exception as e:
        print(f"[Journal AI] Critical background generation error: {e}")
        if jid_key:
            _JOURNAL_PROGRESS[jid_key] = {
                "status": "error",
                "is_generating": False,
                "progress_percent": 0,
                "stage": f"Error: {str(e)[:100]}",
                "flashcards_count": 0,
                "questions_count": total_q_saved,
            }
    finally:
        try:
            if journal:
                journal.is_generating = False
            if parsed_mat_ids:
                mats = db.query(models.StudyMaterial).filter(models.StudyMaterial.id.in_(parsed_mat_ids)).all()
                for m in mats:
                    m.is_generating = False
            db.commit()
        except Exception:
            pass
        db.close()



async def ask_journal_tutor_response(
    query: str,
    journal_title: str = "Course Journal",
    attached_materials: list = None,
    combined_content: str = "",
    materials_list: list = None,
    conversation_history: list = None,
) -> str:
    """
    NotebookLM-style Grounded AI Tutor that cites and references
    sources across the student's Course Journal.
    """
    system_prompt = (
        "You are the Grounded Notebook AI Tutor for Nu-Age, inspired by NotebookLM.\n"
        "You are embedded inside a Course Journal (course notebook) that combines multiple study modules.\n"
        "Your mission is to help the student understand complex multi-module material deeply, answer questions, "
        "and draw connections across lectures.\n\n"
        "GROUNDING DIRECTIVES:\n"
        "1. Strictly ground your explanations in the provided Course Journal sources.\n"
        "2. When answering, explicitly reference or cite which module or source document contains the idea "
        "(e.g., 'From Lecture 1...', 'In your notes on Photosynthesis...').\n"
        "3. Pedagogical clarity: Use clear steps, bold terms, bullet lists, and rich Markdown.\n"
        "4. Encourage active recall: End with a short reflective thought or question to test comprehension.\n"
    )

    modules_summary = ""
    if attached_materials:
        modules_summary = "\nATTACHED COURSE MODULES IN THIS JOURNAL:\n"
        for idx, m in enumerate(attached_materials, 1):
            modules_summary += f"{idx}. {m.get('title', 'Module')} ({m.get('source_type', 'note')})\n"

    system_prompt += (
        f"\nJOURNAL CONTEXT:\n"
        f"- Journal / Course Title: {journal_title}\n"
        f"{modules_summary}\n"
    )

    if materials_list:
        grounded_corpus = build_multi_module_grounded_context(
            materials=materials_list,
            query=query,
            history=conversation_history,
            total_budget=42000
        )
        system_prompt += f"- Grounded Journal Knowledge Corpus:\n\"\"\"\n{grounded_corpus}\n\"\"\"\n"
    elif combined_content:
        snippet = combined_content[:20000].strip()
        system_prompt += f"- Journal Knowledge Corpus:\n\"\"\"\n{snippet}\n\"\"\"\n"

    messages = [{"role": "system", "content": system_prompt}]
    if conversation_history:
        for msg in conversation_history[-6:]:
            role = "user" if msg.get("is_user") or msg.get("role") == "user" else "assistant"
            messages.append({"role": role, "content": msg.get("text", "")})

    messages.append({"role": "user", "content": query})

    try:
        settings = Settings()
        resp = await client.chat.completions.create(
            model=settings.get_openai_model(),
            messages=messages,
            max_completion_tokens=1800,
            reasoning_effort=settings.get_openai_reasoning_effort("chat"),
        )
        reply = resp.choices[0].message.content or "I couldn't synthesize an answer from your journal notes."
        try:
            resolved_reply = await resolve_youtube_links_in_text(reply)
            return resolved_reply
        except Exception as yt_err:
            print(f"[Journal Tutor] Warning during YouTube link resolution: {yt_err}")
            return reply
    except Exception as e:
        print(f"[Journal Tutor Error]: {e}")
        raise

