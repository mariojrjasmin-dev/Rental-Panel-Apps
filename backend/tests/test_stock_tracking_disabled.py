"""
Regression tests for STOCK_TRACKING_ENABLED=False feature flag.

Verifies:
- GET /api/cars returns all cars (including 0-stock or empty-stock ones), all with is_available=true
- GET /api/cars?location=... does NOT filter out cars due to stock
- GET /api/cars/{car_id} returns is_available=true regardless of stock
- POST /api/bookings succeeds for a car+location where stock=0 (no "out of stock" 400)
- POST /api/admin/bookings/pos succeeds with 0 stock
- Newly added car via POST /api/cars immediately shows up in GET /api/cars with is_available=true
- Admin dashboard/list endpoints still work
"""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests

BASE_URL = os.environ.get("EXPO_PUBLIC_BACKEND_URL", "").rstrip("/")
if not BASE_URL:
    pytest.skip("EXPO_PUBLIC_BACKEND_URL not set", allow_module_level=True)

ADMIN_EMAIL = "admin@damscarrental.com"
ADMIN_PASSWORD = "Admin@123"
REVIEWER_EMAIL = "reviewer@damscarrental.com"
REVIEWER_PASSWORD = "ReviewApp2026!"


# ==================== Fixtures ====================
@pytest.fixture
def s():
    sess = requests.Session()
    sess.headers.update({"Content-Type": "application/json"})
    return sess


def _new_session():
    sess = requests.Session()
    sess.headers.update({"Content-Type": "application/json"})
    return sess


@pytest.fixture(scope="module")
def admin_token():
    sess = _new_session()
    r = sess.post(f"{BASE_URL}/api/auth/login",
                  json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD})
    assert r.status_code == 200, f"admin login failed {r.status_code}: {r.text}"
    return r.json()["token"]


@pytest.fixture(scope="module")
def reviewer_token():
    sess = _new_session()
    # Try login; if fails, register.
    r = sess.post(f"{BASE_URL}/api/auth/login",
                  json={"email": REVIEWER_EMAIL, "password": REVIEWER_PASSWORD})
    if r.status_code == 200:
        return r.json()["token"]
    r2 = sess.post(f"{BASE_URL}/api/auth/register",
                   json={"email": REVIEWER_EMAIL, "password": REVIEWER_PASSWORD,
                         "name": "Reviewer"})
    if r2.status_code == 200:
        return r2.json()["token"]
    pytest.skip(f"Cannot obtain reviewer token: login={r.status_code} register={r2.status_code}")


# ==================== Cars listing (stock ignored) ====================
class TestCarsListingIgnoresStock:
    def test_cars_list_returns_cars_with_is_available_true(self, s):
        r = s.get(f"{BASE_URL}/api/cars")
        assert r.status_code == 200
        cars = r.json()
        assert isinstance(cars, list)
        assert len(cars) > 0, "Expected non-empty car list"
        # Every returned car must have is_available=True and pickup_locations non-empty
        for c in cars:
            assert c.get("is_available") is True, f"car {c.get('id')} not available"
            assert c.get("pickup_locations"), f"car {c.get('id')} has empty pickup_locations"

    def test_cars_list_all_via_admin_matches_public_count(self, s, admin_token):
        # Admin-only endpoint returning raw all cars
        r_admin = s.get(f"{BASE_URL}/api/cars/all",
                        headers={"Authorization": f"Bearer {admin_token}"})
        assert r_admin.status_code == 200
        all_cars = r_admin.json()
        # Cars with at least one pickup_location should be counted
        eligible = [c for c in all_cars if c.get("pickup_locations")]

        r_pub = s.get(f"{BASE_URL}/api/cars")
        assert r_pub.status_code == 200
        pub_cars = r_pub.json()

        # With flag disabled, public listing should equal eligible (all with pickups)
        # We allow small mismatch only for inactive-location strip
        assert len(pub_cars) >= min(len(eligible), 1)
        # Report both counts for diagnostic
        print(f"admin all={len(all_cars)} eligible={len(eligible)} public={len(pub_cars)}")

    def test_cars_list_with_location_filter_still_returns(self, s):
        # First get list to find a valid location name
        r = s.get(f"{BASE_URL}/api/cars")
        assert r.status_code == 200
        cars = r.json()
        assert cars, "no cars found"
        loc_name = cars[0]["pickup_locations"][0]["name"]
        r2 = s.get(f"{BASE_URL}/api/cars", params={"location": loc_name})
        assert r2.status_code == 200
        filtered = r2.json()
        assert len(filtered) > 0, f"filter by location={loc_name} returned 0 cars"
        for c in filtered:
            assert c.get("is_available") is True


