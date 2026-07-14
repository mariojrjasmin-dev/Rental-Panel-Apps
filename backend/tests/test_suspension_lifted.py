"""
Regression tests: verify the service-suspension feature has been fully lifted.
- Backend middleware does NOT block /api/* traffic (deadline is year 2099)
- /api/system/status returns suspended:false and suspend_at year 2099
- Core customer + admin endpoints return 200 (not 503)
- Admin panel HTML has SVC_BANNER_ENABLED=false and SVC_SUSPEND_AT=2099
"""
import os
import re
import pytest
import requests

BASE_URL = os.environ.get("EXPO_PUBLIC_BACKEND_URL", "").rstrip("/")
if not BASE_URL:
    pytest.skip("EXPO_PUBLIC_BACKEND_URL not set", allow_module_level=True)

ADMIN_EMAIL = "admin@damscarrental.com"
ADMIN_PASSWORD = "Admin@123"
CUSTOMER_EMAIL = "reviewer@damscarrental.com"
CUSTOMER_PASSWORD = "ReviewApp2026!"


@pytest.fixture(scope="module")
def session():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


@pytest.fixture(scope="module")
def admin_token(session):
    r = session.post(
        f"{BASE_URL}/api/auth/login",
        json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
        timeout=15,
    )
    assert r.status_code == 200, f"Admin login failed: {r.status_code} {r.text[:200]}"
    return r.json().get("token")


# ==================== SUSPENSION STATUS ====================
class TestSuspensionStatus:
    def test_system_status_ok(self, session):
        r = session.get(f"{BASE_URL}/api/system/status", timeout=15)
        assert r.status_code == 200
        data = r.json()
        assert data.get("suspended") is False, f"Expected suspended=false, got {data}"
        assert "2099" in str(data.get("suspend_at", "")), f"Expected 2099 suspend_at, got {data}"


# ==================== NO 503 ANYWHERE ====================
class TestNo503Blocking:
    def test_cars_not_blocked(self, session):
        r = session.get(f"{BASE_URL}/api/cars", timeout=15)
        assert r.status_code == 200, f"/api/cars returned {r.status_code}"
        assert r.status_code != 503

    def test_locations_not_blocked(self, session):
        r = session.get(f"{BASE_URL}/api/locations", timeout=15)
        assert r.status_code == 200, f"/api/locations returned {r.status_code}"

    def test_auth_login_not_blocked(self, session):
        r = session.post(
            f"{BASE_URL}/api/auth/login",
            json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
            timeout=15,
        )
        assert r.status_code == 200
        assert r.status_code != 503

    def test_admin_customers_not_blocked(self, session, admin_token):
        r = session.get(
            f"{BASE_URL}/api/admin/customers",
            headers={"Authorization": f"Bearer {admin_token}"},
            timeout=15,
        )
        assert r.status_code == 200, f"admin/customers returned {r.status_code}"
        assert r.status_code != 503

    def test_admin_bookings_not_blocked(self, session, admin_token):
        r = session.get(
            f"{BASE_URL}/api/admin/bookings",
            headers={"Authorization": f"Bearer {admin_token}"},
            timeout=15,
        )
        # Endpoint may not exist as-is, but must NOT return 503
        assert r.status_code != 503, f"Expected non-503, got {r.status_code}"

    def test_customer_login_not_blocked(self, session):
        r = session.post(
            f"{BASE_URL}/api/auth/login",
            json={"email": CUSTOMER_EMAIL, "password": CUSTOMER_PASSWORD},
            timeout=15,
        )
        # login should succeed (or at worst return 401 if creds change) — never 503
        assert r.status_code != 503, f"Customer login blocked with 503: {r.text[:200]}"


# ==================== ADMIN PANEL HTML CONSTANTS ====================
class TestAdminPanelHtml:
    def test_admin_panel_loads(self, session):
        r = session.get(f"{BASE_URL}/api/admin-panel", timeout=15)
        assert r.status_code == 200
        assert "SVC_BANNER_ENABLED" in r.text

    def test_banner_disabled(self, session):
        r = session.get(f"{BASE_URL}/api/admin-panel", timeout=15)
        m = re.search(r"SVC_BANNER_ENABLED\s*=\s*(true|false)", r.text)
        assert m is not None, "SVC_BANNER_ENABLED not found in admin_panel.html"
        assert m.group(1) == "false", f"Expected SVC_BANNER_ENABLED=false, got {m.group(1)}"

    def test_suspend_at_2099(self, session):
        r = session.get(f"{BASE_URL}/api/admin-panel", timeout=15)
        m = re.search(r"SVC_SUSPEND_AT\s*=\s*'([^']+)'", r.text)
        assert m is not None
        assert "2099" in m.group(1), f"Expected 2099 in SVC_SUSPEND_AT, got {m.group(1)}"

    def test_banner_deadline_2099(self, session):
        r = session.get(f"{BASE_URL}/api/admin-panel", timeout=15)
        m = re.search(r"SVC_BANNER_DEADLINE\s*=\s*'([^']+)'", r.text)
        assert m is not None
        assert "2099" in m.group(1), f"Expected 2099 in SVC_BANNER_DEADLINE, got {m.group(1)}"


# ==================== ALLOWLIST REGRESSION ====================
class TestAllowlistedPaths:
    def test_legal_terms(self, session):
        r = session.get(f"{BASE_URL}/api/legal/terms", timeout=15)
        # accept 200 or 404 (route may not exist), but never 503
        assert r.status_code != 503

    def test_admin_panel_path(self, session):
        r = session.get(f"{BASE_URL}/api/admin-panel", timeout=15)
        assert r.status_code == 200
