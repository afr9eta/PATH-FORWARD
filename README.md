# PathForward — KPI & AI Analytics Platform

PathForward is a web-based operational cockpit built around Excel KPI workbooks, PowerPoint plans and supporting files stored in synchronized Teams/OneDrive folders. It brings these sources into one interface and adds a data analyst assistant for questions about business performance.

This repository is a private portfolio adaptation of the original V56 code. It does not contain original employee accounts, business workbooks, or the local model weights.

## What it does

- Reads Excel workbooks, groups indicators by project and sub-scope, and polls for file changes.
- Displays KPI values, completion indicators and trends in a browser-based cockpit.
- Organizes supporting files, PowerPoint plans, backup versions and restoration workflows.
- Provides role-based authentication and scope-filtered access to data.
- Answers KPI questions using deterministic Python calculations; optionally uses a local Qwen model to interpret ambiguous requests.
- Retrieves context from a local knowledge index without requiring a cloud LLM API key.

## Architecture

```mermaid
flowchart LR
    A[Synced Excel / PPT / backups] --> B[Python data services]
    B --> C[HTTP API and access control]
    C --> D[Web dashboard]
    C --> E[Analyst assistant]
    E --> F[Python KPI calculations]
    E -. optional .-> G[Qwen / llama.cpp]
```

The main entry point is `app.py`. Business logic lives in `pathforward/` and the browser interface in `static/`. See [architecture notes](docs/architecture.md) for the module breakdown.

## Technology

Python, openpyxl, python-pptx, HTML/CSS/JavaScript, local JSON storage, Qwen3-0.6B (GGUF), llama.cpp. Some Windows-specific PowerPoint operations also use optional pywin32/Microsoft Office.

## Local demo (macOS / Linux)

Use Python 3.10 or later. Run the following from the repository root:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python scripts/create_demo.py
export PF_CONFIG="$PWD/.local-demo/config.json"
python gerer_comptes.py ajouter
python app.py
```

When creating the first account, enter a fictional email such as `admin@example.test`, choose `superadmin`, and set a unique temporary password. Open <http://127.0.0.1:8050> and sign in. The application may require a password change on first login. The demo workbook is fictional and Qwen is disabled by default. Do not point the demo at real Teams/OneDrive data.

## Optional local AI

The original configuration supports a local `llama-server` and a `Qwen3-0.6B-Q8_0.gguf` model. Install a compatible llama.cpp build and obtain the model separately; neither is shipped here. Set the model path, loopback URL and `local_ai.enabled` in the local configuration. The assistant can fall back to its Python calculation path when the model is unavailable.

## Tests

```bash
python -m unittest discover -s tests -v
```

Five legacy account-provisioning tests are intentionally skipped because private shared-password seed and initial account files are not distributed. See [validation notes](docs/validation.md).

## Data and deployment limitations

The original implementation uses locally synchronized folders, not a direct cloud API integration. Model inference, actual enterprise synchronization, Windows PowerPoint automation, and production security have not been validated for this portfolio copy. See [privacy and release notes](docs/privacy.md) before sharing. No license to redistribute the original enterprise code is implied.

## Technical references

- [openpyxl](https://openpyxl.readthedocs.io/)
- [python-pptx](https://python-pptx.readthedocs.io/)
- [llama.cpp](https://github.com/ggml-org/llama.cpp)
- [Qwen3](https://github.com/QwenLM/Qwen3)