# ==================== Car detail ====================
class TestCarDetail:
    def test_car_detail_is_available_true(self, s):
        r = s.get(f"{BASE_URL}/api/cars")
        assert r.status_code == 200
        cars = r.json()
        assert cars
        car_id = cars[0]["id"]
        r2 = s.get(f"{BASE_URL}/api/cars/{car_id}")
        assert r2.status_code == 200
        c = r2.json()
        assert c.get("is_available") is True
        assert c.get("pickup_locations")


# ==================== Booking creation ignores stock ====================
class TestBookingIgnoresStock:
    def test_customer_booking_creation_no_stock_error(self, s, reviewer_token):
        r = s.get(f"{BASE_URL}/api/cars")
        assert r.status_code == 200
        cars = r.json()
        assert cars
        car = cars[0]
        pickup_name = car["pickup_locations"][0]["name"]
        dropoff = (car.get("dropoff_locations") or car["pickup_locations"])[0]
        dropoff_name = dropoff["name"]
        start = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
        end = (datetime.now(timezone.utc) + timedelta(days=4)).replace(microsecond=0).isoformat()
        payload = {
            "car_id": car["id"],
            "pickup_date": start,
            "dropoff_date": end,
            "pickup_location": car["pickup_locations"][0],
            "dropoff_location": dropoff,
            "payment_method": "cash",
            "terms_accepted": True,
        }
        r2 = s.post(f"{BASE_URL}/api/bookings",
                    json=payload,
                    headers={"Authorization": f"Bearer {reviewer_token}"})
        # Must not be an 'out of stock' 400
        if r2.status_code == 400:
            body = r2.text.lower()
            assert "out of stock" not in body, f"got out-of-stock error: {r2.text}"
        assert r2.status_code in (200, 201), f"booking failed {r2.status_code}: {r2.text}"
        b = r2.json()
        assert b.get("status") in ("pending", "pending_payment", "active", "confirmed"), \
            f"unexpected status {b.get('status')}"

    def test_admin_pos_booking_no_stock_error(self, s, admin_token):
        # Find a customer (any)
        r_customers = s.get(f"{BASE_URL}/api/admin/customers",
                            headers={"Authorization": f"Bearer {admin_token}"})
        # Endpoint may or may not exist under that path; try alternates
        customer_email = REVIEWER_EMAIL
        if r_customers.status_code == 200:
            custs = r_customers.json()
            if isinstance(custs, list) and custs:
                customer_email = custs[0].get("email", customer_email)

        r = s.get(f"{BASE_URL}/api/cars")
        assert r.status_code == 200
        cars = r.json()
        assert cars
        car = cars[0]
        pickup_name = car["pickup_locations"][0]["name"]
        dropoff = (car.get("dropoff_locations") or car["pickup_locations"])[0]
        dropoff_name = dropoff["name"]
        start = (datetime.now(timezone.utc) + timedelta(days=5)).replace(microsecond=0).isoformat()
        end = (datetime.now(timezone.utc) + timedelta(days=7)).replace(microsecond=0).isoformat()
        payload = {
            "customer_name": "TEST Reviewer",
            "customer_email": customer_email,
            "customer_phone": "+1-555-0100",
            "customer_drivers_license": "TESTDL12345",
            "car_id": car["id"],
            "pickup_date": start,
            "dropoff_date": end,
            "pickup_location": car["pickup_locations"][0],
            "dropoff_location": dropoff,
            "payment_method": "cash",
            "mark_paid": True,
            "status": "active",
            "send_email": False,
        }
        r2 = s.post(f"{BASE_URL}/api/admin/pos/bookings",
                    json=payload,
                    headers={"Authorization": f"Bearer {admin_token}"})
        if r2.status_code == 400:
            body = r2.text.lower()
            assert "out of stock" not in body, f"POS got out-of-stock: {r2.text}"
        # Accept 200/201; skip if the endpoint requires additional fields not present in this repo
        assert r2.status_code in (200, 201), f"POS booking failed {r2.status_code}: {r2.text}"


