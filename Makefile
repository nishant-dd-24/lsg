VENV := .venv/bin
LSG_BIN := $(abspath $(VENV)/lsg)
PROCMON_UNIT_SRC := packaging/systemd/lsg-procmon.service
PROCMON_UNIT_DEST := /etc/systemd/system/lsg-procmon.service

.PHONY: test check version install-procmon

test:
	$(VENV)/pytest -v

check: test
	$(VENV)/lsg --version
	$(VENV)/lsg config check

version:
	$(VENV)/lsg --version

install-procmon:
	@test -x "$(LSG_BIN)" || { echo "Missing $(LSG_BIN); create .venv first"; exit 1; }
	sed "s|@LSG_BIN@|$(LSG_BIN)|g" "$(PROCMON_UNIT_SRC)" | sudo tee "$(PROCMON_UNIT_DEST)" >/dev/null
	sudo chmod 0644 "$(PROCMON_UNIT_DEST)"
	sudo systemctl daemon-reload
	@echo "Installed $(PROCMON_UNIT_DEST) using $(LSG_BIN)"
