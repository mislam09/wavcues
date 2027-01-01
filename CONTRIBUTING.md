# Contributing

## Set up

Requires Python 3.10+. No runtime dependencies are needed.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e . pytest wavinfo==4.0.2
```

## Run tests

```sh
pytest -v
```

`tests/test_contract.py`, `tests/test_round2.py`, `tests/test_preservation.py` and `tests/test_publish.py` run against the independent chunk walker in `tests/riff_walker.py` and `wavinfo` (when installed). To also run the optional `wavefile@11.0.0` verification check in `test_repair_malformed_fixture`, install `wavefile@11.0.0` with npm and point `WAVCUES_WAVEFILE_DIR` at its package directory:

```sh
WAVCUES_WAVEFILE_DIR=/path/to/node_modules/wavefile pytest -v
```

Bundled fixtures are generated deterministically by `tests/fixtures/make_fixtures.py`. Boundary tests also construct synthetic RIFF bytes in temporary files. The large-file checks need at least 6 GiB free. On macOS, one test creates and mounts a 32 MB exFAT image in the test directory, then removes it. It is skipped elsewhere.

## Add a marker format

1. Add `export_<fmt>` and `import_<fmt>` (if bidirectional) in `src/wavcues/formats.py`, noting the documentation or sample source in a comment.
2. Wire the format name into `export` and/or `import` choices in `src/wavcues/cli.py`.
3. Add round-trip and malformed-input tests in `tests/test_contract.py`, checking `data` and non-cue chunk SHA-256 preservation via `walk_riff`.
