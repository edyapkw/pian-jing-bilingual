#!/usr/bin/env python3
"""Translation QA — verify Chinese→English quality using ModelScope Qwen.

Similar to leeao-bilingual's QA pipeline, tailored for 騙經 (Pian Jing) Bilingual Reader.
Extracts ZH/EN pairs from data/book.json (or index.html), evaluates them using
ModelScope Qwen with criteria aligned with TRANSLATION_GUIDE.md, and saves a scored
JSON report + prints summary statistics.

Usage:
    python scripts/verify_translations.py               # Sample default 50 pairs
    python scripts/verify_translations.py --sample 20   # Sample 20 pairs
    python scripts/verify_translations.py --all         # Score all pairs in the book
    python scripts/verify_translations.py --resume      # Skip already-scored pairs
    python scripts/verify_translations.py --category c01 # Score pairs in category c01
    python scripts/verify_translations.py --notes-only  # Focus on author commentary (按語)
    python scripts/verify_translations.py --output report.json

API credentials are loaded from .env in the project root.
"""
from __future__ import annotations

import argparse
import html as html_lib
import json
import os
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# Ensure UTF-8 output on Windows terminals to prevent charmap UnicodeEncodeErrors
if sys.platform == "win32" and hasattr(sys.stdout, "buffer"):
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# Optional requests library, fall back to urllib
try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False


class InsufficientBalanceError(RuntimeError):
    """Raised when ModelScope balance is exhausted."""
    pass


# ---------------------------------------------------------------------------
# Config / .env loader
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[1]


def load_dotenv(env_file=None):
    """Load KEY=VALUE pairs from .env without overriding existing environment variables."""
    path = env_file or (ROOT / ".env")
    if not Path(path).is_file():
        return
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        if key and key not in os.environ:
            os.environ[key] = value


load_dotenv()

MODELSCOPE_SDK_TOKEN = (
    os.environ.get("MODELSCOPE_SDK_TOKEN") or os.environ.get("MODELSCOPE_API_KEY") or ""
).strip()
MODELSCOPE_BASE_URL = os.environ.get(
    "MODELSCOPE_BASE_URL", "https://api-inference.modelscope.ai/v1"
).rstrip("/")
MODELSCOPE_MODEL = os.environ.get("MODELSCOPE_MODEL", "Qwen/Qwen3.5-35B-A3B").strip()

DEFAULT_SAMPLE = int(os.environ.get("QA_SAMPLE", "50"))
DEFAULT_DELAY = float(os.environ.get("QA_DELAY", "1.0"))
DEFAULT_REPORT = ROOT / os.environ.get("QA_REPORT", "translation_qa_report.json")
DEFAULT_LIVE_REPORT = ROOT / "translation_qa_report.live.json"
DEFAULT_ISSUES_MD = ROOT / os.environ.get("QA_ISSUES_MD", "TRANSLATION_ISSUES.md")
DEFAULT_DATA_BOOK = ROOT / "data" / "book.json"
DEFAULT_INDEX_HTML = ROOT / "index.html"


# ---------------------------------------------------------------------------
# Pair extraction
# ---------------------------------------------------------------------------

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def strip_html(html_text: str) -> str:
    text = TAG_RE.sub("", html_text)
    text = html_lib.unescape(text).replace("\xa0", " ")
    return WS_RE.sub(" ", text).strip()


def extract_pairs_from_json(book_path: Path) -> list[dict]:
    """Extract all ZH/EN pairs directly from data/book.json."""
    data = json.loads(book_path.read_text(encoding="utf-8"))
    pairs = []

    for cat in data.get("categories", []):
        cat_id = cat.get("id", "")
        cat_zh = cat.get("title_zh", "")
        cat_en = cat.get("title_en", "")

        for i, story in enumerate(cat.get("stories", [])):
            sid = f"{cat_id}-s{i:02d}"
            title_zh = story.get("title_zh", "").strip()
            title_en = story.get("title_en", "").strip()

            if title_zh and title_en:
                pairs.append({
                    "pair_type": "pair-entry-title",
                    "category_id": cat_id,
                    "category_title": f"{cat_zh} {cat_en}".strip(),
                    "story_id": sid,
                    "story_title": title_zh,
                    "paragraph_index": 0,
                    "kind": "title",
                    "zh": title_zh,
                    "en": title_en,
                })

            for p_idx, para in enumerate(story.get("paragraphs", []), 1):
                zh = (para.get("zh") or "").strip()
                en = (para.get("en") or "").strip()
                kind = para.get("kind", "body")
                pair_type = "pair-note" if kind == "note" else "pair-body"

                if not zh or not en or (len(zh) < 2 and len(en) < 2):
                    continue

                pairs.append({
                    "pair_type": pair_type,
                    "category_id": cat_id,
                    "category_title": f"{cat_zh} {cat_en}".strip(),
                    "story_id": sid,
                    "story_title": title_zh,
                    "paragraph_index": p_idx,
                    "kind": kind,
                    "zh": zh,
                    "en": en,
                })

    return pairs


def extract_pairs_from_html(html_path: Path) -> list[dict]:
    """Fallback extractor from index.html using regex, compatible with leeao-bilingual."""
    text = html_path.read_text(encoding="utf-8")

    # Match chapter and section headings
    SEC_RE = re.compile(r'<section[^>]*id="([^"]+)"[^>]*>.*?<h2>(.*?)</h2>', re.DOTALL)
    section_spans = []
    for m in SEC_RE.finditer(text):
        section_spans.append((m.start(), m.group(1), strip_html(m.group(2))))

    def section_at(pos):
        best = ("", "")
        for start, sec_id, sec_title in section_spans:
            if start <= pos:
                best = (sec_id, sec_title)
        return best

    PAIR_RE = re.compile(
        r'<div class="pair\s*([^"]*)">\s*'
        r'<div class="col zh">(.*?)</div>\s*'
        r'<div class="col en">(.*?)</div>\s*'
        r'</div>',
        re.DOTALL,
    )

    pairs = []
    for idx, m in enumerate(PAIR_RE.finditer(text)):
        pair_type = m.group(1).strip() or "pair-body"
        zh = strip_html(m.group(2)).strip()
        en = strip_html(m.group(3)).strip()
        if not zh or not en or (len(zh) < 2 and len(en) < 2):
            continue
        sec_id, sec_title = section_at(m.start())
        kind = "note" if "note" in pair_type else ("title" if "title" in pair_type else "body")
        pairs.append({
            "pair_type": pair_type,
            "category_id": sec_id,
            "category_title": sec_title,
            "story_id": "",
            "story_title": "",
            "paragraph_index": idx,
            "kind": kind,
            "zh": zh,
            "en": en,
        })
    return pairs


