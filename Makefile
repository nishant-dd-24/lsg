VENV := .venv/bin
.PHONY: test check version

test:
	$(VENV)/pytest -v

check: test
	$(VENV)/lsg --version
	$(VENV)/lsg config check

version:
	$(VENV)/lsg --version
