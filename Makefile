PYTHON ?= python3
VENV ?= .venv
VENV_PYTHON := $(VENV)/bin/python
TEST_REQUIREMENTS := requirements-test.txt
PYTHON_VERSIONS ?= 3.9 3.10 3.11 3.12 3.13 3.14
TEST_REPORT ?= test-report.md

.PHONY: test-requirements tests

$(VENV_PYTHON):
	$(PYTHON) -m venv $(VENV)

test-requirements: $(VENV_PYTHON)
	PYTHONPATH= $(VENV_PYTHON) -m pip install -r $(TEST_REQUIREMENTS)

tests: test-requirements
	PYTHONPATH= $(VENV_PYTHON) tests/run_matrix.py \
		--versions $(PYTHON_VERSIONS) \
		--report $(TEST_REPORT)
