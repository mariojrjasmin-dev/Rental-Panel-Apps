"""
Driver's license + own-insurance on customer bookings (iteration 10).
Covers: POST /api/bookings license required, terms_accepted still required,
booking stores drivers_license/insurance_number, profile drivers_license update,
admin panel HTML renders license line.
"""
import os
import pytest
import requests
from datetime import datetime, timedelta

BASE_URL = os.environ.get('EXPO_PUBLIC_BACKEND_URL', '').rstrip('/')
if not BASE_URL:
    pytest.skip("EXPO_PUBLIC_BACKEND_URL not set", allow_module_level=True)

CUST = {"email": "reviewer@damscarrental.com", "password": "ReviewApp2026!"}
ADMIN = {"email": "admin@damscarrental.com", "password": "Admin@123"}
CREATED = []


@pytest.fixture(scope="module")
def s():
    x = requests.Session()
    x.headers.update({"Content-Type": "application/json"})
    return x


@pytest.fixture(scope="module")
def ctoken():
    r = requests.post(f"{BASE_URL}/api/auth/login", json=CUST)
    if r.status_code != 200:
        pytest.skip(f"customer login failed {r.status_code}")
    return r.json()["token"]


@pytest.fixture(scope="module")
def atoken():
    r = requests.post(f"{BASE_URL}/api/auth/login", json=ADMIN)
    if r.status_code != 200:
        pytest.skip(f"admin login failed {r.status_code}")
    return r.json()["token"]


@pytest.fixture(scope="module")
def original_license(s, ctoken):
    me = s.get(f"{BASE_URL}/api/auth/me", headers={"Authorization": f"Bearer {ctoken}"}).json()
    return me.get("drivers_license")


@pytest.fixture(scope="module", autouse=True)
def cleanup(s, atoken):
    yield
    for bid in CREATED:
        r = s.post(f"{BASE_URL}/api/admin/bookings/{bid}/force-cancel",
                   headers={"Authorization": f"Bearer {atoken}"}, json={"reason": "TEST_ cleanup"})
        print(f"cleanup force-cancel {bid}: {r.status_code}")


def _payload(car_id, loc, **extra):
    start = datetime.utcnow() + timedelta(days=60)
    end = start + timedelta(days=7)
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


DR_CAR = ("69dd1f06a11b586d32ab7a32", {"name": "Santo Domingo Downtown", "lat": 18.47, "lng": -69.89})
US_CAR = ("69e557c90f228141a89f0f46", {"name": "JFK Airport New York", "lat": 40.64, "lng": -73.78})


class TestDriversLicenseBooking:
    def test_missing_license_400(self, s, ctoken):
        r = s.post(f"{BASE_URL}/api/bookings", json=_payload(*DR_CAR),
                   headers={"Authorization": f"Bearer {ctoken}"})
        assert r.status_code == 400, r.text
        assert "Driver's license number is required" in r.json()["detail"]

    def test_blank_license_400(self, s, ctoken):
        r = s.post(f"{BASE_URL}/api/bookings", json=_payload(*DR_CAR, drivers_license="   "),
                   headers={"Authorization": f"Bearer {ctoken}"})
        assert r.status_code == 400, r.text
        assert "Driver's license" in r.json()["detail"]

    def test_terms_false_400(self, s, ctoken):
        r = s.post(f"{BASE_URL}/api/bookings",
                   json=_payload(*DR_CAR, terms_accepted=False, drivers_license="TEST_DL_X"),
                   headers={"Authorization": f"Bearer {ctoken}"})
        assert r.status_code == 400, r.text
        assert "Terms" in r.json()["detail"]

    def test_success_us_with_insurance_and_profile_update(self, s, ctoken, original_license):
        lic = "TEST_DL_US_998877"
        r = s.post(f"{BASE_URL}/api/bookings",
                   json=_payload(*US_CAR, drivers_license=f"  {lic}  ", insurance_number="TEST_INS_555"),
                   headers={"Authorization": f"Bearer {ctoken}"})
        assert r.status_code == 200, r.text
        b = r.json()
        CREATED.append(b["id"])
        assert b["drivers_license"] == lic
        assert b["insurance_number"] == "TEST_INS_555"
        g = s.get(f"{BASE_URL}/api/bookings/{b['id']}", headers={"Authorization": f"Bearer {ctoken}"})
        assert g.status_code == 200
        assert g.json().get("drivers_license") == lic
        assert g.json().get("insurance_number") == "TEST_INS_555"
        me = s.get(f"{BASE_URL}/api/auth/me", headers={"Authorization": f"Bearer {ctoken}"}).json()
        assert me.get("drivers_license") == lic

    def test_success_dr_no_insurance(self, s, ctoken, original_license):
        lic = original_license or "TEST_DL_DR_1"
        r = s.post(f"{BASE_URL}/api/bookings", json=_payload(*DR_CAR, drivers_license=lic),
                   headers={"Authorization": f"Bearer {ctoken}"})
        assert r.status_code == 200, r.text
        b = r.json()
        CREATED.append(b["id"])
        assert b["drivers_license"] == lic
        assert b["insurance_number"] is None
        me = s.get(f"{BASE_URL}/api/auth/me", headers={"Authorization": f"Bearer {ctoken}"}).json()
        assert me.get("drivers_license") == lic  # restored to original

    def test_admin_bookings_list_includes_license(self, s, atoken):
        assert CREATED, "no bookings created"
        r = s.get(f"{BASE_URL}/api/admin/bookings", headers={"Authorization": f"Bearer {atoken}"})
        assert r.status_code == 200, r.text
        data = r.json()
        items = data if isinstance(data, list) else data.get("bookings") or data.get("items") or []
        mine = [b for b in items if b.get("id") in CREATED]
        assert mine, "created bookings not found in admin list"
        assert all(b.get("drivers_license") for b in mine)

    def test_admin_panel_html_has_license_line(self, s):
        r = s.get(f"{BASE_URL}/api/admin-panel")
        assert r.status_code == 200
        assert "🪪 License:" in r.text
