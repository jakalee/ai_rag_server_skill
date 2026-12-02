# Third-party notices

Local RAG Hub's own code is released under the MIT License (see `LICENSE`). It depends on the open-source packages below.
The licence names are given as a convenience and **must be verified against the metadata of the exact versions you install**
(`pip show <package>` / the package's own LICENSE file); nothing here is legal advice. No third-party source code is
copied into this repository.

## Required runtime dependencies

| Package | Role | Licence (as published upstream) |
|---|---|---|
| FastAPI | REST framework | MIT |
| Starlette (via FastAPI) | ASGI toolkit, static files | BSD-3-Clause |
| Pydantic (via FastAPI) | data validation | MIT |
| Uvicorn | ASGI server | BSD-3-Clause |
| httpx | HTTP client (web crawling, WebDAV, Google Drive, notifications) | BSD-3-Clause |
| SQLite (Python standard library `sqlite3`) | metadata store and FTS5 keyword index | Public domain |

## Optional dependencies (only if you install them)

| Package | Enables | Licence (as published upstream) |
|---|---|---|
| pypdf | PDF text extraction | BSD-3-Clause |
| olefile | HWP 5.x (experimental) | BSD-2-Clause |
| paramiko | SFTP | LGPL-2.1-or-later (dynamic use; not bundled) |
| Playwright for Python | authenticated_web (manual login, crawl) | Apache-2.0 (browsers are downloaded separately under their own licences) |
| ChromaDB | optional vector backend | Apache-2.0 |
| sentence-transformers | optional embedding backend (models are downloaded separately and have their own licences) | Apache-2.0 |
| mcp (Model Context Protocol Python SDK) | MCP server | MIT |
| psycopg / pyodbc | PostgreSQL / ODBC sources | LGPL-3.0 / MIT |

## Development and test dependencies

| Package | Role | Licence |
|---|---|---|
| pytest | test runner | MIT |

## Standards and formats

Office Open XML (docx/pptx/xlsx), HWPX, PDF, plain text formats and the IMAP/SMTP/WebDAV/FTP protocols are handled with the
Python standard library or the packages above; the format names belong to their respective standards bodies and owners.

## Trademarks

All product and company names mentioned in this project (for example Windows, Microsoft Office, Google Drive, Telegram, Dify,
Playwright, ChromaDB, Hugging Face, Claude and Claude Code) are trademarks of their respective owners. They are used only to
describe compatibility. This project is not affiliated with, endorsed by or sponsored by any of them. The names
"Hermes" and "Claude" in the agent skill only identify the agent runtimes the skill text is written for.

## AI assistance disclosure

This project was written with the help of Claude Code (an AI coding assistant by Anthropic). The generated code was reviewed
by running the automated test-suite in `tests/` and the checks documented in `artifacts/`; it has not had an independent
third-party security audit.
