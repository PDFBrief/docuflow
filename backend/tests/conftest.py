"""Shared test setup."""
import pytest


@pytest.fixture(autouse=True)
def no_real_company_reranker(monkeypatch):
    """Never load or download the GPU reranker in tests; tests that need it patch get_reranker."""
    from app.services.company_information import cross_reranker
    monkeypatch.setattr(cross_reranker, "get_reranker", lambda: None)
