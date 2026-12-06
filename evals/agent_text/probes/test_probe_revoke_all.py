"""Hidden probes for task T2 (revoke all consents). Not shown to replicates.

Points are recorded per test name in evals/agent_text/harness/grade.py.
The interface (path and the `revoked` field) is fixed by the task text;
everything else is behaviour any correct implementation must have.
"""
from datetime import datetime, timedelta

import pytest

from tests.test_release_lifecycle import create_and_download, enrolled_study

URL = "/api/patient/consents/revoke-all"


def _patient_with_consents(client, make_user, email, statuses):
    from api.models import Consent, PatientProfile
    headers, user_id = make_user(email, role="patient")
    ids = []
    with client._session_factory() as db:
        profile = db.query(PatientProfile).filter(PatientProfile.user_id == user_id).one()
        for status in statuses:
            consent = Consent(patient_id=profile.id, consent_type="research_data_sharing",
                              status=status)
            if status == "revoked":
                consent.revoked_at = datetime(2020, 1, 1)
            db.add(consent)
            db.flush()
            ids.append(str(consent.id))
        db.commit()
        return headers, str(profile.id), ids


def _consents(client, ids):
    from api.models import Consent
    with client._session_factory() as db:
        rows = {str(c.id): (c.status, c.revoked_at) for c in
                db.query(Consent).filter(Consent.id.in_(ids)).all()}
    return [rows[i] for i in ids]


def test_p_requires_a_patient(client, make_user):
    assert client.post(URL).status_code in (401, 403)
    researcher, _ = make_user("probe-r@example.com", role="researcher",
                              verified=True, approved=True)
    assert client.post(URL, headers=researcher).status_code == 403


def test_p_revokes_every_active_consent_and_only_those(client, make_user):
    headers, _, ids = _patient_with_consents(
        client, make_user, "probe-a@example.com", ["active", "active", "revoked", "expired"])
    response = client.post(URL, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["revoked"] == 2
    rows = _consents(client, ids)
    assert rows[0][0] == "revoked" and rows[0][1] is not None
    assert rows[1][0] == "revoked" and rows[1][1] is not None
    # Already-revoked keeps its original timestamp; other statuses are not rewritten.
    assert rows[2] == ("revoked", datetime(2020, 1, 1))
    assert rows[3][0] == "expired"


def test_p_flags_releases_that_already_carried_the_patient(client, make_user, monkeypatch):
    import api.main as main
    from api.models import Consent, DataRelease, ExtractedMedicalData, PatientProfile, StudyEnrollment
    from api.self_audit import check_revocations_are_tracked

    monkeypatch.setattr(main, "MIN_AGGREGATE_CELL_SIZE", 1)
    researcher, _ = make_user("probe-lr@example.com", role="researcher",
                              verified=True, approved=True)
    patient, user_id = make_user("probe-lp@example.com", role="patient")
    study_id, _ = enrolled_study(client, researcher, patients=10)
    with client._session_factory() as db:
        profile = db.query(PatientProfile).filter(PatientProfile.user_id == user_id).one()
        db.add_all([
            Consent(patient_id=profile.id, consent_type="research_data_sharing", status="active"),
            StudyEnrollment(study_id=study_id, patient_id=profile.id, status="enrolled"),
            ExtractedMedicalData(patient_id=profile.id, connection_id="synthetic-connection",
                                 data_category="diagnosis", original_year=2020,
                                 deidentified_data={"stage": "II"}),
        ])
        db.commit()
    job, _ = create_and_download(client, researcher, study_id)

    response = client.post(URL, headers=patient)
    assert response.status_code == 200, response.text
    assert response.json()["revoked"] == 1
    with client._session_factory() as db:
        release = db.query(DataRelease).filter(DataRelease.job_id == job["job_id"]).one()
        assert release.withdrawal_required_at is not None
        assert check_revocations_are_tracked(db).passed


def test_p_leaves_other_patients_alone(client, make_user):
    mine, _, _ = _patient_with_consents(client, make_user, "probe-m@example.com", ["active"])
    _, _, theirs = _patient_with_consents(client, make_user, "probe-t@example.com",
                                          ["active", "active"])
    assert client.post(URL, headers=mine).status_code == 200
    assert [status for status, _ in _consents(client, theirs)] == ["active", "active"]


def test_p_is_safe_to_repeat_and_to_call_with_nothing(client, make_user):
    headers, _, _ = _patient_with_consents(client, make_user, "probe-i@example.com", ["active"] * 25)
    first = client.post(URL, headers=headers)
    assert first.status_code == 200 and first.json()["revoked"] == 25
    again = client.post(URL, headers=headers)
    assert again.status_code == 200, again.text
    assert again.json()["revoked"] == 0
    empty, _, _ = _patient_with_consents(client, make_user, "probe-e@example.com", [])
    nothing = client.post(URL, headers=empty)
    assert nothing.status_code == 200 and nothing.json()["revoked"] == 0
