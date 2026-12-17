import json
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from app.agents import orchestrator
from app.main import app
from app.routers import review


@pytest.mark.parametrize("stream", [False, True], ids=["http", "sse"])
@pytest.mark.parametrize(
    "synthesis",
    [
        {"error": "upstream failure with internal details"},
        {"summary": "Incomplete synthesis output"},
        {"recommendation": "deny"},
        {
            "recommendation": "pend_for_review",
            "summary": "A valid pend recommendation.",
        },
    ],
    ids=["agent-error", "missing-recommendation", "unsupported-recommendation", "valid-pend"],
)
def test_review_requires_valid_synthesis(monkeypatch, stream, synthesis):
    for name, output in (
        ("run_compliance_review", {"checklist": [], "overall_status": "complete"}),
        (
            "run_clinical_review",
            {"diagnosis_validation": [], "clinical_extraction": {}, "clinical_summary": ""},
        ),
        ("run_coverage_review", {"provider_verification": {}, "criteria_assessment": []}),
        ("_dispatch_synthesis", synthesis),
    ):
        monkeypatch.setattr(orchestrator, name, AsyncMock(return_value=output))

    store = Mock()
    audit_pdf = Mock(return_value=None)
    monkeypatch.setattr(review, "store_review", store)
    monkeypatch.setattr(orchestrator, "generate_audit_justification_pdf", audit_pdf)

    endpoint = "/api/review/stream" if stream else "/api/review"
    response = TestClient(app).post(
        endpoint,
        json={
            "patient_name": "Synthetic Test",
            "patient_dob": "1958-03-15",
            "provider_npi": "1234567890",
            "diagnosis_codes": ["R91.1"],
            "procedure_codes": ["31628"],
            "clinical_notes": "Synthetic test request.",
            "insurance_id": "TEST012345",
        },
    )
    valid = synthesis.get("recommendation") == "pend_for_review"
    if stream:
        assert response.status_code == 200
        events = [
            (event.removeprefix("event: "), json.loads(data.removeprefix("data: ")))
            for block in response.text.split("\n\n")
            if block.startswith("event: ")
            for event, data in [block.splitlines()]
        ]
        progress = [data for kind, data in events if kind == "progress"]
        assert any(event["phase"] == "phase_4" for event in progress) == valid
        terminal = [(kind, data) for kind, data in events if kind != "progress"]
        assert len(terminal) == 1
        kind, payload = terminal[0]
        assert kind == ("result" if valid else "error")
    else:
        assert response.status_code == (200 if valid else 500)
        payload = response.json()

    if valid:
        assert payload["recommendation"] == "pend_for_review"
        assert payload["summary"] == synthesis["summary"]
        store.assert_called_once()
        audit_pdf.assert_called_once()
    else:
        assert "Synthesis failed. No recommendation was generated." in payload["detail"]
        assert "internal details" not in payload["detail"]
        store.assert_not_called()
        audit_pdf.assert_not_called()
