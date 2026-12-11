.PHONY: build test demo bench acceptance clean

PYTHON ?= python3
export PYTHONPATH := python$(if $(PYTHONPATH),:$(PYTHONPATH))

build:
	bash build.sh

test: build
	$(PYTHON) -m unittest discover -s tests -t . -v

demo: build
	$(PYTHON) scripts/chain_demo.py

bench: build
	$(PYTHON) bench/benchmark.py

acceptance:
	bash run_acceptance.sh

clean:
	rm -rf build
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	rm -f results/*.db results/*.db-* results/chain_demo/*.db results/chain_demo/*.db-*
