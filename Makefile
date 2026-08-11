.PHONY: test check build

test:
	PYTHONPATH=src python -m unittest discover -s tests -v

check:
	PYTHONPATH=src python -m compileall -q src tests

build:
	python -m build --sdist --wheel --outdir dist
