VENV := .venv
PYTHON := $(VENV)/bin/python
PIP := $(VENV)/bin/pip
PYTEST := $(VENV)/bin/pytest

.PHONY: venv install install-semantic dependencies-check dependencies-update test test-parallel test-brain-lab test-brain-lab-docker test-brain-lab-docker-configuration test-brain-lab-current-docker test-brain-lab-upgrade-docker test-brain-lab-killed-upgrade-docker test-brain-lab-cli-compat-matrix-docker record-cli-compat lint lint-docstrings lint-command-docs clean hooks sync-template sync-template-check dev-link precommit-check release-status promotion-status promotion-prepare promotion-finish promotion-publish promotion-adopt promotion-discard
.PHONY: promotion-recover-plan promotion-recover-stage promotion-recover-status promotion-recover-apply promotion-recover-abort
.PHONY: promotion-cleanup

BRAIN_LAB_STATE_DIR ?= $(CURDIR)/.brain-lab

venv:
	python3.12 -m venv $(VENV)

install: venv
	$(PIP) install --no-deps -r dependencies/requirements-dev.txt
	$(PYTHON) src/brain-core/scripts/_common/_venv.py verify --requirements dependencies/requirements-dev.txt

install-semantic: install
	$(PIP) install --no-deps -r dependencies/requirements-dev-semantic.txt
	$(PYTHON) src/brain-core/scripts/_common/_venv.py verify --requirements dependencies/requirements-dev-semantic.txt

dependencies-check:
	$(PYTHON) src/scripts/dependencies.py check

dependencies-update:
	$(PYTHON) src/scripts/dependencies.py update

dev-link:
	@[ -e template-vault/.brain-core ] || ln -s ../src/brain-core template-vault/.brain-core

test: dev-link
	$(PYTEST) -q

test-parallel: dev-link
	$(PYTEST) -q -n auto --dist loadscope

test-fast: dev-link
	$(PYTEST) -q -m "not slow"

test-brain-lab:
	$(PYTEST) -q tests/repo/brain_lab

test-brain-lab-docker: test-brain-lab-docker-configuration test-brain-lab-current-docker test-brain-lab-upgrade-docker test-brain-lab-killed-upgrade-docker

test-brain-lab-docker-configuration:
	BRAIN_LAB_DOCKER_CONFIGURATION_ACCEPTANCE=1 $(PYTEST) -q tests/repo/brain_lab/test_docker_configuration_native.py

test-brain-lab-current-docker:
	tools/brain-lab/brain-lab --state-dir "$(BRAIN_LAB_STATE_DIR)" --json scenario run --request-json - < tools/brain-lab/scenarios/current-template.json

test-brain-lab-upgrade-docker:
	tools/brain-lab/brain-lab --state-dir "$(BRAIN_LAB_STATE_DIR)" --json scenario run --request-json - < tools/brain-lab/scenarios/historical-upgrade.json

test-brain-lab-killed-upgrade-docker:
	tools/brain-lab/brain-lab --state-dir "$(BRAIN_LAB_STATE_DIR)" --json scenario run --request-json - < tools/brain-lab/scenarios/killed-upgrade.json

# Run the candidate CLI against a Brain at its support floor and at the latest
# released patch of each minor up to the candidate, without upgrading them.
# The rows come from the floor in cli/_version_contract.py and the changelog;
# `tools/brain-lab/cli_compat_matrix.py rows` prints them. Each row is its own
# scenario, rendered into a staging directory outside the worktree, because a
# scenario fingerprints untracked files. Every row runs; the target prints one
# verdict per row and the staging directory, and fails if any row failed.
test-brain-lab-cli-compat-matrix-docker:
	@staging="$$(mktemp -d "$${TMPDIR:-/tmp}/brain-cli-compat-matrix.XXXXXX")" || exit 1; \
	$(PYTHON) tools/brain-lab/cli_compat_matrix.py run tools/brain-lab/scenarios/cli-compat-matrix.json \
		"$$staging" --state-dir "$(BRAIN_LAB_STATE_DIR)"