# ---------------------------------------------------------------------------
# Qwen Evaluation Prompt & Client
# ---------------------------------------------------------------------------

QA_SYSTEM = """\
You are a professional Chinese-English translation quality evaluator specialized in classical and late-Ming vernacular Chinese literature (specifically Zhang Yingyu's 《騙經》/《杜騙新書》 Book of Swindlers).

The project style guide (TRANSLATION_GUIDE.md) establishes these core translation principles:
1. "Meaning-first study crib" — accurate, plain, natural English to read alongside the Chinese; translate meaning rather than word order.
2. Ming vernacular idiom:
   - 脫 / 脫去 means "get away with / make off with / cheat out of" (NOT literal "strip").
   - 棍 refers to "swindler / con man / sharp / trickster / crook" (avoid robotic overuse).
   - 按 / 吾觀 commentary is moral commentary with a direct, wry voice (not stiff "Note: I observe").
   - 江湖 means "the road / traveling merchants / drifting life" (NOT literal "rivers and lakes").
   - 高手 means "real master / top hand / pro" (NOT "high hand").
   - 兩 / 銀 uses "taels" for 兩 and "pure/fineness" for 成色.
   - 緞 is heavy luxury "silk" (not modern shiny "satin").
3. Pinyin & Romanization accuracy:
   - Verify that all Chinese personal names, place names, and parenthetical Ming terms (e.g. lizhang, jiashou, xiucai, jinshi, toutuo, piaobai, tiesui, baoxiao, cheke, daomao, tiansha, miao) use accurate standard Hanyu Pinyin (correct syllable spelling, word grouping, and heteronym reading).
   - Common nouns and units with clear English equivalents (e.g. 兩 -> taels, 斤 -> catties, 尺 -> feet) should be translated rather than left as raw pinyin (standard Ming units like qian, fen, shi, mu, li are acceptable).
4. Known Ming woodblock misprints emended for plot coherence (do NOT penalize these verified emendations):
   - In cat-21-s01, 鐵容僧道人入見 is a woodblock corruption of 莫容僧道人入見 ("Do not allow any monks or Daoists to come in and see him", isolating the fasting monk so he begs the jailer for food).
   - In cat-18-s04, 賂曰 is a woodblock corruption of 向曰 ("Xiang replied").
   - In cat-16-s03, 海軍家 is a woodblock corruption of 潘家/合家 ("Everyone in the Pan household").
5. Do not penalize natural idioms that convey the true Ming meaning faithfully.

Given a Chinese source segment and its English translation, evaluate the quality.

Output ONLY valid JSON (no markdown fences, no commentary outside JSON) with this exact shape:
{
  "score": <integer 1-10>,
  "accuracy": <integer 1-10>,
  "fluency": <integer 1-10>,
  "issues": ["list of specific issues, or empty array"],
  "suggestion": "improved English translation, or empty string if score >= 9"
}

Scoring guide (score):
  10 — Perfect. Accurate, fluent, captures Ming meaning and register.
  8-9 — Very good. Faithful, natural, minor style preference only.
  6-7 — Good but has a noticeable issue (awkward phrasing, slight distortion, literalism).
  4-5 — Acceptable but has a real error, omission, or stiff calque.
  2-3 — Poor. Significant mistranslation, hallucination, or wrong meaning.
  1   — Completely wrong or unrelated.
"""


def _post_json(url: str, payload: dict, headers: dict, timeout: int = 60) -> tuple[int, str]:
    """Execute HTTP POST with JSON body via requests or urllib."""
    if HAS_REQUESTS:
        r = requests.post(url, json=payload, headers=headers, timeout=(10, timeout))
        return r.status_code, r.text

    # Urllib fallback
    data_bytes = json.dumps(payload).encode("utf-8")
    req = Request(url, data=data_bytes, headers=headers, method="POST")
    try:
        with urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, body
    except HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        return e.code, body
    except URLError as e:
        raise RuntimeError(f"Network error connecting to {url}: {e.reason}") from e


def _extract_json(text: str) -> dict:
    """Robust JSON extraction from LLM response with fallback repair for truncation."""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
        text = text.strip()

    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        text = m.group(0)

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Heuristic auto-repair if output was cut off mid-string
        repaired = text.strip()
        if not repaired.endswith("}"):
            if repaired.count('"') % 2 != 0:
                repaired += '"'
            if not repaired.endswith("}"):
                repaired += "}"
        return json.loads(repaired)


def _validate_qa(data: dict) -> dict:
    """Validate and sanitize QA response fields."""
    score = int(data.get("score", 7))
    score = max(1, min(10, score))

    accuracy = int(data.get("accuracy", score))
    accuracy = max(1, min(10, accuracy))

    fluency = int(data.get("fluency", score))
    fluency = max(1, min(10, fluency))

    issues = data.get("issues")
    if not isinstance(issues, list):
        issues = [str(issues)] if issues else []
    issues = [str(x).strip() for x in issues if str(x).strip()]

    suggestion = str(data.get("suggestion", "")).strip()

    return {
        "score": score,
        "accuracy": accuracy,
        "fluency": fluency,
        "issues": issues,
        "suggestion": suggestion,
    }


