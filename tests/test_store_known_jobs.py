import pytest

pytestmark = pytest.mark.db


def _db_id(store, job) -> int:
    return store.get_job_by_identity(job.ats_platform, job.company_slug, job.job_id)["id"]


def test_stored_job_is_known_by_full_identity_or_by_id_under_any_company(store, raw_job_factory):
    store.upsert_jobs([raw_job_factory(ats_platform="linkedin", company_slug="acme-pay", job_id="123")])

    assert store.is_known_job("linkedin", "123", "acme-pay")
    assert store.is_known_job("linkedin", "123", None)
    assert not store.is_known_job("linkedin", "123", "other-co")
    assert not store.is_known_job("linkedin", "456", None)
    assert not store.is_known_job("indeed", "123", None)


def test_dismissed_job_is_known(store, raw_job_factory):
    job = raw_job_factory()
    store.upsert_jobs([job])
    store.update_status(_db_id(store, job), "dismissed", "not a fit")

    assert store.is_known_job(job.ats_platform, job.job_id, job.company_slug)


def test_archived_job_is_not_known_so_seeing_it_again_revives_it(store, raw_job_factory):
    job = raw_job_factory()
    store.upsert_jobs([job])
    store.update_status(_db_id(store, job), "archived")

    assert not store.is_known_job(job.ats_platform, job.job_id, job.company_slug)


def test_archived_job_with_an_application_is_known(store, raw_job_factory):
    job = raw_job_factory()
    store.upsert_jobs([job])
    db_id = _db_id(store, job)
    store.update_application_status(db_id, "applied")
    store.update_status(db_id, "archived")

    assert store.is_known_job(job.ats_platform, job.job_id, job.company_slug)