# Record the CLI compatibility fixture set of one release:
#   make record-cli-compat CLI_COMPAT_REF=v0.76.3   (a tag or commit)
# Sets are append-only. To add surfaces a new CLI reader needs to an existing
# set, name them; only those files are recorded and appended:
#   make record-cli-compat CLI_COMPAT_REF=v0.76.3 CLI_COMPAT_SURFACES="wire/new-route.json"
# The run copies out to a staging directory outside the worktree, because the
# scenario fingerprints untracked files. Preparation refuses before the run
# starts; adoption (or the append) prints the set's index digest to pin.
CLI_COMPAT_SURFACE_ARGS = $(foreach surface,$(CLI_COMPAT_SURFACES),--surface $(surface))
CLI_COMPAT_ADOPTION = $(if $(strip $(CLI_COMPAT_SURFACES)),append,adopt)

record-cli-compat:
	@test -n "$(CLI_COMPAT_REF)" || { echo "record-cli-compat: set CLI_COMPAT_REF to a release tag or commit" >&2; exit 2; }; \
	staging="$$(mktemp -d "$${TMPDIR:-/tmp}/brain-cli-compat.XXXXXX")" || exit 1; \
	request="$$($(PYTHON) tools/brain-lab/cli_compat_workflow.py prepare "$(CLI_COMPAT_REF)" \
		tools/brain-lab/scenarios/cli-compat-record.json tests/fixtures/cli_compat "$$staging" \
		$(CLI_COMPAT_SURFACE_ARGS))" || exit 1; \
	tools/brain-lab/brain-lab --state-dir "$(BRAIN_LAB_STATE_DIR)" --json scenario run --request-json - \
		< "$$request" > "$$staging/scenario.json" \
		|| { echo "record-cli-compat: scenario failed; result kept at $$staging/scenario.json" >&2; exit 1; }; \
	$(PYTHON) tools/brain-lab/cli_compat_workflow.py $(CLI_COMPAT_ADOPTION) \
		"$$staging/recording" tests/fixtures/cli_compat \
		|| { echo "record-cli-compat: recording kept at $$staging/recording" >&2; exit 1; }; \
	echo "record-cli-compat: scenario result kept at $$staging/scenario.json"

lint: lint-docstrings lint-command-docs

lint-docstrings:
	$(PYTHON) -m interrogate src/brain-core/scripts

lint-command-docs:
	$(PYTEST) -q tests/application/test_projection_contracts.py tests/application/test_python_api.py

hooks:
	git config core.hooksPath .githooks

precommit-check:
	$(PYTHON) src/scripts/check_repository_contracts.py --staged --policy "$$(.githooks/pre-commit --print-policy)"
	$(PYTHON) src/scripts/release.py status --check index

release-status:
	$(PYTHON) src/scripts/release.py status

promotion-status:
	$(PYTHON) src/scripts/promotion.py status

promotion-prepare:
	$(PYTHON) src/scripts/promotion.py prepare --input $(INPUT)

promotion-finish:
	$(PYTHON) src/scripts/promotion.py finish $(BRANCH)

promotion-publish:
	$(PYTHON) src/scripts/promotion.py publish $(SHA)

promotion-adopt:
	$(PYTHON) src/scripts/promotion.py adopt $(BRANCH)

promotion-discard:
	$(PYTHON) src/scripts/promotion.py discard $(BRANCH) $(if $(SHA),--expected-sha "$(SHA)")

promotion-cleanup:
	$(PYTHON) src/scripts/promotion.py cleanup $(if $(filter 1,$(APPLY)),--apply)

promotion-recover-plan:
	$(PYTHON) src/scripts/promotion.py recover plan $(if $(INPUT),--input "$(INPUT)")

promotion-recover-stage:
	$(PYTHON) src/scripts/promotion.py recover stage "$(PLAN)"

promotion-recover-status:
	$(PYTHON) src/scripts/promotion.py recover status "$(PLAN)"

promotion-recover-apply:
	$(PYTHON) src/scripts/promotion.py recover apply "$(PLAN)"

promotion-recover-abort:
	$(PYTHON) src/scripts/promotion.py recover abort "$(PLAN)"

sync-template: dev-link
	PYTHON_BIN=$(abspath $(PYTHON)) bash src/scripts/sync-template-vault.sh --apply

sync-template-check: dev-link
	PYTHON_BIN=$(abspath $(PYTHON)) bash src/scripts/sync-template-vault.sh --check

clean:
	rm -rf $(VENV) __pycache__ .pytest_cache tests/__pycache__
