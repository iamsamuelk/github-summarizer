# GitHub Repository Summarizer

A lightweight API service that accepts a GitHub repository URL and returns a human-readable summary of the project — what it does, which technologies it uses, and how it's structured — powered by an LLM.

---

## Quick Start

### 1. Clone / download the project

```bash
git clone <your-repo-url>
cd github-summarizer
```

### 2. Create and activate a virtual environment

```bash
python3 -m venv venv
source venv/bin/activate        # macOS / Linux
# venv\Scripts\activate         # Windows
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
```

### 4. Configure your LLM API key

The service checks these environment variables **in order**. Set whichever provider you have access to:

| Provider | Environment variable | Notes |
|---|---|---|
| **Nebius Token Factory** *(recommended)* | `NEBIUS_API_KEY` | Free $1 credit on sign-up |
| Anthropic | `ANTHROPIC_API_KEY` | Claude Haiku |
| OpenAI | `OPENAI_API_KEY` | GPT-4o-mini |

```bash
# Pick one:
export NEBIUS_API_KEY="your-nebius-key"
export ANTHROPIC_API_KEY="your-anthropic-key"
export OPENAI_API_KEY="your-openai-key"
```

**Optional — increase GitHub rate limits (60 → 5000 req/hr):**
```bash
export GITHUB_TOKEN="your-github-personal-access-token"
```

**Optional — override the Nebius model (defaults to Meta-Llama-3.1-70B-Instruct-fast):**
```bash
export NEBIUS_MODEL="meta-llama/Meta-Llama-3.1-8B-Instruct-fast"
```

> ⚠️ Never hardcode API keys in source code. Always use environment variables.

### 5. Start the server

```bash
python main.py
```

The server starts on **http://localhost:8000/docs**.

Alternatively, using uvicorn directly:

```bash
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

---

## Usage

### `POST /summarize`

Send a public GitHub repository URL, get back a structured summary.

**Request:**
```bash
curl -X POST http://localhost:8000/summarize \
  -H "Content-Type: application/json" \
  -d '{"github_url": "https://github.com/psf/requests"}'
```

**Response:**
```json
{
  "summary": "Requests is a popular Python HTTP library that simplifies making HTTP/1.1 requests. It provides a clean, human-friendly API for sending GET, POST, and other HTTP methods, handling authentication, sessions, and SSL verification automatically.",
  "technologies": ["Python", "urllib3", "certifi", "charset-normalizer", "idna"],
  "structure": "The project follows a standard Python package layout with the main source code in src/requests/, tests in tests/, and documentation in docs/."
}
```

**Error response:**
```json
{
  "status": "error",
  "message": "Repository not found or is private"
}
```

### `GET /health`

Returns `{"status": "ok"}` — useful for liveness checks.

---

## Design Decisions

### Model choice
The service defaults to **Nebius Token Factory** with `meta-llama/Meta-Llama-3.1-70B-Instruct-fast` — a strong instruction-following model that reliably produces clean JSON output. Llama 3.1 70B gives excellent code comprehension and fits well within the free credit tier. Claude Haiku and GPT-4o-mini are used as fallbacks for their speed and low cost.

### Repository content strategy
Large repositories can't be sent verbatim to an LLM — the context window is limited and most content isn't useful for summarization. The service:

1. **Fetches the full file tree** via GitHub's recursive tree API to give the LLM a structural overview.
2. **Filters out noise** — binary files, images, lock files (package-lock.json, yarn.lock, etc.), compiled output, and common large directories (node_modules, .git, dist, venv, vendor) are all skipped.
3. **Prioritises the most informative files first**: README, package manifest (pyproject.toml, package.json, go.mod, etc.), Dockerfile, entrypoint files (main.py, app.py, index.js), and config files. These give the LLM the best signal about what a project does.
4. **Truncates large individual files** to 6,000 characters (enough to understand intent without overwhelming the context).
5. **Caps total context** at ~80,000 characters and stops after 30 files — well within all provider context windows while keeping cost low.

This approach works well for the vast majority of real-world repositories without requiring any project-specific tuning.

### Prompt engineering
A strict system prompt instructs the model to return **only a raw JSON object** with exactly the three required fields (`summary`, `technologies`, `structure`). Using a system prompt (instead of embedding instructions in the user message) improves adherence. Temperature is set to 0.1 for deterministic, factual output. The response parser also handles cases where a model wraps the JSON in markdown fences.

### Error handling
All edge cases are covered with appropriate HTTP status codes:
- `400` — invalid URL or empty/private repo
- `404` — repo not found
- `500` — missing API key
- `502` — upstream API failure (GitHub or LLM)

---

## Project structure

```
github-summarizer/
├── main.py           # FastAPI app — all logic
├── requirements.txt  # Python dependencies
└── README.md         # This file
```
