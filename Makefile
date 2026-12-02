DEMO_PORT ?= 18769
DEMO_ACCESS ?= read-only
DEMO_PYTHON ?= /usr/bin/python3
DEMO_TOPOLOGY ?= isp
export DEMO_TOPOLOGY DEMO_PORT DEMO_ACCESS MODE ROLE

.PHONY: demo up build demo-images demo-login demo-access verify
demo:
	$(DEMO_PYTHON) lab/frame_relay/demo.py --access "$$DEMO_ACCESS"

up: demo

build: demo-images

demo-images:
	$(DEMO_PYTHON) lab/frame_relay/demo.py --images-only

demo-login:
	$(DEMO_PYTHON) lab/frame_relay/demo.py --show-login $(if $(ROLE),--login-role "$$ROLE")

demo-access:
	$(DEMO_PYTHON) lab/frame_relay/demo.py --set-access "$$MODE"

verify:
	$(DEMO_PYTHON) lab/frame_relay/demo.py --verify
