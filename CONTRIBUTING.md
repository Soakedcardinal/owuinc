# Contributing

## Quickstart

```bash
git clone https://github.com/Soakedcardinal/owuinc.git && cd owuinc && git submodule update --init && uv sync && uv run pre-commit install && uv run pytest
```

## Setup

```bash
git submodule update --init    # third_party/open-webui, pinned to the release under test
uv sync                        # runtime + dev dependencies
uv run pre-commit install      # ruff / format on every commit
```

## Tests

```bash
uv run pytest                    # everything
uv run pytest tests/unit         # pure functions, no servers
uv run pytest tests/schema       # contract tests against the pinned OpenWebUI source
uv run pytest tests/integration  # local Radicale + WsgiDAV
```

Integration tests boot their own servers on `:5232` and `:5233`.