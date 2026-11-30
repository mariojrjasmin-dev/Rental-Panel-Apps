"""
Iteration 11 retest: booking security/data fixes.
- insurance_number dropped (null) for Dominican Republic pickups, kept for USA
- profile drivers_license NOT updated when booking fails (invalid promo)
- GET /api/bookings/{id} ownership: 404 for non-owner, 200 owner/admin
- admin panel HTML has global esc() helper
"""
import os
import uuid
import pytest
import requests
from datetime import datetime, timedelta

BASE_URL = os.environ.get('EXPO_PUBLIC_BACKEND_URL', '').rstrip('/')
if not BASE_URL:
    pytest.skip("EXPO_PUBLIC_BACKEND_URL not set", allow_module_level=True)

CUST = {"email": "reviewer@damscarrental.com", "password": "ReviewApp2026!"}
ADMIN = {"email": "admin@damscarrental.com", "password": "Admin@123"}
RESET_LICENSE = "DL-TEST-123"
CREATED = []
STATE = {}

DR_CAR = ("69dd1f06a11b586d32ab7a32", {"name": "Santo Domingo Downtown", "lat": 18.47, "lng": -69.89})
US_CAR = ("69e557c90f228141a89f0f46", {"name": "JFK Airport New York", "lat": 40.64, "lng": -73.78})


def _login(creds):
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/login", json=creds)
    if r.status_code != 200:
        pytest.skip(f"login failed for {creds['email']}: {r.status_code}")
    s.headers.update({"Authorization": f"Bearer {r.json()['token']}"})
    return s


@pytest.fixture(scope="module")
def cust():
    return _login(CUST)


@pytest.fixture(scope="module")
def admin():
    return _login(ADMIN)


@pytest.fixture(scope="module", autouse=True)
def cleanup(cust, admin):
    yield
    for bid in CREATED:
        r = admin.post(f"{BASE_URL}/api/admin/bookings/{bid}/force-cancel", json={"reason": "TEST_ cleanup"})
        print(f"cleanup force-cancel {bid}: {r.status_code}")
    # restore reviewer license via a booking? Use DB-free path: profile endpoint if any
    print("NOTE: reviewer license reset is done outside pytest")


def _payload(car_id, loc, days_ahead=70, **extra):
    start = datetime.utcnow() + timedelta(days=days_ahead)
    end = start + timedelta(days=10)
    p = {
        "car_id": car_id,
        "pickup_date": start.strftime("%Y-%m-%dT10:00:00"),
        "dropoff_date": end.strftime("%Y-%m-%dT10:00:00"),
        "pickup_location": loc,
        "dropoff_location": loc,
        "payment_method": "cash",
        "terms_accepted": True,
    }
    p.update(extra)
    return p


class TestInsuranceCountryRule:
    # DR pickup -> insurance stored as null
    def test_dr_insurance_dropped(self, cust):
        r = cust.post(f"{BASE_URL}/api/bookings",
                      json=_payload(*DR_CAR, drivers_license="TEST_DL_DR_11", insurance_number="TEST_INS_DR_DROP"))
        assert r.status_code == 200, r.text
        b = r.json()
        CREATED.append(b["id"])
        assert b["insurance_number"] is None
        g = cust.get(f"{BASE_URL}/api/bookings/{b['id']}")
        assert g.status_code == 200
        assert g.json().get("insurance_number") is None
        assert g.json().get("drivers_license") == "TEST_DL_DR_11"

    # US pickup -> insurance kept
    def test_us_insurance_kept(self, cust):
        r = cust.post(f"{BASE_URL}/api/bookings",
                      json=_payload(*US_CAR, drivers_license="TEST_DL_US_11", insurance_number="TEST_INS_US_KEEP"))
        assert r.status_code == 200, r.text
        b = r.json()
        CREATED.append(b["id"])
        STATE["us_booking"] = b["id"]
        assert b["insurance_number"] == "TEST_INS_US_KEEP"
        g = cust.get(f"{BASE_URL}/api/bookings/{b['id']}")
        assert g.json().get("insurance_number") == "TEST_INS_US_KEEP"
        me = cust.get(f"{BASE_URL}/api/auth/me").json()
        assert me.get("drivers_license") == "TEST_DL_US_11"


class TestLicenseNotSavedOnFailure:
    # invalid promo -> 400 and profile license unchanged
    def test_invalid_promo_does_not_change_license(self, cust):
        before = cust.get(f"{BASE_URL}/api/auth/me").json().get("drivers_license")
        r = cust.post(f"{BASE_URL}/api/bookings",
                      json=_payload(*US_CAR, drivers_license="TEST_DL_SHOULD_NOT_SAVE",
                                    promo_code="TEST_NOPE_INVALID_XYZ"))
        assert r.status_code == 400, r.text
        assert "promo" in r.json()["detail"].lower()
        after = cust.get(f"{BASE_URL}/api/auth/me").json().get("drivers_license")
        assert after == before
        assert after != "TEST_DL_SHOULD_NOT_SAVE"

    # min-days failure (Punta Cana requires 5) also must not change license
    def test_terms_false_does_not_change_license(self, cust):
        before = cust.get(f"{BASE_URL}/api/auth/me").json().get("drivers_license")
        r = cust.post(f"{BASE_URL}/api/bookings",
                      json=_payload(*US_CAR, terms_accepted=False, drivers_license="TEST_DL_TERMS_FAIL"))
        assert r.status_code == 400
        after = cust.get(f"{BASE_URL}/api/auth/me").json().get("drivers_license")
        assert after == before


class TestBookingOwnership:
    # throwaway customer cannot read reviewer's booking
    def test_non_owner_404_owner_admin_200(self, cust, admin):
        bid = STATE.get("us_booking")
        if not bid:
            pytest.skip("no US booking created")
        email = f"test_{uuid.uuid4().hex[:8]}@example.com"
        pw = "TestPass123!"
        other = requests.Session()
        r = other.post(f"{BASE_URL}/api/auth/register", json={
            "email": email, "password": pw, "name": "TEST_ Throwaway",
            "terms_accepted": True, "adult_confirmed": True})
        assert r.status_code in (200, 201), r.text
        tok = r.json().get("token")
        if not tok:
            lr = other.post(f"{BASE_URL}/api/auth/login", json={"email": email, "password": pw})
            tok = lr.json()["token"]
        other.headers.update({"Authorization": f"Bearer {tok}"})
        try:
            g = other.get(f"{BASE_URL}/api/bookings/{bid}")
            assert g.status_code == 404, g.text
            assert "drivers_license" not in g.text or "TEST_DL" not in g.text
            assert cust.get(f"{BASE_URL}/api/bookings/{bid}").status_code == 200
            ga = admin.get(f"{BASE_URL}/api/bookings/{bid}")
            assert ga.status_code == 200, ga.text
            assert ga.json().get("id") == bid
        finally:
            d = other.delete(f"{BASE_URL}/api/auth/account", json={"password": pw, "confirm_phrase": "delete"})
            print(f"throwaway delete: {d.status_code} {d.text[:120]}")

    # invalid id format handling
    def test_invalid_id_format(self, cust):
        r = cust.get(f"{BASE_URL}/api/bookings/not-a-valid-id")
        print(f"invalid id -> {r.status_code}")
        assert r.status_code in (400, 404, 422), f"got {r.status_code}"


class TestAdminPanelEsc:
    def test_admin_panel_has_esc(self):
        r = requests.get(f"{BASE_URL}/api/admin-panel")
        assert r.status_code == 200
        assert "function esc(" in r.text
        assert "${esc(b.drivers_license)}" in r.text
