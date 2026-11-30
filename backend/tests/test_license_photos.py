"""
Iteration 12: Driver's license photo upload (Emergent Object Storage).
- POST /api/users/me/license-photo/{side}: validation (side/type/empty), auth
- GET  /api/users/{me|id}/license-photo/{side}: Bearer or ?token=, owner/admin 200, other 404, none 401
- POST /api/bookings blocked without both photos, succeeds with both
- GET /api/admin/customers/{id} -> license_photo_sides
"""
import os
import base64
import uuid
import pytest
import requests
from datetime import datetime, timedelta

BASE_URL = os.environ.get('EXPO_PUBLIC_BACKEND_URL', '').rstrip('/')
if not BASE_URL:
    pytest.skip("EXPO_PUBLIC_BACKEND_URL not set", allow_module_level=True)

CUST = {"email": "reviewer@damscarrental.com", "password": "ReviewApp2026!"}
ADMIN = {"email": "admin@damscarrental.com", "password": "Admin@123"}
US_CAR = ("69e557c90f228141a89f0f46", {"name": "JFK Airport New York", "lat": 40.64, "lng": -73.78})
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
STATE = {"bookings": []}
FRESH_PW = "TestPass123!"


def _login(creds):
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/login", json=creds)
    if r.status_code != 200:
        pytest.skip(f"login failed for {creds['email']}: {r.status_code}")
    tok = r.json()['token']
    s.headers.update({"Authorization": f"Bearer {tok}"})
    s.token = tok
    return s


def _uid(sess):
    me = sess.get(f"{BASE_URL}/api/auth/me").json()
    return str(me.get("id") or me.get("_id") or me.get("user_id"))


@pytest.fixture(scope="module")
def cust():
    return _login(CUST)


@pytest.fixture(scope="module")
def admin():
    return _login(ADMIN)


@pytest.fixture(scope="module")
def fresh(admin):
    email = f"test_lic_{uuid.uuid4().hex[:8]}@example.com"
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/register", json={
        "email": email, "password": FRESH_PW, "name": "TEST_ License Throwaway",
        "terms_accepted": True, "adult_confirmed": True})
    assert r.status_code in (200, 201), r.text
    tok = r.json().get("token") or s.post(f"{BASE_URL}/api/auth/login", json={"email": email, "password": FRESH_PW}).json()["token"]
    s.headers.update({"Authorization": f"Bearer {tok}"})
    s.token = tok
    s.email = email
    yield s
    for bid in STATE["bookings"]:
        c = admin.post(f"{BASE_URL}/api/admin/bookings/{bid}/force-cancel", json={"reason": "TEST_ cleanup"})
        print(f"cleanup force-cancel {bid}: {c.status_code}")
    d = s.delete(f"{BASE_URL}/api/auth/account", json={"password": FRESH_PW, "confirm_phrase": "delete"})
    print(f"throwaway delete: {d.status_code} {d.text[:120]}")


def _upload(sess, side, data=PNG, ctype="image/png", name="lic.png"):
    return sess.post(f"{BASE_URL}/api/users/me/license-photo/{side}", files={"file": (name, data, ctype)})


def _payload(**extra):
    start = datetime.utcnow() + timedelta(days=80)
    end = start + timedelta(days=10)
    p = {"car_id": US_CAR[0], "pickup_date": start.strftime("%Y-%m-%dT10:00:00"),
         "dropoff_date": end.strftime("%Y-%m-%dT10:00:00"), "pickup_location": US_CAR[1],
         "dropoff_location": US_CAR[1], "payment_method": "cash", "terms_accepted": True}
    p.update(extra)
    return p


class TestUploadValidation:
    # auth required
    def test_upload_requires_auth(self):
        r = requests.post(f"{BASE_URL}/api/users/me/license-photo/front", files={"file": ("a.png", PNG, "image/png")})
        assert r.status_code == 401, r.text

    # invalid side / non-image / empty
    def test_invalid_side(self, fresh):
        r = _upload(fresh, "middle")
        assert r.status_code == 400 and "front" in r.json()["detail"].lower(), r.text

    def test_non_image(self, fresh):
        r = _upload(fresh, "front", data=b"hello", ctype="text/plain", name="a.txt")
        assert r.status_code == 400, r.text

    def test_pdf_rejected(self, fresh):
        r = _upload(fresh, "front", data=b"%PDF-1.4", ctype="application/pdf", name="a.pdf")
        assert r.status_code == 400, r.text

    def test_empty_file(self, fresh):
        r = _upload(fresh, "front", data=b"")
        assert r.status_code == 400 and "empty" in r.json()["detail"].lower(), r.text

    def test_missing_file_field(self, fresh):
        r = fresh.post(f"{BASE_URL}/api/users/me/license-photo/front", files={"other": ("a.png", PNG, "image/png")})
        assert r.status_code in (400, 422), r.text


