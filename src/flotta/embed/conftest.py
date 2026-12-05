"""The embed tests' fixtures: the store suite's own engine-parametrised `store`,
so these run on Postgres too wherever `$PYTEST_POSTGRES_URL` names one (CI)."""

from flotta.test_store import store  # noqa: F401 - a fixture, found by name
