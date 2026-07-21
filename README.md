# Skylark Drones BI Agent — Phase 2

A read-only, tool-calling Business Intelligence agent. It queries your Monday.com boards live through GraphQL; it does not import or hardcode CSV data.

## Files

```text
skylark_bi_agent/
├── main.py            # local Python web server and Groq agent
├── streamlit_app.py   # Streamlit Community Cloud entry point
├── monday_client.py   # resilient Monday GraphQL client and pagination
├── tools.py           # agent tools, normalization, and data-quality checks
├── requirements.txt
└── .env.example       # local configuration template
```

## Setup (Windows PowerShell)

From this folder:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Open `.env` and add a valid `GROQ_API_KEY` (it starts with `gsk_`) and `MONDAY_API_TOKEN`. Do not paste secrets into Python files or commit `.env`. If your board display names are different, update the two optional board-name variables.

Run it:

```powershell
python main.py
```

Then open [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser. The server listens only on your own computer.

## Deploy with Streamlit Community Cloud

Use `streamlit_app.py` as the Streamlit entry point (do **not** deploy `main.py`, which starts a local HTTP server). In Streamlit Community Cloud, configure the app's Secrets with TOML values such as:

```toml
GROQ_API_KEY = "gsk_..."
MONDAY_API_TOKEN = "..."
MONDAY_WORK_ORDERS_BOARD_NAME = "Work Orders"
MONDAY_DEALS_BOARD_NAME = "Deals"
GROQ_MODEL = "openai/gpt-oss-20b"
```

The secrets file must never be committed. For local Streamlit testing, create `.streamlit/secrets.toml` yourself and run:

```powershell
streamlit run streamlit_app.py
```

Example questions:

- `Give me pipeline health, including counts and value by stage.`
- `Which sectors have the strongest deal value and where is data incomplete?`
- `Summarize work-order workload and identify operational risks.`
- `Compare deal pipeline with work orders. Flag assumptions.`

## What the agent does

1. Resolves **Work Orders** and **Deals** by their live Monday board names (no IDs or records are embedded in code).
2. Reads board columns/groups, then retrieves paginated item data via Monday GraphQL.
3. Normalizes whitespace, null-like values, common money/number formats, and common date formats. It reports missing or malformed numeric/date fields as data-quality issues.
4. Uses Groq's OpenAI-compatible Responses API and local function calling to select tools and produce an executive-ready answer. The tool loop is bounded to eight iterations. The default model is `openai/gpt-oss-20b`; set `GROQ_MODEL` to `openai/gpt-oss-120b` if your Groq plan supports it and you want stronger analysis.

## Operational notes

- The Monday client is deliberately read-only. Its token needs board read access.
- HTTP 429 and 5xx responses are retried with bounded backoff; timeouts, network failures, GraphQL errors, and malformed responses have safe error messages.
- `analyze_board_data` loads up to 1,000 records by default (up to 2,000 through the tool), but returns only a compact profile—not raw rows. `summarize_by_dimension` performs stage/sector/value aggregation locally before returning it to the model. This keeps large boards inside Groq's request-size limit. If more records exist, the agent is told the analysis is truncated and must say so.
- Before production deployment, run this behind your API/auth layer, use a secret manager for both API keys, restrict network egress, add request/audit logging that redacts secrets, and replace the CLI with your approved UI/API endpoint.
