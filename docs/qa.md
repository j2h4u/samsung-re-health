# QA checks and reports

The QA gate follows the [Python service template at c2b35e7](https://github.com/j2h4u/python-docker-service-template/tree/c2b35e77b5aede5a2b13e6da131f26771aeb2cf8). Install its locked tools with `uv sync --locked --extra dev --group qa` using Python 3.13 or newer. The SDK and CLI support Python 3.11 and newer. Copied template helpers carry the [template license](../scripts/TEMPLATE-QA-LICENSE) and stay outside the SDK distribution.

| Command | Checks |
| --- | --- |
| `just gate-static` | Lockfile, Ruff, production and test typing, Tach, import contracts, workflow syntax, pinned supply-chain inputs, suppression limits, dependency declarations, compilation, dead code, production clones, and installed distribution smoke |
| `just gate-crap` | Radon complexity at most 10 and CRAP score at most 30 per production function, using coverage from one unit test run |
| `just gate-integration` | Integration fixtures with isolated local state |
| `just gate-deps-vuln` | Vulnerability lookup for the locked dependencies |
| `just gate-runtime-smoke` | Docker validation and an isolated container smoke |
| `just gate-full` | All five gates |

Use `just test` or `just test-optimized` to run the existing suite. A focused gate can run independently while you work on a finding. CI uses the same gates and exercises supported Python versions and platforms.

## Reports

- `just report-clones` writes detector findings. Use `--include-tests` to review repeated fixture and assertion code. The enforced production review lives in `.clone-reports/review.json`. Review both implementations and their callers before extracting shared code. Record an intentional duplication in `.clone-acceptances.json` after checking the exact fragments and documenting why they remain independent.
- `just report-crap` and `just report-coverage` show where code complexity and untested branches overlap. Coverage informs the CRAP gate without a standalone minimum.
- `just report-fitness` writes PySCN and smellcheck reports under `reports/`. Use them to investigate dependencies, cohesion and complexity. Review the affected code before acting on a finding.
- `just check-mutation` is a separate test-strength audit. Run it in an isolated checkout so its generated `mutants/` tree stays separate from other checks.

Use synthetic fixtures in tests and QA reports. Run installed-wheel and Docker probes with isolated state and no access to the live account or service.
