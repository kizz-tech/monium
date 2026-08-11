.PHONY: test check build

test:
	PYTHONPATH=src python -m unittest discover -s tests -v

check:
	PYTHONPATH=src python -m compileall -q src tests

build:
	python -m pip wheel --no-deps --wheel-dir dist .
