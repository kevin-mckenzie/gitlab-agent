PYTHON ?= python3
UNIT_DIR ?= $(HOME)/.config/systemd/user

.PHONY: test install
test:
	$(PYTHON) -m unittest discover -s tests -t . -v

install:
	mkdir -p $(UNIT_DIR)
	sed 's|@INSTALL_DIR@|$(CURDIR)|' systemd/gitlab-agent@.service > $(UNIT_DIR)/gitlab-agent@.service
	$(PYTHON) -m agent.poller install-home
	systemctl --user daemon-reload
