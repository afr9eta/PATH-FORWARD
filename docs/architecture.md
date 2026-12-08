# Architecture

The browser uses the Python HTTP server to access Excel-derived KPI data and supporting documents. Authentication and access filtering sit between the browser and data services. The assistant uses Python for calculations and optionally uses a locally hosted Qwen model for ambiguous requests.

```mermaid
flowchart TD
  A[Teams / OneDrive synced folders] --> B[Excel service: polling and cache]
  C[PowerPoint and backup folders] --> D[Plan, PPT and backup services]
  B --> E[Python HTTP server]
  D --> E
  F[Authentication and scope checks] --> E
  E --> G[Web cockpit]
  E --> H[Data analyst assistant]
  H --> I[Deterministic Python calculations]
  H -. optional .-> J[Local Qwen via llama.cpp]
```

| Module | Responsibility |
|---|---|
| `config.py` | Local settings, source discovery, Teams/OneDrive paths |
| `excel_service.py` | Excel loading, caching, sheet grouping and polling |
| `auth_service.py` | Account storage, roles, sessions and access control |
| `plan_service.py` | Plan previews and master PowerPoint handling |
| `backup_service.py` | Backup discovery, versioning and restoration |
| `ppt_service.py` | Platform copies of PowerPoint files |
| `ai_service.py` | Analyst orchestration and deterministic calculations |
| `ai_prompts.py` | Structured response formatting and prompts |
| `qwen_llm_service.py`, `qwen_runtime.py` | Local model integration and process management |
| `knowledge_service.py` | Lightweight local document retrieval |
| `http_server.py` | Web API and application entry point |

The bundled Windows scripts cover installation, account administration and model setup. PowerPoint automation may require Windows and Microsoft Office. The application reads synchronized local folders rather than calling the Microsoft Graph API directly.
