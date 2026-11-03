# Local configuration and sensitive data

This repository contains source, tests, dependency declarations, and sanitized documentation only.

See [配置与使用指南](docs/CONFIGURATION.md) for each placeholder's meaning, configuration location, and verification steps. Real values belong only in the local installation, never in this guide.

- Never commit live configuration, tokens, cookies, browser profiles, logs, reports, databases, or identity mappings.
- Copy `config.example.toml` to ignored `config.local.toml`; pass `--config /absolute/path/config.local.toml` to every CLI command. Keep real identity mappings in ignored `identities.local.toml`.
- Replace the example repository, deployment host, pipeline IDs in `deploy_catalog.py`, the repository matcher in `deploy_browser.py`, and the tenant hostname in `query_tools.py` before using a new installation. The existing local installation retains its original values.
- Existing Lark and Codex/MCP authentication remains outside this repository. Browser state and explicitly authorized credentials belong only in the ignored data directory with restricted permissions.
- External-write features are disabled in the example configuration. Verify identities and target environments before enabling them.

Before each push, inspect `git diff --cached` and run `gitleaks git --redact` and the test suite. Keep this repository private. Secret scanning cannot prove that every possible sensitive value has been detected.
