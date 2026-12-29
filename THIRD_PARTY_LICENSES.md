# Third-Party Licenses

This repository (`tea-agent`) is licensed under the [MIT License](LICENSE).

## Upstream Container Images

> **Note:** Upstream container images referenced in `stacks/media/compose.yml` and `apps/**/Dockerfile` are **pulled directly from their respective registries at runtime** and are **not redistributed** in this repository. Each upstream project remains governed by its own license.

| Project | Image Reference | License | Source |
| :--- | :--- | :--- | :--- |
| Jellyfin | `jellyfin/jellyfin:latest` | GPL-2.0 | https://github.com/jellyfin/jellyfin |
| Seerr | `ghcr.io/seerr-team/seerr:latest` | MIT | https://github.com/seerr-team/seerr |
| Radarr | `ghcr.io/home-operations/radarr:5` | GPL-3.0 (app) / BSD-3-Clause (image) | https://github.com/Radarr/Radarr |
| Recyclarr | `ghcr.io/recyclarr/recyclarr:7` | MIT | https://github.com/recyclarr/recyclarr |
| Prowlarr | `ghcr.io/home-operations/prowlarr:1` | GPL-3.0 (app) / BSD-3-Clause (image) | https://github.com/Prowlarr/Prowlarr |
| Bazarr | `ghcr.io/home-operations/bazarr:1` | GPL-3.0 (app) / BSD-3-Clause (image) | https://github.com/morpheus65535/bazarr |
| Gluetun | `qmcgaw/gluetun:v3` | MIT | https://github.com/qdm12/gluetun |
| qBittorrent | `ghcr.io/home-operations/qbittorrent:5` | GPL-2.0-or-later (app) / BSD-3-Clause (image) | https://github.com/qbittorrent/qBittorrent |
| Python Official Images | `python:3.12-slim` | PSF-2.0 (Python) / Debian FOSS licenses | https://hub.docker.com/_/python |

## Major Runtime Libraries

The following major open-source libraries are declared as dependencies in `pyproject.toml` and `apps/**/pyproject.toml` and installed at build/runtime:

| Library | Package(s) | License | Source |
| :--- | :--- | :--- | :--- |
| LangGraph | `langgraph` | MIT | https://github.com/langchain-ai/langgraph |
| LangChain SDKs | `langchain-core`, `langchain-anthropic`, `langchain-openai`, `langchain-google-genai` | MIT | https://github.com/langchain-ai/langchain |
| Playwright | `playwright` | Apache-2.0 | https://github.com/microsoft/playwright-python |
| python-telegram-bot | `python-telegram-bot` | LGPL-3.0 | https://github.com/python-telegram-bot/python-telegram-bot |
| APScheduler | `apscheduler` | MIT | https://github.com/agronholm/apscheduler |
| Pydantic | `pydantic` | MIT | https://github.com/pydantic/pydantic |
| HTTPX | `httpx` | BSD-3-Clause | https://github.com/encode/httpx |
| PyYAML | `pyyaml` | MIT | https://github.com/yaml/pyyaml |
| Google API Python Client & Auth | `google-api-python-client`, `google-auth`, `google-auth-httplib2` | Apache-2.0 | https://github.com/googleapis/google-api-python-client |
| pypdf | `pypdf` | BSD-3-Clause | https://github.com/py-pdf/pypdf |