def qa_pair(
    zh: str,
    en: str,
    kind: str = "body",
    model: str | None = None,
    context_header: str = "",
) -> dict:
    """Score one ZH/EN pair via ModelScope Qwen (with optional story context)."""
    prefix = f"{context_header}\n\nScore ONLY this target segment:\n" if context_header else ""
    user_msg = f"{prefix}Segment Type: {kind}\n\nChinese: {zh}\n\nEnglish translation: {en}"
    return chat_json(QA_SYSTEM, user_msg, _validate_qa, model=model)


QA_BATCH_SYSTEM = """\
You are a professional Chinese-English translation quality evaluator specialized in classical and late-Ming vernacular Chinese literature (specifically Zhang Yingyu's 《騙經》/《杜騙新書》 Book of Swindlers).

Apply these core evaluation principles from TRANSLATION_GUIDE.md:
1. "Meaning-first study crib" — accurate, plain, natural English to read alongside the Chinese; translate meaning rather than stiff literal word order.
2. Ming vernacular idiom:
   - 脫 / 脫去 means "get away with / make off with / cheat out of" (NOT literal "strip").
   - 棍 refers to "swindler / con man / sharp / trickster / crook".
   - 按 / 吾觀 commentary is moral commentary with a direct, wry voice (not stiff "Note: I observe").
   - 江湖 means "the road / traveling merchants / drifting life" (NOT literal "rivers and lakes").
   - 高手 means "real master / top hand / pro" (NOT "high hand").
   - 兩 / 銀 uses "taels" for 兩 and "pure/fineness" for 成色; 緞 is "silk" (not "satin").
3. Pinyin & Romanization accuracy:
   - Verify all personal names, place names, and parenthetical Ming terms use accurate standard Hanyu Pinyin (spelling, word grouping, heteronym reading).
   - Common nouns/units (兩 -> taels, 斤 -> catties, 尺 -> feet) should be translated; standard Ming units (qian, fen, shi, mu, li) are acceptable.
4. Known Ming woodblock misprints emended for plot coherence (do NOT penalize):
   - cat-21-s01: 鐵容僧道人入見 = 莫容 ("Do not allow any monks or Daoists to come in and see him").
   - cat-18-s04: 賂曰 = 向曰 ("Xiang replied").
   - cat-16-s03: 海軍家 = 潘家/合家 ("Everyone in the Pan household").
5. Use `context_prev` / `context_next` ONLY to resolve pronouns, kinship roles, and plot continuity; score ONLY each item's `zh` and `en`.

For every item in the input `items` array, evaluate quality and output ONLY valid JSON (no markdown fences) with this exact shape:
{
  "results": [
    {
      "id": <exact integer id from input>,
      "score": <integer 1-10>,
      "accuracy": <integer 1-10>,
      "fluency": <integer 1-10>,
      "issues": ["concise specific issue 1"],
      "suggestion": "improved English translation ONLY if score <= 8, otherwise empty string"
    }
  ]
}

Scoring guide:
  10 — Perfect. Accurate, fluent, captures Ming meaning and register.
  8-9 — Very good. Faithful, natural, minor style preference only.
  6-7 — Noticeable issue (awkward phrasing, slight distortion, minor omission, or pinyin slip).
  4-5 — Real error, omission, wrong kinship/pronoun role, or stiff calque.
  1-3 — Significant mistranslation, hallucination, or wrong meaning.
"""


def _clip_context_snippet(text: str, limit: int = 220) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "… [excerpt]"


def _build_pair_context_fields(pair: dict, all_pairs: list[dict]) -> tuple[str, str]:
    """Return (prev_snippet, next_snippet) within the same story."""
    prev_snip = ""
    next_snip = ""
    idx_in_all = next(
        (
            k
            for k, cand in enumerate(all_pairs)
            if cand.get("story_id") == pair.get("story_id")
            and cand.get("paragraph_index") == pair.get("paragraph_index")
        ),
        None,
    )
    if idx_in_all is not None:
        if idx_in_all > 0 and all_pairs[idx_in_all - 1].get("story_id") == pair.get("story_id"):
            p = all_pairs[idx_in_all - 1]
            prev_snip = f"[{p.get('kind')}] ZH: {_clip_context_snippet(p['zh'])} | EN: {_clip_context_snippet(p['en'])}"
        if idx_in_all + 1 < len(all_pairs) and all_pairs[idx_in_all + 1].get("story_id") == pair.get("story_id"):
            n = all_pairs[idx_in_all + 1]
            next_snip = f"[{n.get('kind')}] ZH: {_clip_context_snippet(n['zh'])} | EN: {_clip_context_snippet(n['en'])}"
    return prev_snip, next_snip


def _validate_qa_batch(data: dict, expected_count: int) -> dict[int, dict]:
    raw_results = data.get("results")
    if not isinstance(raw_results, list) or not raw_results:
        raise ValueError("Missing or empty 'results' array in batch QA response")
    by_id: dict[int, dict] = {}
    for pos, item in enumerate(raw_results):
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id", pos)
        try:
            item_id = int(raw_id)
        except (TypeError, ValueError):
            item_id = pos
        if 0 <= item_id < expected_count and item_id not in by_id:
            by_id[item_id] = _validate_qa(item)
    if not by_id:
        raise ValueError("No valid scored items in batch QA response")
    return by_id


