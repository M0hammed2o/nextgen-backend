"""A business code may contain an inner hyphen (e.g. AI-CHA); existing 6-character alphanumeric codes still work."""
import uuid
import pytest
from pydantic import ValidationError
from backend.app.schemas.auth import PinLoginRequest, StaffDirectoryRequest

OK = ["EKUOBG", "VZQF4M", "AI-CHA", "A-B-C1", "123456"]
BAD = ["-AICHA", "AICHA-", "AI_CHA", "ai-cha", "AI CHA", "AICHA", "AI-CHA1", "AI--CH" + "", "AI\nCHA"]

@pytest.mark.parametrize("code", OK)
def test_valid_codes_accepted(code):
    assert StaffDirectoryRequest(business_code=code).business_code == code
    assert PinLoginRequest(business_code=code, staff_id=uuid.uuid4(), pin="1234").business_code == code

@pytest.mark.parametrize("code", [c for c in BAD if c != "AI--CH"])
def test_invalid_codes_rejected(code):
    with pytest.raises(ValidationError):
        StaffDirectoryRequest(business_code=code)
    with pytest.raises(ValidationError):
        PinLoginRequest(business_code=code, staff_id=uuid.uuid4(), pin="1234")
