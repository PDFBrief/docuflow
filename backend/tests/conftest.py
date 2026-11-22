"""Shared test setup."""
import pytest


@pytest.fixture(autouse=True)
def no_real_company_reranker(monkeypatch):
    """Never load or download the GPU reranker in tests; tests that need it patch get_reranker."""
    from app.services.company_information import cross_reranker
    monkeypatch.setattr(cross_reranker, "get_reranker", lambda: None)

@pytest.fixture(autouse=True)
def line_by_line_extraction(monkeypatch):
    """Pipeline tests script the 'outline' stage; section extraction and the applicant filter
    have their own tests, which switch them on explicitly."""
    monkeypatch.setenv("COMPANY_INFORMATION_SECTION_EXTRACTION", "false")
    monkeypatch.setenv("COMPANY_INFORMATION_APPLICANT_FILTER", "false")
