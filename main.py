"""
GitHub Repository Summarizer API
Accepts a GitHub URL and returns an LLM-generated summary of the project.
"""

import os
import re
import json
import base64
import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
app = FastAPI(title="GitHub Repository Summarizer", version="1.0.0")

# ---------------------------------------------------------------------------
# Constants — repo content filtering
# ---------------------------------------------------------------------------
SKIP_EXTENSIONS = {
    # Images / media
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp", ".bmp",
    ".mp4", ".mp3", ".wav", ".mov", ".avi",
    # Archives / binaries
    ".zip", ".tar", ".gz", ".bz2", ".whl", ".egg", ".jar", ".war",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx",
    # Compiled
    ".pyc", ".pyo", ".so", ".dylib", ".dll", ".exe", ".class",
    # Lock files by extension
    ".lock", ".sum",
    # Fonts
    ".ttf", ".woff", ".woff2", ".eot", ".otf",
    # Maps
    ".map",
}

SKIP_FILENAMES = {
    "package-lock.json", "yarn.lock", "poetry.lock", "Pipfile.lock",
    "pnpm-lock.yaml", "go.sum", "Cargo.lock", "composer.lock",
    ".DS_Store", "Thumbs.db",
}

SKIP_DIRS = {
    "node_modules", ".git", "__pycache__", "dist", "build", ".next",
    "venv", ".venv", "env", "vendor", ".mypy_cache", ".pytest_cache",
    "coverage", ".coverage", "htmlcov", ".tox", "eggs", ".eggs",
    "target",  # Java / Rust build output
    "out",
}

# Files to prioritise — fetched first, in this order
PRIORITY_FILENAMES = [
    "README.md", "README.rst", "README.txt", "README",
    "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt",
    "package.json", "go.mod", "Cargo.toml", "pom.xml", "build.gradle",
    "Dockerfile", "docker-compose.yml", "docker-compose.yaml",
    ".env.example", "Makefile",
    "main.py", "app.py", "server.py", "index.py",
    "index.js", "index.ts", "server.js", "app.js",
    "config.py", "settings.py", "config.ts", "config.js",
]

# Hard limits to stay within LLM context windows
MAX_TOTAL_CHARS = 80_000
MAX_FILE_CHARS = 6_000     # Truncate individual large files
MAX_FILES = 30             # Never send more than this many files


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------
class SummarizeRequest(BaseModel):
    github_url: str


class SummarizeResponse(BaseModel):
    summary: str
    technologies: list[str]
    structure: str


# ---------------------------------------------------------------------------
# GitHub helpers
# ---------------------------------------------------------------------------
def _github_headers(token: Optional[str] = None) -> dict:
    headers = {"Accept": "application/vnd.github.v3+json"}
    if token:
        headers["Authorization"] = f"token {token}"
    return headers


def parse_github_url(url: str) -> tuple[str, str]:
    """Extract (owner, repo) from a GitHub URL."""
    match = re.search(r"github\.com/([^/\s]+)/([^/\s?#]+)", url)
    if not match:
        raise ValueError("Not a valid GitHub repository URL")
    owner = match.group(1)
    repo = match.group(2).removesuffix(".git")
    return owner, repo


async def fetch_repo_tree(
    owner: str, repo: str, token: Optional[str]
) -> tuple[list[dict], str]:
    """Return (tree_items, default_branch)."""
    headers = _github_headers(token)
    async with httpx.AsyncClient(timeout=30) as client:
        # Fetch repo metadata for default branch
        r = await client.get(
            f"https://api.github.com/repos/{owner}/{repo}", headers=headers
        )
        if r.status_code == 404:
            raise ValueError("Repository not found or is private")
        if r.status_code == 403:
            raise ValueError("GitHub API rate limit exceeded — set GITHUB_TOKEN env var")
        r.raise_for_status()
        default_branch = r.json().get("default_branch", "main")

        # Fetch recursive file tree
        r = await client.get(
            f"https://api.github.com/repos/{owner}/{repo}/git/trees/{default_branch}",
            params={"recursive": "1"},
            headers=headers,
        )
        r.raise_for_status()
        data = r.json()
        if data.get("truncated"):
            logger.warning("GitHub tree was truncated (very large repo). Working with partial tree.")
        return data.get("tree", []), default_branch


