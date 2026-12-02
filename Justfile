set positional-arguments

dev := "uv run --locked --extra dev --group qa"

test *args: format gate-module-boundaries
    {{ dev }} pytest -p no:tach "$@"

test-optimized *args: format gate-module-boundaries
    {{ dev }} python -O -m pytest -p no:tach "$@"

check: format
    {{ dev }} ruff check .
    {{ dev }} tach check --exact

[private]
format:
    {{ dev }} ruff check --fix-only .
    {{ dev }} ruff format .

qa := "uv run --locked --extra dev --group qa"
fitness := "uv run --locked --extra dev --group qa --group fitness"

gate-lock:
    uv lock --check

gate-compile:
    {{qa}} python -m compileall -q src deploy scripts tests

gate-format:
    {{qa}} ruff format --check src deploy scripts tests

gate-lint:
    {{qa}} ruff check src deploy scripts tests

gate-types:
    {{qa}} basedpyright src/samsung_health_cloud deploy scripts

gate-types-tests:
    {{qa}} basedpyright tests --warnings

gate-import-contracts:
    {{qa}} lint-imports

gate-module-boundaries:
    {{qa}} tach check --exact

gate-workflows:
    {{qa}} actionlint

gate-supply-chain-pins:
    {{qa}} python -m scripts.check_supply_chain_pins

gate-suppression-budget:
    {{qa}} python -m scripts.check_suppression_budget

gate-deps-usage:
    {{qa}} deptry src deploy scripts tests

gate-deps-vuln:
    {{qa}} python -m scripts.qa_deps_audit

gate-dead-code:
    {{qa}} vulture

gate-clones:
    {{qa}} python -m scripts.check_clones

report-clones *args:
    {{qa}} python -m scripts.clone_audit {{args}}

gate-package-smoke:
    {{qa}} python -m scripts.qa_package

report-coverage:
    {{qa}} pytest -p no:tach --cov=src/samsung_health_cloud --cov=deploy --cov-report=term-missing

report-crap:
    {{qa}} pytest -p no:tach -m "not integration and not slow" --cov=src/samsung_health_cloud --cov=deploy --cov-report=term-missing --crap --crap-threshold=30 --crap-top-n=30

gate-crap:
    {{qa}} python -m scripts.qa_crap

check-unit:
    {{qa}} pytest -p no:tach -q -m 'not integration and not slow'

gate-integration:
    {{qa}} pytest -p no:tach -q -m 'integration and not slow'

report-fitness:
    mkdir -p reports
    {{qa}} pyscn analyze --select complexity,deadcode,cbo,lcom,deps,communities --min-complexity 0 --min-severity info --min-cbo 0 --json --output reports/fitness-pyscn.tmp.json src deploy
    {{fitness}} python -m scripts.qa_fitness

check-mutation children="4":
    nice -n 19 {{qa}} mutmut run --max-children {{children}}
    {{qa}} mutmut export-cicd-stats
    {{qa}} python -m scripts.check_mutation_gate mutants/mutmut-cicd-stats.json

gate-docker-config:
    {{qa}} python -m scripts.qa_docker_config

gate-runtime-smoke: gate-docker-config
    {{qa}} python -m scripts.qa_runtime

gate-static: gate-lock gate-format gate-lint gate-types gate-types-tests gate-import-contracts gate-module-boundaries gate-workflows gate-supply-chain-pins gate-suppression-budget gate-deps-usage gate-compile gate-dead-code gate-clones gate-package-smoke

gate-full: gate-static gate-crap gate-integration gate-deps-vuln gate-runtime-smoke

check-release-metadata $TITLE="" $BODY="":
    {{qa}} python -m scripts.qa_release_metadata
