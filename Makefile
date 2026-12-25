VENV := .venv/bin
LSG_BIN := $(abspath $(VENV)/lsg)
PROCMON_UNIT_SRC := packaging/systemd/lsg-procmon.service
PROCMON_UNIT_DEST := /etc/systemd/system/lsg-procmon.service

DATA_HOME := $(or $(XDG_DATA_HOME),$(HOME)/.local/share)
CONFIG_HOME := $(or $(XDG_CONFIG_HOME),$(HOME)/.config)
USER_UNIT_DIR := $(CONFIG_HOME)/systemd/user
APP_DIR := $(DATA_HOME)/applications
ICON_DIR := $(DATA_HOME)/icons/hicolor/scalable/apps

.PHONY: test test-core test-pages test-ui check version install-user install-procmon

# The parts share nothing, and each has its own invisible desktop, so they can run at the same time
test:
	@$(MAKE) --no-print-directory -j3 -Otarget test-core test-pages test-ui

test-core:
	$(VENV)/pytest -q tests --ignore=tests/ui

test-pages:
	$(VENV)/pytest -q tests/ui/test_every_state.py

test-ui:
	$(VENV)/pytest -q tests/ui --ignore=tests/ui/test_every_state.py

check: test
	$(VENV)/lsg --version
	$(VENV)/lsg config check

version:
	$(VENV)/lsg --version

install-user:
	@test -x "$(LSG_BIN)" || { echo "Missing $(LSG_BIN); create .venv first"; exit 1; }
	mkdir -p "$(USER_UNIT_DIR)" "$(APP_DIR)" "$(ICON_DIR)"
	sed "s|@LSG_BIN@|$(LSG_BIN)|g" packaging/systemd/lsg.service > "$(USER_UNIT_DIR)/lsg.service"
	sed "s|@LSG_BIN@|$(LSG_BIN)|g" packaging/systemd/lsg-tray.service > "$(USER_UNIT_DIR)/lsg-tray.service"
	sed "s|@LSG_BIN@|$(LSG_BIN)|g" packaging/desktop/lsg.desktop > "$(APP_DIR)/lsg.desktop"
	install -m 0644 packaging/icons/*.svg "$(ICON_DIR)/"
	@echo "Installed. Start it with:"
	@echo "  systemctl --user daemon-reload"
	@echo "  systemctl --user enable --now lsg.service lsg-tray.service"

install-procmon:
	@test -x "$(LSG_BIN)" || { echo "Missing $(LSG_BIN); create .venv first"; exit 1; }
	sed "s|@LSG_BIN@|$(LSG_BIN)|g" "$(PROCMON_UNIT_SRC)" | sudo tee "$(PROCMON_UNIT_DEST)" >/dev/null
	sudo chmod 0644 "$(PROCMON_UNIT_DEST)"
	sudo systemctl daemon-reload
	@echo "Installed $(PROCMON_UNIT_DEST) using $(LSG_BIN)"