async def fetch_file_content(
    owner: str, repo: str, path: str, token: Optional[str]
) -> Optional[str]:
    """Fetch a single file's text content via GitHub Contents API."""
    headers = _github_headers(token)
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(
            f"https://api.github.com/repos/{owner}/{repo}/contents/{path}",
            headers=headers,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        if isinstance(data, list):
            return None  # It's a directory
        if data.get("encoding") == "base64":
            try:
                raw = base64.b64decode(data["content"])
                return raw.decode("utf-8", errors="replace")
            except Exception:
                return None
    return None


# ---------------------------------------------------------------------------
# Repo content collection
# ---------------------------------------------------------------------------
def _should_skip(path: str) -> bool:
    parts = path.split("/")
    # Skip if any parent directory is in the skip list
    for part in parts[:-1]:
        if part in SKIP_DIRS or part.startswith("."):
            return True
    filename = parts[-1]
    if filename in SKIP_FILENAMES:
        return True
    _, ext = os.path.splitext(filename)
    if ext.lower() in SKIP_EXTENSIONS:
        return True
    return False


def _sort_files(files: list[dict]) -> list[dict]:
    """Return files sorted: priority files first, then alphabetically."""

    def sort_key(f: dict) -> tuple:
        name = f["path"].split("/")[-1]
        try:
            return (0, PRIORITY_FILENAMES.index(name), f["path"])
        except ValueError:
            # Check full path match too
            try:
                return (0, PRIORITY_FILENAMES.index(f["path"]), f["path"])
            except ValueError:
                return (1, 999, f["path"])

    return sorted(files, key=sort_key)


async def build_repo_context(owner: str, repo: str, token: Optional[str]) -> str:
    """Fetch repo tree + key file contents, return a single context string."""
    tree, branch = await fetch_repo_tree(owner, repo, token)

    if not tree:
        raise ValueError("Repository is empty")

    # All blob paths for the directory listing
    all_paths = [item["path"] for item in tree if item["type"] == "blob"]
    if not all_paths:
        raise ValueError("Repository has no files")

    # Filtered + sorted files to actually read
    candidate_files = [
        item for item in tree
        if item["type"] == "blob" and not _should_skip(item["path"])
    ]
    candidate_files = _sort_files(candidate_files)

    # Build context --------------------------------------------------------
    dir_listing = "\n".join(all_paths[:300])  # cap dir listing
    context_parts = [
        f"# Repository: {owner}/{repo}  (branch: {branch})\n",
        f"## Full file listing ({len(all_paths)} files total):\n{dir_listing}\n",
        "## Key file contents:\n",
    ]
    chars_used = sum(len(p) for p in context_parts)
    files_added = 0

    # Fetch files concurrently in small batches
    async def safe_fetch(item: dict) -> tuple[str, Optional[str]]:
        content = await fetch_file_content(owner, repo, item["path"], token)
        return item["path"], content

    # Process in batches of 5
    batch_size = 5
    for i in range(0, min(len(candidate_files), MAX_FILES * 2), batch_size):
        if files_added >= MAX_FILES or chars_used >= MAX_TOTAL_CHARS:
            break
        batch = candidate_files[i: i + batch_size]
        results = await asyncio.gather(*[safe_fetch(f) for f in batch])

        for path, content in results:
            if content is None:
                continue
            if files_added >= MAX_FILES or chars_used >= MAX_TOTAL_CHARS:
                break

            # Truncate large individual files
            if len(content) > MAX_FILE_CHARS:
                content = content[:MAX_FILE_CHARS] + "\n... [file truncated for brevity]"

            block = f"\n### {path}\n```\n{content}\n```\n"
            if chars_used + len(block) > MAX_TOTAL_CHARS:
                remaining = MAX_TOTAL_CHARS - chars_used - 60
                if remaining > 300:
                    block = f"\n### {path}\n```\n{content[:remaining]}\n... [truncated]\n```\n"
                else:
                    break

            context_parts.append(block)
            chars_used += len(block)
            files_added += 1

    logger.info(
        "Context built: %d chars, %d files included out of %d candidates",
        chars_used, files_added, len(candidate_files),
    )
    return "".join(context_parts)


# ---------------------------------------------------------------------------
# LLM calling
# ---------------------------------------------------------------------------
LLM_SYSTEM_PROMPT = (
    "You are an expert software engineer analyzing a GitHub repository. "
    "Based on the repository content provided, return a JSON object with exactly these three fields:\n"
    "  - summary: A clear, human-readable description of what the project does (2–4 sentences).\n"
    "  - technologies: A JSON array of strings — the main languages, frameworks, and tools used.\n"
    "  - structure: A brief description of how the project is organized (1–2 sentences).\n\n"
    "Respond with ONLY the raw JSON object. No markdown fences, no extra text.\n"
    'Example: {"summary": "...", "technologies": ["Python", "FastAPI"], "structure": "..."}'
)


def _parse_llm_text(text: str) -> dict:
    """Extract JSON from LLM output, with fallback."""
    # Strip markdown fences if present
    text = re.sub(r"```(?:json)?\s*", "", text).strip()
    # Try direct parse
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Try to find a JSON object in the text
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            pass
    # Last resort fallback
    logger.warning("Could not parse LLM JSON; returning raw text as summary")
    return {"summary": text.strip(), "technologies": [], "structure": ""}


def _call_openai_compatible(prompt: str, base_url: str, api_key: str, model: str) -> dict:
    """Call any OpenAI-compatible API (Nebius, OpenAI, etc.)."""
    response = httpx.post(
        f"{base_url}/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "model": model,
            "messages": [
                {"role": "system", "content": LLM_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": 1000,
            "temperature": 0.1,
        },
        timeout=60,
    )
    response.raise_for_status()
    text = response.json()["choices"][0]["message"]["content"]
    return _parse_llm_text(text)


def _call_anthropic(prompt: str, api_key: str) -> dict:
    response = httpx.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        },
        json={
            "model": "claude-haiku-4-5-20251001",
            "max_tokens": 1000,
            "system": LLM_SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=60,
    )
    response.raise_for_status()
    text = response.json()["content"][0]["text"]
    return _parse_llm_text(text)


def call_llm(repo_context: str) -> dict:
    """Dispatch to the appropriate LLM provider based on env vars."""
    prompt = f"Analyze this repository and return the JSON summary:\n\n{repo_context}"

    nebius_key = os.getenv("NEBIUS_API_KEY")
    anthropic_key = os.getenv("ANTHROPIC_API_KEY")
    openai_key = os.getenv("OPENAI_API_KEY")

    if nebius_key:
        logger.info("Using Nebius Token Factory")
        model = os.getenv("NEBIUS_MODEL", "meta-llama/Llama-3.3-70B-Instruct")
        return _call_openai_compatible(
            prompt,
            base_url="https://api.tokenfactory.nebius.com/v1",
            api_key=nebius_key,
            model=model,
        )
    elif anthropic_key:
        logger.info("Using Anthropic (Claude Haiku)")
        return _call_anthropic(prompt, anthropic_key)
    elif openai_key:
        logger.info("Using OpenAI (gpt-4o-mini)")
        return _call_openai_compatible(
            prompt,
            base_url="https://api.openai.com/v1",
            api_key=openai_key,
            model="gpt-4o-mini",
        )
    else:
        raise EnvironmentError(
            "No LLM API key found. Set NEBIUS_API_KEY, ANTHROPIC_API_KEY, or OPENAI_API_KEY."
        )


# ---------------------------------------------------------------------------
# Error helpers
# ---------------------------------------------------------------------------
def error_response(status_code: int, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"status": "error", "message": message},
    )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.post("/summarize")
