"""Shared fixtures: an in-process store, and the priors refresh that makes a freshly written record recallable."""
import pytest

from emily_memory import priors
from emily_memory.store import Store


@pytest.fixture(scope="session")
def store():
    return Store()


@pytest.fixture(scope="session")
def refresh(store):
    return lambda: priors.refresh(store.conn(), store.embed_passages)
