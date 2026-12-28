PYTHON ?= python3
export PIP_DISABLE_PIP_VERSION_CHECK := 1
export PIP_CACHE_DIR := $(CURDIR)/.local/cache/pip
export TMPDIR := $(CURDIR)/.local/tmp
export OPENCI_DOWNLOAD_CACHE ?= $(CURDIR)/.local/downloads
.PHONY: hosted build check integration ci

build:
	mkdir -p $(TMPDIR)
	$(PYTHON) -m build
	$(PYTHON) scripts/package.py

hosted: build
	$(PYTHON) scripts/hosted.py

check: hosted
	cfn-lint infra/*.yaml
	$(PYTHON) -m pip install --force-reinstall --no-deps dist/openci_pulumi-*.whl
	$(PYTHON) -m ruff check src tests scripts examples
	$(PYTHON) -m pytest -q -m 'not integration'

integration: check
	$(PYTHON) scripts/download.py
	$(PYTHON) -m pip download -q --only-binary=:all: -d .local/wheels -r src/openci_pulumi/requirements.txt
	$(PYTHON) -m pytest -q -m integration

ci: integration
