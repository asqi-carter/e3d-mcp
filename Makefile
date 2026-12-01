# PRD 0022: portable default; still overridable (make PY=...).
PY ?= $(if $(wildcard /opt/venv/bin/python),/opt/venv/bin/python,python3)
# Reference assemblies live in the MAIN checkout's .localfeed (gitignored), so
# executor worktrees resolve them through the git common dir.
E3D_REF_DIR ?= $(abspath $(shell git rev-parse --path-format=absolute --git-common-dir)/../.localfeed/ref)
BRIDGE_SRC ?= $(abspath bridge)
# usd-core venv for tools/omniverse: in the MAIN checkout's .localfeed (gitignored), like the reference assemblies,
# so every executor worktree shares one 29 MB download. It is rebuilt when requirements-usd.txt changes.
FEED_DIR ?= $(abspath $(shell git rev-parse --path-format=absolute --git-common-dir)/../.localfeed)
VENV_USD ?= $(FEED_DIR)/venv-usd
USD_REQ ?= tools/omniverse/requirements-usd.txt
.PHONY: test test-public pytest bridge-build omniverse-test
test: pytest bridge-build omniverse-test
# PRD 0022: pytest only; needs no vendor reference assemblies.
test-public: pytest
pytest:
	$(PY) -m pytest service/tests -q -p no:cacheprovider
bridge-build:
	@test -f "$(E3D_REF_DIR)/Demo3D.Core.dll" || { echo "bridge-build: missing $(E3D_REF_DIR)/Demo3D.Core.dll (.localfeed/README.md)"; exit 2; }
	dotnet build bridge/build/E3dBridge.Linux.csproj -nologo -v q -p:E3D_REF_DIR=$(E3D_REF_DIR) -p:BridgeSrc=$(BRIDGE_SRC) -o /tmp/e3d-bridge-build
omniverse-test:
	@if [ ! -x "$(VENV_USD)/bin/python" ] || ! cmp -s "$(USD_REQ)" "$(VENV_USD)/.requirements-usd.txt"; then \
		echo "omniverse-test: building $(VENV_USD) from $(USD_REQ)"; \
		$(PY) -m venv "$(VENV_USD)" && "$(VENV_USD)/bin/python" -m pip install -q -r "$(USD_REQ)" && cp "$(USD_REQ)" "$(VENV_USD)/.requirements-usd.txt" \
		|| { echo "omniverse-test: could not build $(VENV_USD) (network needed once for usd-core)"; exit 2; }; \
	fi
	"$(VENV_USD)/bin/python" -m pytest tools/omniverse/tests -q -p no:cacheprovider
