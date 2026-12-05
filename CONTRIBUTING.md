# Contributing

Set up with [uv](https://docs.astral.sh/uv/):

```
uv sync --locked
```

Before opening a pull request, run what CI runs:

```
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run pytest
sam validate --lint --region us-east-1
sam build
```

`sam build` needs a `python3` with pip on the path, which a uv virtual environment does not have, so run it from a shell outside one.

Tests use botocore's `Stubber` or the in-memory fake in `tests/fakes.py`. They never call AWS. Fixtures must be synthetic: do not paste real assessment results, evidence or account identifiers into the repository.

The tools are read-only against AWS Assurance on purpose. A change that calls a write operation needs a good reason and should be discussed in an issue first.