def qa_batch(
    batch_pairs: list[dict],
    all_pairs: list[dict],
    model: str | None = None,
) -> list[dict]:
    """Score a batch of ZH/EN pairs in one Qwen request, with single-pair fallback for any dropped item."""
    payload_items = []
    for idx, pair in enumerate(batch_pairs):
        prev_snip, next_snip = _build_pair_context_fields(pair, all_pairs)
        entry = {
            "id": idx,
            "story": f"{pair.get('story_id', '')} {pair.get('story_title', '')}".strip(),
            "kind": pair.get("kind", "body"),
            "zh": pair["zh"],
            "en": pair["en"],
        }
        if prev_snip:
            entry["context_prev"] = prev_snip
        if next_snip:
            entry["context_next"] = next_snip
        payload_items.append(entry)

    user_msg = json.dumps({"items": payload_items}, ensure_ascii=False)
    scored_by_id: dict[int, dict] = {}
    try:
        scored_by_id = chat_json(
            QA_BATCH_SYSTEM,
            user_msg,
            lambda d: _validate_qa_batch(d, len(batch_pairs)),
            model=model,
            max_tokens=4096,
        )
    except InsufficientBalanceError:
        raise
    except Exception as batch_err:
        print(f"  [Batch fallback to single-pair scoring due to: {batch_err}]", file=sys.stderr)

    merged: list[dict] = []
    for idx, pair in enumerate(batch_pairs):
        if idx in scored_by_id:
            qa = scored_by_id[idx]
        else:
            prev_snip, next_snip = _build_pair_context_fields(pair, all_pairs)
            ctx_parts = [f"Story: {pair.get('story_title', '')} ({pair.get('story_id', '')})"]
            if prev_snip:
                ctx_parts.append(f"Context — previous segment (do not score): {prev_snip}")
            if next_snip:
                ctx_parts.append(f"Context — next segment (do not score): {next_snip}")
            qa = qa_pair(
                pair["zh"],
                pair["en"],
                kind=pair.get("kind", "body"),
                model=model,
                context_header="\n".join(ctx_parts),
            )
        merged.append({**pair, **qa})
    return merged


def chat_json(
    system: str,
    user_msg: str,
    validate,
    model: str | None = None,
    max_tokens: int = 2048,
) -> dict:
    """Send one chat request to ModelScope and return validate(parsed_json).

    Retries on network errors, rate limits, empty output and invalid JSON.
    Raises InsufficientBalanceError immediately when the balance is exhausted.
    """
    if not MODELSCOPE_SDK_TOKEN:
        raise RuntimeError(
            "Missing MODELSCOPE_SDK_TOKEN. Add it to .env:\n"
            "  MODELSCOPE_SDK_TOKEN=ms-xxxx\n"
            "Get a token at https://www.modelscope.ai/my/myaccesstoken"
        )

    payload = {
        "model": model or MODELSCOPE_MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_msg},
        ],
        "temperature": 0.1,
        "max_tokens": max_tokens,
        "stream": False,
        "response_format": {"type": "json_object"},
        "enable_thinking": False,
    }
    headers = {
        "Authorization": f"Bearer {MODELSCOPE_SDK_TOKEN}",
        "Content-Type": "application/json",
    }
    url = f"{MODELSCOPE_BASE_URL}/chat/completions"

    last_err = None
    for attempt in range(6):
        try:
            status_code, response_text = _post_json(url, payload, headers, timeout=60)
        except Exception as e:
            last_err = e
            time.sleep(2 ** attempt)
            continue

        if status_code >= 400:
            if "insufficient" in response_text.lower() or "balance" in response_text.lower():
                raise InsufficientBalanceError(f"ModelScope HTTP {status_code}: {response_text[:300]}")

            if status_code in (429, 502, 503, 504):
                # Generous exponential backoff for rate limits (8s, 16s, 32s, 64s...)
                wait = 8 * (2 ** min(attempt, 3))
                print(f"  [Rate limit HTTP {status_code}, backing off for {wait}s (attempt {attempt+1}/6)]", file=sys.stderr)
                time.sleep(wait)
                continue

            raise RuntimeError(f"ModelScope HTTP {status_code}: {response_text[:400]}")

        try:
            data = json.loads(response_text)
            content = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as e:
            raise RuntimeError(f"Unexpected response payload: {response_text[:300]}") from e

        if not content.strip():
            last_err = RuntimeError("Empty content returned")
            time.sleep(2 ** attempt)
            continue

        try:
            parsed = _extract_json(content)
            return validate(parsed)
        except (ValueError, json.JSONDecodeError) as e:
            last_err = e
            time.sleep(2 ** attempt)

    raise RuntimeError(f"Failed to score pair after 6 attempts: {last_err}")


# ---------------------------------------------------------------------------
# Runner and Reporting
# ---------------------------------------------------------------------------

def _pair_key(item: dict) -> str:
    return f"{item.get('category_id', '')}__{item.get('story_id', '')}__{item.get('zh', '')[:50]}"


def _top_issues(issues: list, n: int = 10) -> list[dict]:
    counts: dict[str, int] = {}
    for issue in issues:
        key = str(issue).strip().lower()
        if key:
            counts[key] = counts.get(key, 0) + 1
    return [
        {"issue": k, "count": v}
        for k, v in sorted(counts.items(), key=lambda x: -x[1])[:n]
    ]


