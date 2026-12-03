# QA checks and reports

The QA gate follows the [Python service template at c2b35e7](https://github.com/j2h4u/python-docker-service-template/tree/c2b35e77b5aede5a2b13e6da131f26771aeb2cf8). Install its locked tools with `uv sync --locked --extra dev --group qa` using Python 3.13 or newer. The SDK and CLI support Python 3.11 and newer. Copied template helpers carry the [template license](../scripts/TEMPLATE-QA-LICENSE) and stay outside the SDK distribution.

| Command | Checks |
| --- | --- |
| `just gate-static` | Lockfile, Ruff, production and test typing, Tach, import contracts, workflow syntax, pinned supply-chain inputs, suppression limits, dependency declarations, compilation, dead code, production clones, and installed distribution smoke |
| `just gate-crap` | Radon complexity at most 10 and CRAP score at most 30 per production function, using coverage from one unit test run |
| `just gate-integration` | Integration fixtures with isolated local state |
| `just gate-deps-vuln` | Vulnerability lookup for the locked dependencies |
| `just gate-runtime-smoke` | Docker validation and a Compose E2E run with synthetic SQLite data |
| `just gate-full` | All five gates |

Use `just test` or `just test-optimized` to run the existing suite. A focused gate can run independently while you work on a finding. The CI quality job runs the same five gates on Linux with Python 3.13. Separate test jobs cover Linux with Python 3.11–3.13 and macOS and Windows with Python 3.12.

The budget allows 19 rule-specific `noqa` lines, with 15 in application and deployment code and four in tests. Every line is justified where it occurs. The application and deployment exceptions preserve process launches, error isolation and redaction, SQL with validated identifiers and bound values, the Samsung redirect cipher, and the public `HealthConfig` constructor. Budgets for `type: ignore`, Pyright and Pylint directives, and file-wide Ruff comments are zero.

Ruff's file-and-rule settings in `pyproject.toml` define the lint policy separately from that budget. The installed-wheel smoke runner has an `S603` exception because it starts the wheel's executables in a temporary environment as part of the test. Review the source of executables and arguments whenever an exempt subprocess adapter changes.

The Compose E2E starts the normal Supervisor command and waits for the service health check. It reads a synthetic heart-rate record through Streamable HTTP MCP and exercises the installed CLI through its RPC socket. The runner validates the generated Compose configuration before it creates resources. It uses project-specific volumes, an internal network and an empty authorization fixture, and removes its own resources after the run.

## Reports

- `just report-clones` writes detector findings. Use `--include-tests` to review repeated fixture and assertion code. The enforced production review lives in `.clone-reports/review.json`. Review both implementations and their callers before extracting shared code. Record an intentional duplication in `.clone-acceptances.json` after checking the exact fragments and documenting why they remain independent.
- `just gate-crap` reports functions that exceed the Radon or CRAP limits. Use `just report-coverage` to inspect untested branches. Coverage informs the CRAP gate without a standalone minimum.
- `just report-fitness` writes PySCN and smellcheck reports under `reports/`. Use them to investigate dependencies, cohesion and complexity. Review the affected code before acting on a finding.
- `just check-mutation` is a separate test-strength audit. Run it in an isolated checkout so its generated `mutants/` tree stays separate from other checks.

Use synthetic fixtures in tests and QA reports. Run installed-wheel and Docker probes with isolated state and no access to the live account or service.