async def summarize(request: SummarizeRequest):
    # 1. Parse URL
    try:
        owner, repo = parse_github_url(request.github_url)
    except ValueError as e:
        return error_response(400, str(e))

    # 2. Fetch repo content
    try:
        github_token = os.getenv("GITHUB_TOKEN")  # optional, increases rate limits
        repo_context = await build_repo_context(owner, repo, github_token)
    except ValueError as e:
        return error_response(400, str(e))
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            return error_response(404, f"Repository '{owner}/{repo}' not found or is private")
        return error_response(502, f"GitHub API error: {e.response.status_code}")
    except Exception as e:
        logger.exception("Error fetching repo")
        return error_response(502, f"Failed to fetch repository: {str(e)}")

    # 3. Call LLM (in thread pool to avoid blocking the event loop)
    try:
        loop = asyncio.get_event_loop()
        with ThreadPoolExecutor() as pool:
            result = await loop.run_in_executor(pool, call_llm, repo_context)
    except EnvironmentError as e:
        return error_response(500, str(e))
    except httpx.HTTPStatusError as e:
        return error_response(502, f"LLM API error: {e.response.status_code} — {e.response.text[:200]}")
    except Exception as e:
        logger.exception("LLM call failed")
        return error_response(502, f"LLM call failed: {str(e)}")

    # 4. Validate and return
    if not isinstance(result.get("technologies"), list):
        result["technologies"] = []
    result.setdefault("summary", "")
    result.setdefault("structure", "")

    return result


@app.get("/health")
async def health():
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Global exception handler — catch anything that slips through
# ---------------------------------------------------------------------------
@app.exception_handler(Exception)
async def global_handler(request: Request, exc: Exception):
    logger.exception("Unhandled exception")
    return error_response(500, f"Internal server error: {str(exc)}")


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