def _save_markdown_issues(results: list[dict], path: Path, model: str):
    """Write an actionable Markdown document listing all flagged translation issues and suggestions."""
    scored = [r for r in results if "score" in r]
    if not scored:
        return
    scores = [r["score"] for r in scored]
    accuracy = [r.get("accuracy", r["score"]) for r in scored]
    fluency = [r.get("fluency", r["score"]) for r in scored]
    all_issues = [issue for r in scored for issue in r.get("issues", [])]
    # Filter for segments with issues or score <= 7
    problem_pairs = [r for r in scored if r["score"] <= 7 or r.get("issues")]

    lines = [
        "# 騙經 (Pian Jing) Translation QA — Issues & Feedback Report",
        "",
        f"- **Evaluator Model**: `{model}`",
        f"- **Total Scored**: {len(scored)} segments",
        f"- **Average Overall Score**: {sum(scores)/len(scores):.2f} / 10",
        f"- **Average Accuracy**: {sum(accuracy)/len(accuracy):.2f} / 10",
        f"- **Average Fluency**: {sum(fluency)/len(fluency):.2f} / 10",
        f"- **Flagged Segments (Score <= 6)**: {len([r for r in scored if r['score'] <= 6])}",
        f"- **Total Segments with Notes/Issues**: {len(problem_pairs)}",
        "",
        "## Top Recurring Issues",
        "",
    ]

    top = _top_issues(all_issues, n=20)
    if top:
        for item in top:
            lines.append(f"- **({item['count']}x)** {item['issue']}")
    else:
        lines.append("No common issues recorded.")
    lines.extend(["", "---", "", "## Flagged Translation Issues & Recommendations", ""])

    if not problem_pairs:
        lines.append("No translation issues found. All scored segments are 8/10 or higher with zero reported issues.")
    else:
        for idx, r in enumerate(sorted(problem_pairs, key=lambda x: (x["score"], x.get("accuracy", 10))), 1):
            cat = r.get("category_title") or r.get("category_id", "")
            sid = r.get("story_id", "")
            stitle = r.get("story_title", "")
            kind = r.get("kind", "body")
            score = r["score"]
            acc = r.get("accuracy", score)
            flu = r.get("fluency", score)

            lines.append(f"### {idx}. [{score}/10] {cat} — {stitle} ({sid}) `[{kind}]`")
            lines.append(f"- **Score**: **{score}/10** (Accuracy: **{acc}/10**, Fluency: **{flu}/10**)")
            lines.append("- **Chinese Source**:")
            lines.append(f"  > {r['zh']}")
            lines.append("- **Current English**:")
            lines.append(f"  > {r['en']}")
            if r.get("issues"):
                lines.append("- **Identified Issues**:")
                for issue in r["issues"]:
                    lines.append(f"  - {issue}")
            if r.get("suggestion"):
                lines.append("- **Recommended Revision**:")
                lines.append(f"  > {r['suggestion']}")
            lines.append("")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _save_report(
    results: list[dict],
    path: Path,
    model: str,
    issues_path: Path | None = None,
    write_issues: bool = True,
):
    scored = [r for r in results if "score" in r]
    scores = [r["score"] for r in scored]
    accuracy = [r.get("accuracy", r["score"]) for r in scored]
    fluency = [r.get("fluency", r["score"]) for r in scored]
    all_issues = [issue for r in scored for issue in r.get("issues", [])]
    flagged = [r for r in scored if r["score"] <= 6]

    report = {
        "model": model,
        "total_pairs_scored": len(scored),
        "errors": len(results) - len(scored),
        "summary": {
            "avg_score": round(sum(scores) / len(scores), 2) if scores else 0,
            "avg_accuracy": round(sum(accuracy) / len(accuracy), 2) if accuracy else 0,
            "avg_fluency": round(sum(fluency) / len(fluency), 2) if fluency else 0,
            "score_distribution": {str(s): scores.count(s) for s in range(1, 11)},
            "flagged_count": len(flagged),
            "common_issues": _top_issues(all_issues),
        },
        "flagged_pairs": [
            {
                "category_id": r.get("category_id"),
                "story_id": r.get("story_id"),
                "story_title": r.get("story_title"),
                "kind": r.get("kind"),
                "score": r["score"],
                "accuracy": r.get("accuracy"),
                "fluency": r.get("fluency"),
                "zh": r["zh"],
                "en": r["en"],
                "issues": r.get("issues", []),
                "suggestion": r.get("suggestion", ""),
            }
            for r in sorted(flagged, key=lambda x: x["score"])
        ],
        "results": results,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write("\n")

    # Also save human-readable Markdown issues file
    if write_issues:
        target_issues_path = issues_path or (path.parent / "TRANSLATION_ISSUES.md")
        _save_markdown_issues(results, target_issues_path, model)


def _print_summary(results: list[dict]):
    scored = [r for r in results if "score" in r]
    if not scored:
        print("\nNo pairs were scored successfully.")
        return
    scores = [r["score"] for r in scored]
    flagged = [r for r in scored if r["score"] <= 6]
    print(
        f"\n{'='*64}\n"
        f"TRANSLATION QA SUMMARY\n"
        f"{'='*64}\n"
        f"  Total pairs scored : {len(scored)}\n"
        f"  Average Score      : {sum(scores)/len(scores):.2f}/10\n"
        f"  Average Accuracy   : {sum(r.get('accuracy', r['score']) for r in scored)/len(scored):.2f}/10\n"
        f"  Average Fluency    : {sum(r.get('fluency', r['score']) for r in scored)/len(scored):.2f}/10\n"
        f"  Flagged (<=6/10)   : {len(flagged)} ({100*len(flagged)//len(scored)}%)\n"
    )
    if flagged:
        print("  Top flagged items:")
        for r in sorted(flagged, key=lambda x: x["score"])[:5]:
            zh_preview = r["zh"][:50].replace("\n", " ")
            en_preview = r["en"][:50].replace("\n", " ")
            print(f"    [{r['score']}/10] ({r.get('kind', 'body')}) {zh_preview} -> {en_preview}")
            if r.get("issues"):
                print(f"           Issues: {'; '.join(r['issues'][:2])}")
            if r.get("suggestion"):
                print(f"           Suggestion: {r['suggestion'][:80]}")


def _compute_pair_risk_score(pair: dict) -> int:
    """Heuristic complexity/risk score to prioritize substantive body & note segments."""
    kind = pair.get("kind", "body")
    zh = pair.get("zh", "")
    en = pair.get("en", "")
    pts = 0
    if kind == "body":
        pts += 300
    elif kind == "note":
        pts += 260
    else:
        pts += 20  # short titles last unless explicitly sampled
    pts += min(len(zh), 500)
    # Dialogue & nested quotes
    pts += zh.count("「") * 12 + zh.count("“") * 12 + en.count("'") * 10
    # Parenthetical romanization/pinyin terms or Ming units/titles
    if re.search(r"\([a-z]{3,}\)", en):
        pts += 80
    if re.search(r"[兩銀錢緞絹紋絲縣府官衙僧道妓嬸姆翁]", zh):
        pts += 40
    return pts


def _prioritize_pairs_across_categories(pairs: list[dict], count: int) -> list[dict]:
    """Select `count` high-complexity body/note pairs balanced across all 24 categories,
    preserving story order within each category so adjacent context flows naturally."""
    by_cat: dict[str, list[tuple[int, int, dict]]] = {}
    for orig_idx, p in enumerate(pairs):
        cid = p.get("category_id", "")
        by_cat.setdefault(cid, []).append((_compute_pair_risk_score(p), orig_idx, p))

    for cid in by_cat:
        by_cat[cid].sort(key=lambda t: (-t[0], t[1]))

    selected_indices: set[int] = set()
    cat_ids = sorted(by_cat.keys())
    round_idx = 0
    while len(selected_indices) < min(count, len(pairs)):
        added_any = False
        for cid in cat_ids:
            bucket = by_cat[cid]
            if round_idx < len(bucket):
                _, orig_idx, _ = bucket[round_idx]
                selected_indices.add(orig_idx)
                added_any = True
                if len(selected_indices) >= count:
                    break
        if not added_any:
            break
        round_idx += 1

    # Return in natural book/story order so contiguous segments share batch context
    return [pairs[idx] for idx in sorted(selected_indices)]


def _merge_live_into_master_report(
    live_results: list[dict],
    all_pairs: list[dict],
    master_report_path: Path,
    issues_path: Path,
    model: str,
) -> None:
    """Update master translation_qa_report.json and TRANSLATION_ISSUES.md with fresh live results."""
    master_by_key: dict[str, dict] = {}
    if master_report_path.is_file():
        try:
            prev_master = json.loads(master_report_path.read_text(encoding="utf-8"))
            for item in prev_master.get("results", []):
                if "score" in item:
                    master_by_key[_pair_key(item)] = item
        except Exception:
            pass

    for item in live_results:
        if "score" in item:
            master_by_key[_pair_key(item)] = item

    ordered_results: list[dict] = []
    seen_keys: set[str] = set()
    for p in all_pairs:
        k = _pair_key(p)
        if k in master_by_key:
            ordered_results.append(master_by_key[k])
            seen_keys.add(k)
    for k, item in master_by_key.items():
        if k not in seen_keys:
            ordered_results.append(item)

    if ordered_results:
        _save_report(ordered_results, master_report_path, model, issues_path)


def run_batched_qa(
    pairs: list[dict],
    batches_limit: int,
    batch_size: int = 6,
    workers: int = 2,
    live_report_path: Path = DEFAULT_LIVE_REPORT,
    master_report_path: Path = DEFAULT_REPORT,
    issues_path: Path = DEFAULT_ISSUES_MD,
    resume: bool = True,
    model: str | None = None,
) -> None:
    """Run N batches of multi-segment QA via ModelScope Qwen with atomic checkpointing."""
    existing_live: dict[str, dict] = {}
    if resume and live_report_path.is_file():
        try:
            prev = json.loads(live_report_path.read_text(encoding="utf-8"))
            for item in prev.get("results", []):
                if "score" in item:
                    existing_live[_pair_key(item)] = item
            if existing_live:
                print(f"Resuming live QA: {len(existing_live)} segments already live-scored in {live_report_path.name}")
        except Exception as e:
            print(f"Warning: could not read {live_report_path.name}: {e}", file=sys.stderr)

    unscored_pool = [p for p in pairs if _pair_key(p) not in existing_live]
    target_count = batches_limit * batch_size if batches_limit > 0 else len(unscored_pool)
    selected_pairs = (
        _prioritize_pairs_across_categories(unscored_pool, target_count)
        if batches_limit > 0 and target_count < len(unscored_pool)
        else unscored_pool
    )

    batches = [
        selected_pairs[i : i + batch_size]
        for i in range(0, len(selected_pairs), batch_size)
    ]
    if batches_limit > 0:
        batches = batches[:batches_limit]

    active_model = model or MODELSCOPE_MODEL
    effective_workers = max(1, workers)
    print(
        f"\n{'='*68}\n"
        f"Batched Translation QA | {len(batches)} batches ({len(selected_pairs)} segments, "
        f"batch_size={batch_size}, workers={effective_workers})\n"
        f"Model: {active_model}\n"
        f"{'='*68}"
    )

    if not batches:
        print("Nothing left to score.")
        return

    lock = threading.Lock()
    stop_event = threading.Event()
    completed_batches = 0

    def _run_one(batch_idx: int, batch_items: list[dict]) -> tuple[int, list[dict]]:
        if stop_event.is_set():
            return batch_idx, []
        return batch_idx, qa_batch(batch_items, pairs, model=active_model)

    with ThreadPoolExecutor(max_workers=effective_workers) as executor:
        future_map = {
            executor.submit(_run_one, idx, b): (idx, b)
            for idx, b in enumerate(batches, 1)
        }
        for future in as_completed(future_map):
            idx, b = future_map[future]
            try:
                _, scored_batch = future.result()
            except InsufficientBalanceError as err:
                stop_event.set()
                with lock:
                    print(f"\n[Insufficient balance on batch {idx}: {err}. Saving progress...]", file=sys.stderr)
                continue
            except Exception as err:
                with lock:
                    print(f"  [Batch {idx} error: {err}]", file=sys.stderr)
                continue

            if not scored_batch:
                continue

            with lock:
                completed_batches += 1
                for item in scored_batch:
                    existing_live[_pair_key(item)] = item
                live_list = list(existing_live.values())
                _save_report(live_list, live_report_path, active_model, write_issues=False)
                _merge_live_into_master_report(
                    live_list, pairs, master_report_path, issues_path, active_model
                )

                b_avg = sum(x["score"] for x in scored_batch) / len(scored_batch)
                flagged_tags = [
                    f"{x.get('story_id')}#p{x.get('paragraph_index')}({x['score']})"
                    for x in scored_batch
                    if x["score"] <= 7
                ]
                cats_in_batch = sorted({x.get("category_id", "") for x in scored_batch})
                print(
                    f"[Batch {completed_batches}/{len(batches)} | #{idx}] "
                    f"scored {len(scored_batch)} segments ({','.join(cats_in_batch)}) "
                    f"| avg {b_avg:.2f}/10 | <=7: {', '.join(flagged_tags) or 'none'}"
                )
                for x in scored_batch:
                    if x["score"] <= 7 or x.get("issues"):
                        iss_preview = "; ".join(x.get("issues", [])[:2])
                        print(
                            f"    -> [{x['score']}/10 acc={x['accuracy']} flu={x['fluency']}] "
                            f"{x.get('story_id')} p{x.get('paragraph_index')} ({x.get('kind')}): {iss_preview}"
                        )

    final_live = list(existing_live.values())
    _save_report(final_live, live_report_path, active_model, write_issues=False)
    _merge_live_into_master_report(
        final_live, pairs, master_report_path, issues_path, active_model
    )
    print(f"\n--- Live Batched Run Summary ({len(final_live)} live-scored segments) ---")
    _print_summary(final_live)
    print(f"Live checkpoint saved to : {live_report_path}")
    print(f"Master report updated at : {master_report_path}")
    print(f"Markdown issues saved to : {issues_path}")


def run_qa(
    pairs: list[dict],
    sample: int | None = None,
    report_path: Path = DEFAULT_REPORT,
    issues_path: Path = DEFAULT_ISSUES_MD,
    resume: bool = False,
    model: str | None = None,
    delay: float = DEFAULT_DELAY,
):
    """Run QA loop over selected pairs with incremental checkpointing."""
    existing: dict[str, dict] = {}
    if resume and report_path.is_file():
        try:
            prev = json.loads(report_path.read_text(encoding="utf-8"))
            for item in prev.get("results", []):
                if "score" in item:
                    existing[_pair_key(item)] = item
            print(f"Resuming: {len(existing)} pairs already scored in {report_path.name}")
        except Exception as e:
            print(f"Warning: could not load existing report for resume: {e}", file=sys.stderr)

    # Sampling strategy across categories & kinds
    if sample is not None and sample > 0 and sample < len(pairs):
        by_kind: dict[str, list[dict]] = {}
        for p in pairs:
            by_kind.setdefault(p.get("kind", "body"), []).append(p)

        selected = []
        per_kind = max(1, sample // len(by_kind))
        for kind_name, kind_pairs in by_kind.items():
            random.shuffle(kind_pairs)
            selected.extend(kind_pairs[:per_kind])

        if len(selected) < sample:
            remainder = [p for p in pairs if p not in selected]
            random.shuffle(remainder)
            selected.extend(remainder[: sample - len(selected)])
        random.shuffle(selected)
        target_pairs = selected[:sample]
    else:
        target_pairs = list(pairs)

    if resume:
        target_pairs = [p for p in target_pairs if _pair_key(p) not in existing]
        print(f"Target to score: {len(target_pairs)} new pairs.")

    total = len(target_pairs)
    results = list(existing.values()) if resume else []
    active_model = model or MODELSCOPE_MODEL

    print(
        f"\n{'='*64}\n"
        f"Translation QA | {total} pairs | Model: {active_model} | Delay: {delay}s\n"
        f"{'='*64}"
    )

    for i, pair in enumerate(target_pairs, 1):
        zh_snip = pair["zh"][:60].replace("\n", " ")
        en_snip = pair["en"][:60].replace("\n", " ")
        story_info = f" | {pair['story_id']}" if pair.get("story_id") else ""
        print(f"\n[{i}/{total}] ({pair.get('kind', 'body')}) {pair.get('category_id', '')}{story_info}")
        print(f"  ZH: {zh_snip}")
        print(f"  EN: {en_snip}")

        try:
            ctx_parts = []
            if pair.get("story_title"):
                ctx_parts.append(f"Story: {pair['story_title']} ({pair.get('story_id', '')})")
            idx_in_all = next((k for k, cand in enumerate(pairs) if cand.get("story_id") == pair.get("story_id") and cand.get("paragraph_index") == pair.get("paragraph_index")), None)
            if idx_in_all is not None:
                if idx_in_all > 0 and pairs[idx_in_all - 1].get("story_id") == pair.get("story_id"):
                    prev_p = pairs[idx_in_all - 1]
                    ctx_parts.append(f"Context — previous segment (do not score):\n[{prev_p.get('kind')}] ZH: {prev_p['zh'][:260]}\nEN: {prev_p['en'][:260]}")
                if idx_in_all + 1 < len(pairs) and pairs[idx_in_all + 1].get("story_id") == pair.get("story_id"):
                    next_p = pairs[idx_in_all + 1]
                    ctx_parts.append(f"Context — next segment (do not score):\n[{next_p.get('kind')}] ZH: {next_p['zh'][:260]}\nEN: {next_p['en'][:260]}")
            qa = qa_pair(
                pair["zh"],
                pair["en"],
                kind=pair.get("kind", "body"),
                model=active_model,
                context_header="\n\n".join(ctx_parts),
            )
            result = {**pair, **qa}
            results.append(result)

            issues_str = "; ".join(qa["issues"]) if qa["issues"] else "none"
            print(
                f"  Score: {qa['score']}/10  (Accuracy: {qa['accuracy']}, Fluency: {qa['fluency']})"
            )
            print(f"  Issues: {issues_str}")
            if qa.get("suggestion"):
                print(f"  -> Suggestion: {qa['suggestion'][:90]}")

        except Exception as e:
            err_msg = str(e)
            print(f"  ERROR: {err_msg}", file=sys.stderr)
            if isinstance(e, InsufficientBalanceError) or "insufficient" in err_msg.lower() or "balance" in err_msg.lower():
                print(
                    "\n[Insufficient balance detected. Stopping task immediately.]\n",
                    file=sys.stderr,
                )
                _save_report(results, report_path, active_model, issues_path)
                _print_summary(results)
                print(f"\nReport saved to: {report_path}")
                print(f"Issues saved to: {issues_path}")
                _auto_git_sync(f"Update translation QA report and issues ({len([r for r in results if 'score' in r])} pairs scored)")
                sys.exit(0)
            results.append({**pair, "error": err_msg})
            time.sleep(max(6.0, delay * 2))

        _save_report(results, report_path, active_model, issues_path)
        # Polite spacing to avoid rate limits
        sleep_time = max(0.5, delay) + random.uniform(0.1, 0.6)
        time.sleep(sleep_time)

    _print_summary(results)
    print(f"\nReport saved to: {report_path}")
    print(f"Issues saved to: {issues_path}")
    _auto_git_sync("Complete translation QA evaluation for all pairs")


def _auto_git_sync(message: str):
    """Automatically commit and push issues and script changes if inside git repo."""
    try:
        import subprocess
        if not os.environ.get("AUTO_GIT_SYNC") or not (ROOT / ".git").is_dir():
            return
        subprocess.run(["git", "add", "TRANSLATION_ISSUES.md", "README.md", "scripts/verify_translations.py"], cwd=ROOT, check=False)
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT)
        if diff.returncode != 0:
            subprocess.run(["git", "commit", "-m", message], cwd=ROOT, check=False)
            env = dict(os.environ)
            local_bin = str(Path.home() / ".local" / "bin")
            if local_bin not in env.get("PATH", ""):
                env["PATH"] = f"{local_bin}:{env.get('PATH', '')}"
            res = subprocess.run(["git", "push", "origin", "main"], cwd=ROOT, env=env, check=False, capture_output=True, text=True)
            if res.returncode == 0:
                print(f"[Auto-git] Pushed changes to GitHub: {message}")
            else:
                print(f"[Auto-git] Git push note: {res.stderr.strip()}", file=sys.stderr)
    except Exception as e:
        print(f"[Auto-git] Note: could not auto-push to git: {e}", file=sys.stderr)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Verify Chinese->English translation quality for 騙經 (Pian Jing) using ModelScope Qwen"
    )
    parser.add_argument("--sample", type=int, default=DEFAULT_SAMPLE,
                        help=f"Number of pairs to sample and score (default: {DEFAULT_SAMPLE}). 0 = all.")
    parser.add_argument("--all", action="store_true",
                        help="Score every pair in the book (overrides --sample).")
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY,
                        help=f"Seconds to pause between API calls (default: {DEFAULT_DELAY}s).")
    parser.add_argument("--category", type=str, default=None,
                        help="Filter by category ID (e.g. c01, c02, etc.)")
    parser.add_argument("--notes-only", action="store_true",
                        help="Evaluate only author commentary notes (按語)")
    parser.add_argument("--resume", action="store_true",
                        help="Skip pairs already scored in the output report.")
    parser.add_argument("--output", type=Path, default=DEFAULT_REPORT,
                        help=f"JSON report output path (default: {DEFAULT_REPORT})")
    parser.add_argument("--issues-file", type=Path, default=DEFAULT_ISSUES_MD,
                        help=f"Markdown issues file path (default: {DEFAULT_ISSUES_MD})")
    parser.add_argument("--model", type=str, default=None,
                        help=f"ModelScope model ID (default: {MODELSCOPE_MODEL})")
    parser.add_argument("--json", type=Path, default=None,
                        help="Path to book.json (auto-detected by default)")
    parser.add_argument("--html", type=Path, default=None,
                        help="Path to index.html to extract from instead of book.json")
    parser.add_argument("--seed", type=int, default=42,
                        help="Random seed for sampling (default: 42)")
    parser.add_argument("--batches", type=int, default=0,
                        help="Run N multi-segment API batches (e.g. --batches 10) and stop cleanly.")
    parser.add_argument("--batch-size", type=int, default=6,
                        help="Segments per API request in batched mode (default: 6).")
    parser.add_argument("--workers", type=int, default=2,
                        help="Concurrent API workers in batched mode (default: 2).")
    parser.add_argument("--fresh", action="store_true",
                        help="Ignore any previous live checkpoint when running batched QA.")
    parser.add_argument("--live-report", type=Path, default=DEFAULT_LIVE_REPORT,
                        help=f"Live-only checkpoint path for batched runs (default: {DEFAULT_LIVE_REPORT})")

    args = parser.parse_args()
    random.seed(args.seed)

    # 1. Extraction source
    if args.html:
        print(f"Extracting pairs from HTML: {args.html}")
        pairs = extract_pairs_from_html(args.html)
    else:
        json_path = args.json or DEFAULT_DATA_BOOK
        if json_path.is_file():
            print(f"Extracting pairs from JSON: {json_path}")
            pairs = extract_pairs_from_json(json_path)
        elif DEFAULT_INDEX_HTML.is_file():
            print(f"Extracting pairs from HTML: {DEFAULT_INDEX_HTML}")
            pairs = extract_pairs_from_html(DEFAULT_INDEX_HTML)
        else:
            sys.exit(f"ERROR: Could not find {DEFAULT_DATA_BOOK} or {DEFAULT_INDEX_HTML}")

    # 2. Filters
    if args.category:
        cat_filter = args.category.strip().lower()
        if re.fullmatch(r"c?(\d{1,2})", cat_filter):
            num = int(re.fullmatch(r"c?(\d{1,2})", cat_filter).group(1))
            cat_filter = f"cat-{num:02d}"
        pairs = [p for p in pairs if p.get("category_id", "").lower() == cat_filter]
        print(f"Filtered by category '{cat_filter}': {len(pairs)} pairs")

    if args.notes_only:
        pairs = [p for p in pairs if p.get("kind") == "note"]
        print(f"Filtered to notes only: {len(pairs)} pairs")

    if not pairs:
        sys.exit("No pairs found matching criteria.")

    print(f"Total candidate pairs: {len(pairs)}")

    if args.batches > 0 or (args.all and args.batch_size > 1 and "--batch-size" in sys.argv):
        run_batched_qa(
            pairs=pairs,
            batches_limit=0 if args.all else args.batches,
            batch_size=max(1, args.batch_size),
            workers=max(1, args.workers),
            live_report_path=args.live_report,
            master_report_path=args.output,
            issues_path=args.issues_file,
            resume=not args.fresh,
            model=args.model,
        )
        return

    sample = 0 if args.all else args.sample
    run_qa(
        pairs=pairs,
        sample=sample if sample > 0 else None,
        report_path=args.output,
        issues_path=args.issues_file,
        resume=args.resume,
        model=args.model,
        delay=args.delay,
    )


if __name__ == "__main__":
    main()