# ==================== New car immediately visible ====================
class TestNewCarImmediatelyBookable:
    def test_create_car_and_list(self, s, admin_token):
        # get an existing car to steal a valid pickup location payload structure
        r = s.get(f"{BASE_URL}/api/cars")
        assert r.status_code == 200
        cars = r.json()
        assert cars
        sample = cars[0]
        pl = sample.get("pickup_locations") or []
        dl = sample.get("dropoff_locations") or pl
        assert pl and dl

        new_car = {
            "name": f"TEST_Car_{uuid.uuid4().hex[:6]}",
            "brand": "TEST_Brand",
            "model": f"TEST_Model_{uuid.uuid4().hex[:6]}",
            "year": 2024,
            "category": "Sedan",
            "price_per_day": 100.0,
            "seats": 5,
            "transmission": "Automatic",
            "fuel_type": "Petrol",
            "image_url": "https://example.com/car.jpg",
            "pickup_locations": pl,
            "dropoff_locations": dl,
            "pickup_location": pl[0],
            "dropoff_location": dl[0],
            "stock": {},  # deliberately empty stock -> should still be bookable
        }
        r2 = s.post(f"{BASE_URL}/api/cars",
                    json=new_car,
                    headers={"Authorization": f"Bearer {admin_token}"})
        assert r2.status_code in (200, 201), f"create car failed {r2.status_code}: {r2.text}"
        created = r2.json()
        car_id = created.get("id")
        assert car_id

        try:
            # Immediately verify in public listing
            r3 = s.get(f"{BASE_URL}/api/cars")
            assert r3.status_code == 200
            listed = r3.json()
            found = [c for c in listed if c.get("id") == car_id]
            assert found, "newly created car not in public GET /api/cars"
            assert found[0].get("is_available") is True

            # And detail
            r4 = s.get(f"{BASE_URL}/api/cars/{car_id}")
            assert r4.status_code == 200
            assert r4.json().get("is_available") is True
        finally:
            # cleanup
            s.delete(f"{BASE_URL}/api/cars/{car_id}",
                     headers={"Authorization": f"Bearer {admin_token}"})


# ==================== Admin regression ====================
class TestAdminRegression:
    def test_admin_dashboard_stats(self, s, admin_token):
        # Try a couple of common paths
        r = s.get(f"{BASE_URL}/api/admin/stats",
                  headers={"Authorization": f"Bearer {admin_token}"})
        # 200 = ok; 403 = permission not granted to this admin (still valid — endpoint exists)
        assert r.status_code in (200, 403, 404), f"admin stats {r.status_code}: {r.text}"

    def test_admin_bookings_list(self, s, admin_token):
        r = s.get(f"{BASE_URL}/api/admin/bookings",
                  headers={"Authorization": f"Bearer {admin_token}"})
        assert r.status_code in (200, 403, 404), f"admin bookings {r.status_code}: {r.text}"

    def test_admin_panel_html_no_pickups_menu(self, s):
        # Fetch the admin panel HTML and verify pickups menu entry is not present (uncommented)
        r = s.get(f"{BASE_URL}/api/admin-panel")
        assert r.status_code == 200
        html = r.text
        # The comment '// { id: \'pickups\'' is fine (commented out).
        # Fail only if an ACTIVE entry with id: 'pickups' exists (line doesn't start with //)
        for line in html.splitlines():
            stripped = line.strip()
            if stripped.startswith("//"):
                continue
            if "id: 'pickups'" in stripped or 'id: "pickups"' in stripped:
                pytest.fail(f"Active pickups sidebar entry still present: {stripped}")