class TestBookingGateAndFlow:
    # fresh user: no photos -> GET 404, booking 400
    def test_no_photo_get_404(self, fresh):
        r = fresh.get(f"{BASE_URL}/api/users/me/license-photo/front")
        assert r.status_code == 404, r.text

    def test_booking_blocked_without_photos(self, fresh):
        r = fresh.post(f"{BASE_URL}/api/bookings", json=_payload(drivers_license="TEST_DL_LIC12"))
        assert r.status_code == 400 and "upload photos" in r.json()["detail"].lower(), r.text

    def test_booking_blocked_with_front_only(self, fresh):
        u = _upload(fresh, "front")
        assert u.status_code == 200, u.text
        assert u.json()["side"] == "front" and u.json().get("uploaded_at")
        r = fresh.post(f"{BASE_URL}/api/bookings", json=_payload(drivers_license="TEST_DL_LIC12"))
        assert r.status_code == 400 and "front and back" in r.json()["detail"].lower(), r.text
        assert fresh.get(f"{BASE_URL}/api/users/me/license-photo/back").status_code == 404

    def test_booking_ok_with_both(self, fresh):
        u = _upload(fresh, "back", ctype="image/jpeg", name="b.jpg")
        assert u.status_code == 200, u.text
        g = fresh.get(f"{BASE_URL}/api/users/me/license-photo/back")
        assert g.status_code == 200 and g.content == PNG
        assert g.headers["content-type"].startswith("image/jpeg")
        r = fresh.post(f"{BASE_URL}/api/bookings", json=_payload(drivers_license="TEST_DL_LIC12"))
        assert r.status_code == 200, r.text
        STATE["bookings"].append(r.json()["id"])
        # still requires license number + terms
        r2 = fresh.post(f"{BASE_URL}/api/bookings", json=_payload(drivers_license="", terms_accepted=True))
        assert r2.status_code == 400, r2.text

    # replace front photo -> GET returns new bytes
    def test_replace_photo(self, fresh):
        u = _upload(fresh, "front", ctype="image/webp", name="f.webp")
        assert u.status_code == 200
        g = fresh.get(f"{BASE_URL}/api/users/me/license-photo/front")
        assert g.status_code == 200 and g.headers["content-type"].startswith("image/webp")


class TestPhotoAccess:
    def test_owner_bearer_and_token_query(self, cust):
        r = cust.get(f"{BASE_URL}/api/users/me/license-photo/front")
        assert r.status_code == 200 and r.headers["content-type"].startswith("image/"), r.text[:200]
        assert len(r.content) > 0
        q = requests.get(f"{BASE_URL}/api/users/me/license-photo/back", params={"token": cust.token})
        assert q.status_code == 200 and q.headers["content-type"].startswith("image/")
        uid = _uid(cust)
        STATE["reviewer_id"] = uid
        q2 = requests.get(f"{BASE_URL}/api/users/{uid}/license-photo/front", params={"token": cust.token})
        assert q2.status_code == 200

    def test_no_auth_401(self, cust):
        uid = STATE.get("reviewer_id") or _uid(cust)
        assert requests.get(f"{BASE_URL}/api/users/me/license-photo/front").status_code == 401
        assert requests.get(f"{BASE_URL}/api/users/{uid}/license-photo/front").status_code == 401
        assert requests.get(f"{BASE_URL}/api/users/{uid}/license-photo/front", params={"token": "garbage"}).status_code == 401

    def test_admin_200(self, admin, cust):
        uid = STATE.get("reviewer_id") or _uid(cust)
        r = admin.get(f"{BASE_URL}/api/users/{uid}/license-photo/front")
        assert r.status_code == 200 and r.headers["content-type"].startswith("image/")
        q = requests.get(f"{BASE_URL}/api/users/{uid}/license-photo/back", params={"token": admin.token})
        assert q.status_code == 200

    def test_other_customer_404(self, fresh, cust):
        uid = STATE.get("reviewer_id") or _uid(cust)
        r = fresh.get(f"{BASE_URL}/api/users/{uid}/license-photo/front")
        assert r.status_code == 404, r.status_code
        q = requests.get(f"{BASE_URL}/api/users/{uid}/license-photo/front", params={"token": fresh.token})
        assert q.status_code == 404

    def test_invalid_side_get_404(self, cust):
        assert cust.get(f"{BASE_URL}/api/users/me/license-photo/side").status_code == 404

    def test_admin_customer_detail_sides(self, admin, cust, fresh):
        uid = STATE.get("reviewer_id") or _uid(cust)
        r = admin.get(f"{BASE_URL}/api/admin/customers/{uid}")
        assert r.status_code == 200, r.text
        body = r.json()
        u = body.get("customer") or body.get("user") or body
        assert sorted(u.get("license_photo_sides", [])) == ["back", "front"], list(u.keys())
        fid = _uid(fresh)
        r2 = admin.get(f"{BASE_URL}/api/admin/customers/{fid}")
        b2 = r2.json(); u2 = b2.get("customer") or b2.get("user") or b2
        assert sorted(u2.get("license_photo_sides", [])) == ["back", "front"]

    # reviewer can book reusing stored photos
    def test_reviewer_booking_reuses_photos(self, cust, admin):
        r = cust.post(f"{BASE_URL}/api/bookings", json=_payload(drivers_license="DL-TEST-123"))
        assert r.status_code == 200, r.text
        bid = r.json()["id"]
        c = admin.post(f"{BASE_URL}/api/admin/bookings/{bid}/force-cancel", json={"reason": "TEST_ cleanup"})
        print(f"reviewer booking cancel {bid}: {c.status_code}")
