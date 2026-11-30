from dotenv import load_dotenv
from pathlib import Path as _Path
load_dotenv(_Path(__file__).parent / '.env')

from fastapi import FastAPI, APIRouter, HTTPException, Request, Response, Depends, UploadFile, File, Form
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, StreamingResponse
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import UpdateOne
from bson import ObjectId
import os
import json
import logging
import re
import uuid
import secrets
import bcrypt
import jwt
from pathlib import Path
from pydantic import BaseModel, Field
from typing import List, Optional, Dict
from datetime import datetime, timezone, timedelta

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# ==================== EXPO PUSH NOTIFICATIONS ====================
import httpx
import aiosmtplib
from email.message import EmailMessage

EXPO_PUSH_API = "https://exp.host/--/api/v2/push/send"


async def send_expo_push(tokens: List[str], title: str, body: str, data: Optional[Dict] = None) -> Dict:
    """Send a push notification via the Expo Push API.
    Accepts a list of ExponentPushToken[...] strings. Silently skips empty/invalid tokens.
    Returns the parsed Expo response with ticket details and any failed tokens.
    """
    # Filter to valid Expo tokens
    valid_tokens = [t for t in (tokens or []) if isinstance(t, str) and t.startswith(("ExponentPushToken[", "ExpoPushToken["))]
    if not valid_tokens:
        return {"sent": 0, "skipped": True, "tickets": [], "errors": []}

    messages = [
        {
            "to": tok,
            "sound": "default",
            "title": title,
            "body": body,
            "data": data or {},
            "priority": "high",
            "channelId": "default",
        }
        for tok in valid_tokens
    ]

    try:
        async with httpx.AsyncClient(timeout=15) as client_http:
            resp = await client_http.post(
                EXPO_PUSH_API,
                json=messages,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
            raw = resp.json() if resp.status_code == 200 else {}
            tickets = raw.get("data", []) if isinstance(raw, dict) else []
            # Pair each ticket with its target token, collect errors and DeviceNotRegistered tokens
            errors: List[Dict] = []
            invalid_tokens: List[str] = []
            ok_count = 0
            for i, ticket in enumerate(tickets):
                tok = valid_tokens[i] if i < len(valid_tokens) else None
                if isinstance(ticket, dict) and ticket.get("status") == "ok":
                    ok_count += 1
                else:
                    err_code = (ticket.get("details") or {}).get("error") if isinstance(ticket, dict) else None
                    errors.append({
                        "token": tok,
                        "status": ticket.get("status") if isinstance(ticket, dict) else "unknown",
                        "message": ticket.get("message") if isinstance(ticket, dict) else None,
                        "error_code": err_code,
                    })
                    if err_code == "DeviceNotRegistered":
                        invalid_tokens.append(tok)

            # Auto-cleanup: remove DeviceNotRegistered tokens from all users
            removed = 0
            if invalid_tokens:
                try:
                    r = await db.users.update_many(
                        {"push_tokens": {"$in": invalid_tokens}},
                        {"$pull": {"push_tokens": {"$in": invalid_tokens}}},
                    )
                    removed = r.modified_count
                    logger.info(f"Removed {removed} invalid push tokens (DeviceNotRegistered)")
                except Exception as ce:
                    logger.warning(f"Failed to cleanup invalid tokens: {ce}")

            logger.info(f"Expo push: requested={len(valid_tokens)}, accepted={ok_count}, errors={len(errors)}, status={resp.status_code}")
            return {
                "sent": ok_count,
                "requested": len(valid_tokens),
                "errors": errors,
                "invalid_tokens_removed": removed,
                "raw_status": resp.status_code,
            }
    except Exception as e:
        logger.warning(f"Expo push failed: {e}")
        return {"sent": 0, "requested": len(valid_tokens), "error": str(e), "errors": []}


async def send_push_to_user(user_id: str, title: str, body: str, data: Optional[Dict] = None) -> Dict:
    """Look up a user's stored push tokens and send a notification.
    Fails silently (logs warnings) so booking flows are never blocked by push errors.
    """
    try:
        user = await db.users.find_one({"_id": ObjectId(user_id)}) if ObjectId.is_valid(user_id) else None
        if not user:
            return {"sent": 0, "reason": "user_not_found"}
        tokens = user.get("push_tokens") or []
        if not tokens:
            return {"sent": 0, "reason": "no_tokens"}
        return await send_expo_push(tokens, title, body, data)
    except Exception as e:
        logger.warning(f"send_push_to_user error: {e}")
        return {"sent": 0, "error": str(e)}


async def send_push_to_admins(title: str, body: str, data: Optional[Dict] = None) -> Dict:
    """Broadcast a notification to ALL admins (e.g., new booking alerts)."""
    try:
        admins = await db.users.find({"role": "admin"}, {"push_tokens": 1}).to_list(50)
        all_tokens: List[str] = []
        for a in admins:
            all_tokens.extend(a.get("push_tokens") or [])
        # De-duplicate
        all_tokens = list(set(all_tokens))
        return await send_expo_push(all_tokens, title, body, data)
    except Exception as e:
        logger.warning(f"send_push_to_admins error: {e}")
        return {"sent": 0, "error": str(e)}



# ==================== EMAIL NOTIFICATIONS (SMTP) ====================
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM_EMAIL = os.environ.get("SMTP_FROM_EMAIL", SMTP_USER)
SMTP_FROM_NAME = os.environ.get("SMTP_FROM_NAME", "DAMS Car Rental")
# Public base URL — used to build absolute logo/asset URLs in outbound emails.
# Resolution order:
#   1. PUBLIC_BASE_URL  (set this explicitly in production for multi-tenant deploys)
#   2. FRONTEND_URL     (legacy fallback)
#   3. Production host  (single-tenant safe default — the actual deployed host,
#                        NOT the preview URL which 404s outside the dev sandbox).
PUBLIC_BASE_URL = (
    os.environ.get("PUBLIC_BASE_URL")
    or os.environ.get("FRONTEND_URL")
    or "https://rental-routes.emergent.host"
).rstrip("/")
EMAIL_LOGO_URL = f"{PUBLIC_BASE_URL}/api/assets/logo.png"
# Default BCC for system notifications. Empty → no BCC.
# Password-reset emails intentionally bypass this for privacy.
EMAIL_BCC = os.environ.get("EMAIL_BCC", "info@damsrentacar.com").strip()


async def send_email(to: str, subject: str, html: str, text: Optional[str] = None, bcc: Optional[str] = None, include_default_bcc: bool = True) -> Dict:
    """Send an email via SMTP (SMTP2GO). Fire-and-forget; never raises to caller.
    `include_default_bcc` toggles whether EMAIL_BCC (e.g. info@damsrentacar.com)
    is added as a hidden recipient. Caller can pass include_default_bcc=False
    for sensitive emails (password reset codes) where BCC is undesirable.
    """
    if not (SMTP_HOST and SMTP_USER and SMTP_PASSWORD and to):
        return {"ok": False, "error": "SMTP not configured or no recipient"}
    try:
        msg = EmailMessage()
        msg["From"] = f'{SMTP_FROM_NAME} <{SMTP_FROM_EMAIL}>'
        msg["To"] = to
        msg["Subject"] = subject
        # Collect BCC recipients (header is NOT set; passed via recipients list).
        bcc_list: List[str] = []
        if bcc:
            bcc_list.extend([b.strip() for b in bcc.split(",") if b.strip()])
        if include_default_bcc and EMAIL_BCC and EMAIL_BCC.lower() != to.lower():
            bcc_list.append(EMAIL_BCC)
        msg.set_content(text or "Please open this email in an HTML-capable client.")
        msg.add_alternative(html, subtype="html")
        recipients = [to] + bcc_list
        await aiosmtplib.send(
            msg, hostname=SMTP_HOST, port=SMTP_PORT,
            username=SMTP_USER, password=SMTP_PASSWORD,
            start_tls=True, timeout=15,
            recipients=recipients,
        )
        if bcc_list:
            logger.info(f"Email sent to {to} (BCC: {','.join(bcc_list)}) (subject: {subject!r})")
        else:
            logger.info(f"Email sent to {to} (subject: {subject!r})")
        return {"ok": True}
    except Exception as e:
        logger.warning(f"Email send to {to} failed: {e}")
        return {"ok": False, "error": str(e)}


def _email_template(title: str, intro: str, body_blocks_html: str, cta_label: Optional[str] = None, cta_url: Optional[str] = None) -> str:
    cta = ""
    if cta_label and cta_url:
        cta = f'<a href="{cta_url}" style="display:inline-block;background:#FF3B30;color:#fff;text-decoration:none;padding:14px 28px;border-radius:8px;font-weight:700;margin-top:24px">{cta_label}</a>'
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f5f5f5;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif">
  <div style="max-width:600px;margin:0 auto;background:#fff;padding:32px 24px">
    <div style="text-align:center;margin-bottom:24px">
      <img src="{EMAIL_LOGO_URL}" alt="DAMS Rent a Car" width="180" style="display:inline-block;max-width:180px;height:auto;border:0;outline:none;text-decoration:none" />
    </div>
    <h1 style="color:#0a0a0a;font-size:22px;font-weight:800;margin:0 0 12px">{title}</h1>
    <p style="color:#555;font-size:15px;line-height:1.5;margin:0 0 20px">{intro}</p>
    {body_blocks_html}
    {cta}
    <hr style="border:0;border-top:1px solid #eee;margin:32px 0">
    <p style="color:#999;font-size:12px;line-height:1.5;margin:0;text-align:center">
      You are receiving this email because you made a booking with DAMS Rent a Car.<br>
      Need help? Reply to this email or contact us at {SMTP_FROM_EMAIL}.
    </p>
  </div>
</body></html>"""


def _tax_label(country: str | None) -> str:
    """Return the localized name of the sales/VAT tax for a country.

    - Dominican Republic → ITBIS
    - everything else    → Tax
    """
    if not country:
        return "Tax"
    c = country.strip().lower()
    if c in ("dominican republic", "republica dominicana", "república dominicana", "do", "dom", "rd", "dr"):
        return "ITBIS"
    return "Tax"


def _booking_summary_block(booking: dict) -> str:
    car = booking.get("car_name") or "Vehicle"
    pickup_date = (str(booking.get("pickup_date") or ""))[:10]
    drop_date = (str(booking.get("dropoff_date") or ""))[:10]
    pickup_loc = (booking.get("pickup_location") or {}).get("name", "—")
    drop_loc = (booking.get("dropoff_location") or {}).get("name", "—")
    total = booking.get("total_price") or 0
    subtotal = booking.get("subtotal") or 0
    tax = booking.get("tax_amount") or 0
    rows = [
        ("Vehicle", car),
        ("Pickup", f"{pickup_date} · {pickup_loc}"),
        ("Drop-off", f"{drop_date} · {drop_loc}"),
        ("Subtotal", f"${float(subtotal):,.2f}"),
    ]
    # Extra mileage charges (only after drop-off, only if applied)
    extra_fee = float(booking.get("extra_mileage_fee") or 0)
    if extra_fee > 0:
        extra_km = booking.get("extra_mileage_km") or 0
        rate = float(booking.get("extra_mileage_rate") or 0)
        rows.append((f"Extra Mileage ({extra_km} km × ${rate:.2f})", f"<strong style='color:#a05a00'>${extra_fee:,.2f}</strong>"))
    rows += [
        (_tax_label((booking.get("pickup_location") or {}).get("country")), f"${float(tax):,.2f}"),
        ("Total", f"<strong style='color:#FF3B30'>${float(total):,.2f}</strong>"),
        ("Payment", (booking.get("payment_method") or "—").upper()),
    ]
    # Odometer readings if recorded by admin
    if booking.get("odometer_in") is not None:
        rows.append(("Odometer at Pickup", f"{int(booking['odometer_in']):,} km"))
    if booking.get("odometer_out") is not None:
        rows.append(("Odometer at Drop-off", f"{int(booking['odometer_out']):,} km"))
    rows_html = "".join(
        f"<tr><td style='padding:8px 0;color:#666;font-size:13px'>{k}</td>"
        f"<td style='padding:8px 0;color:#0a0a0a;font-size:13px;text-align:right;font-weight:600'>{v}</td></tr>"
        for k, v in rows
    )
    # Separate refundable deposit notice (not added to total)
    deposit = float(booking.get("deposit") or 0)
    deposit_block = ""
    if deposit > 0:
        deposit_block = (
            "<div style='background:#eaf3ff;border:1px solid #0a84ff;border-radius:10px;padding:12px 14px;margin:12px 0;font-size:13px'>"
            "<div style='font-size:11px;font-weight:700;color:#0a3d80;letter-spacing:0.5px;text-transform:uppercase;margin-bottom:4px'>"
            "💼 Refundable Security Deposit</div>"
            f"<div style='color:#0a3d80;font-weight:800;font-size:16px'>${deposit:,.2f} USD</div>"
            "<div style='color:#1d4f8f;font-size:12px;margin-top:2px'>"
            "Collected at pickup. Refunded at drop-off if no damages or extras are owed. Not included in the total above."
            "</div></div>"
        )
    return (
        "<div style='background:#fafafa;border-radius:12px;padding:16px;margin:16px 0'>"
        "<div style='font-size:11px;font-weight:700;color:#999;letter-spacing:1px;text-transform:uppercase;margin-bottom:8px'>Booking summary</div>"
        f"<table style='width:100%;border-collapse:collapse'>{rows_html}</table>"
        f"</div>{deposit_block}"
    )


async def send_booking_email(event: str, booking: dict, user_email: Optional[str] = None) -> Dict:
    to = user_email or booking.get("user_email")
    if not to:
        return {"ok": False, "error": "no_recipient"}
    car = booking.get("car_name") or "your vehicle"
    short_id = str(booking.get("id") or "")[-8:].upper()
    summary = _booking_summary_block(booking)
    cfgs = {
        "created": {
            "subject": f"Booking received · #{short_id}",
            "title": "We received your booking!",
            "intro": f"Thank you for choosing DAMS Car Rental. Your booking for <strong>{car}</strong> is now pending payment confirmation.",
        },
        "payment_confirmed": {
            "subject": f"Payment confirmed · #{short_id}",
            "title": "Your booking is confirmed!",
            "intro": f"We have received payment for your booking of <strong>{car}</strong>. See you at pickup!",
        },
        "status_active": {
            "subject": f"Rental started · #{short_id}",
            "title": "Your rental is now active",
            "intro": f"Your rental of <strong>{car}</strong> has begun. Drive safely!",
        },
        "status_completed": {
            "subject": f"Thank you for renting with us · #{short_id}",
            "title": "Rental completed — thank you!",
            "intro": f"Your rental of <strong>{car}</strong> has been completed. We hope you enjoyed your trip!",
        },
        "cancelled": {
            "subject": f"Booking cancelled · #{short_id}",
            "title": "Booking cancelled",
            "intro": f"Your booking of <strong>{car}</strong> has been cancelled. If this was unexpected, please contact us.",
        },
    }
    cfg = cfgs.get(event)
    if not cfg:
        return {"ok": False, "error": f"unknown_event:{event}"}
    html = _email_template(cfg["title"], cfg["intro"], summary)
    return await send_email(to, cfg["subject"], html)


# MongoDB connection
mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ['DB_NAME']]

# JWT config
JWT_ALGORITHM = "HS256"

def get_jwt_secret():
    return os.environ["JWT_SECRET"]

# Password helpers
def hash_password(password: str) -> str:
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(password.encode("utf-8"), salt).decode("utf-8")

def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))

# Token helpers
def create_access_token(user_id: str, email: str) -> str:
    payload = {"sub": user_id, "email": email, "exp": datetime.now(timezone.utc) + timedelta(hours=24), "type": "access"}
    return jwt.encode(payload, get_jwt_secret(), algorithm=JWT_ALGORITHM)

def create_refresh_token(user_id: str) -> str:
    payload = {"sub": user_id, "exp": datetime.now(timezone.utc) + timedelta(days=7), "type": "refresh"}
    return jwt.encode(payload, get_jwt_secret(), algorithm=JWT_ALGORITHM)

# Auth helper
async def get_current_user(request: Request) -> dict:
    token = request.cookies.get("access_token")
    if not token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        payload = jwt.decode(token, get_jwt_secret(), algorithms=[JWT_ALGORITHM])
        if payload.get("type") != "access":
            raise HTTPException(status_code=401, detail="Invalid token type")
        user = await db.users.find_one({"_id": ObjectId(payload["sub"])})
        if not user:
            raise HTTPException(status_code=401, detail="User not found")
        user["_id"] = str(user["_id"])
        user.pop("password_hash", None)
        return user
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")

# Optional auth (returns None if no token)
async def get_optional_user(request: Request) -> Optional[dict]:
    try:
        return await get_current_user(request)
    except HTTPException:
        return None

# Emergent Google Auth helper
async def get_current_user_google(request: Request) -> dict:
    session_token = request.cookies.get("session_token")
    if not session_token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            session_token = auth_header[7:]
    if not session_token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    
    session = await db.user_sessions.find_one({"session_token": session_token}, {"_id": 0})
    if not session:
        raise HTTPException(status_code=401, detail="Invalid session")
    
    expires_at = session.get("expires_at")
    if isinstance(expires_at, str):
        expires_at = datetime.fromisoformat(expires_at)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at < datetime.now(timezone.utc):
        raise HTTPException(status_code=401, detail="Session expired")
    
    user = await db.users.find_one({"user_id": session["user_id"]}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    return user

# Unified auth helper - checks both JWT and Google session
async def get_authenticated_user(request: Request) -> dict:
    # Try JWT first
    try:
        return await get_current_user(request)
    except HTTPException:
        pass
    # Try Google session
    try:
        return await get_current_user_google(request)
    except HTTPException:
        pass
    raise HTTPException(status_code=401, detail="Not authenticated")

# ============================================================
# RBAC: Role-Based Access Control for Admin Panel
# ============================================================
# Each permission gates a specific menu/action in the admin panel.
# Legacy admins (role='admin' without an explicit permissions list) are
# treated as Super Admins so the original `admin@damscarrental.com` keeps
# full access without a migration.
ALL_PERMISSIONS: Dict[str, str] = {
    "dashboard.view":        "View dashboard & analytics",
    "reports.view":          "View reports",
    "reports.export":        "Export data (CSV/JSON)",
    "bookings.view":         "View bookings list",
    "bookings.edit":         "Update booking status",
    "bookings.cancel":       "Cancel individual bookings",
    "bookings.bulk_cancel":  "Bulk-cancel pending pickups",
    "pickups.view":          "View Pickups & Drop-offs operations page",
    "pickups.confirm":       "Confirm pickups & drop-offs (adjusts stock)",
    "cars.view":             "View car inventory",
    "cars.create":           "Create new cars",
    "cars.edit":             "Edit existing cars",
    "cars.delete":           "Delete cars",
    "cars.stock":            "Manage per-location stock",
    "customers.view":        "View customer list",
    "customers.edit":        "Edit customer details",
    "customers.reset_password": "Reset customer passwords",
    "locations.view":        "View locations",
    "locations.edit":        "Create/edit/delete locations (incl. tax & refuel)",
    "promo.view":            "View promo codes",
    "promo.manage":          "Create/edit/delete promo codes",
    "settings.view":         "View settings (terms, privacy, etc)",
    "settings.manage":       "Edit terms, privacy, payment reminders",
    "logo.manage":           "Upload/change app logo",
    "notifications.send":    "Send push notifications",
    "admins.manage":         "Manage admin users & permissions (Super Admin)",
    "audit.view":            "View audit log",
}

PRESET_ROLES: Dict[str, dict] = {
    "super_admin": {
        "name": "Super Admin",
        "description": "Full access including admin user management",
        "permissions": list(ALL_PERMISSIONS.keys()),
    },
    "manager": {
        "name": "Manager",
        "description": "Operational access — no admin user management, no settings",
        "permissions": [
            "dashboard.view", "reports.view", "reports.export",
            "bookings.view", "bookings.edit", "bookings.cancel", "bookings.bulk_cancel",
            "pickups.view", "pickups.confirm",
            "cars.view", "cars.create", "cars.edit", "cars.stock",
            "customers.view", "customers.edit",
            "locations.view",
            "promo.view", "promo.manage",
            "notifications.send",
        ],
    },
    "front_desk": {
        "name": "Front Desk",
        "description": "Bookings + customers + pickup operations (read-only on cars/locations)",
        "permissions": [
            "dashboard.view",
            "bookings.view", "bookings.edit", "bookings.cancel",
            "pickups.view", "pickups.confirm",
            "customers.view", "customers.edit",
            "cars.view", "locations.view",
        ],
    },
    "read_only": {
        "name": "Read Only",
        "description": "View everything; edit nothing",
        "permissions": [
            "dashboard.view", "reports.view",
            "bookings.view", "pickups.view",
            "cars.view", "customers.view",
            "locations.view", "promo.view", "settings.view", "audit.view",
        ],
    },
}


def get_user_permissions(user: dict) -> set:
    """Resolve effective permission set for an admin user."""
    if not user or user.get("role") != "admin":
        return set()
    perms = user.get("permissions")
    if isinstance(perms, list) and perms:
        # Filter to known permissions only (defensive)
        return {p for p in perms if p in ALL_PERMISSIONS}
    # Legacy admin with no explicit perms → full super-admin access
    return set(ALL_PERMISSIONS.keys())


def has_permission(user: dict, perm: str) -> bool:
    return perm in get_user_permissions(user)


async def require_admin(request: Request) -> dict:
    """Auth + must be an admin (any role/permission set)."""
    user = await get_authenticated_user(request)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    return user


async def require_super_admin(request: Request) -> dict:
    """Auth + must have admins.manage permission (super admin)."""
    user = await require_admin(request)
    if not has_permission(user, "admins.manage"):
        raise HTTPException(status_code=403, detail="Super Admin only")
    return user


async def require_permission(request: Request, perm: str) -> dict:
    """Auth + must have specific permission."""
    user = await require_admin(request)
    if not has_permission(user, perm):
        raise HTTPException(status_code=403, detail=f"Missing permission: {perm}")
    return user


# ---- Audit log ----
async def log_admin_action(actor: dict, action: str, target: str = "",
                           meta: Optional[dict] = None, request: Optional[Request] = None):
    """Insert an audit log entry. Failure is non-fatal (logs warning only)."""
    try:
        ip = None
        if request is not None:
            ip = (request.client.host if request.client else None)
        await db.audit_log.insert_one({
            "actor_id": str(actor.get("_id") or ""),
            "actor_email": actor.get("email") or "",
            "actor_name": actor.get("name") or "",
            "action": action,
            "target": target,
            "meta": meta or {},
            "ip": ip,
            "created_at": datetime.now(timezone.utc),
        })
    except Exception as e:
        logger.warning(f"audit_log insert failed (action={action}): {e}")
# ============================================================
# END RBAC
# ============================================================


# Pydantic models
class RegisterRequest(BaseModel):
    email: str
    password: str
    name: str
    phone: Optional[str] = None
    terms_accepted: bool = False
    adult_confirmed: bool = False  # 18+ self-declaration (required by rental law)

class LoginRequest(BaseModel):
    email: str
    password: str

class ForgotPasswordRequest(BaseModel):
    email: str

class ResetPasswordRequest(BaseModel):
    email: str
    code: str
    new_password: str

class CarCreate(BaseModel):
    name: str
    brand: str
    model: str
    year: int
    category: str
    price_per_day: float
    seats: int
    bags: int = 2
    min_booking_days: int = 1
    transmission: str = "Automatic"
    fuel_type: str = "Gasoline"
    description: str = ""
    image_url: str = ""
    images: List[str] = []  # Additional photos beyond the primary image_url
    pickup_location: Optional[Dict] = None  # DEPRECATED — kept for backward compat (mirrors pickup_locations[0])
    dropoff_location: Optional[Dict] = None  # DEPRECATED — kept for backward compat
    pickup_locations: List[Dict] = []  # Multi-select: list of {name, lat, lng}
    dropoff_locations: List[Dict] = []  # Multi-select: list of {name, lat, lng}
    available: bool = True
    # Inventory: how many physical units of this car the company owns/offers.
    # A car is considered bookable when ACTIVE (picked-up) bookings < units_available.
    # DEPRECATED in favour of per-location `stock`. Kept for read backward-compat.
    units_available: int = 1
    # Per-location stock map. Keys are location names, values are unit counts.
    # Example: {"Punta Cana Airport": 3, "Bavaro Beach Hub": 2}
    # A car is bookable AT a pickup location when stock[locationName] > 0.
    # On admin-confirmed PICKUP we decrement stock[pickup_location]; on admin-confirmed
    # DROP-OFF we increment stock[dropoff_location] — so the inventory follows the car.
    stock: Dict[str, int] = {}
    # Mileage & premium features
    unlimited_mileage: bool = True
    mileage_limit: Optional[int] = None  # km/day cap when unlimited_mileage = False
    deposit: float = 0.0  # Refundable security deposit per vehicle (collected at pickup, not added to grand total)
    min_driver_age: int = 21
    android_auto: bool = False
    apple_carplay: bool = False
    blind_spot_warning: bool = False
    gps: bool = False
    keyless_entry: bool = False
    sunroof: bool = False

class CarUpdate(BaseModel):
    name: Optional[str] = None
    brand: Optional[str] = None
    model: Optional[str] = None
    year: Optional[int] = None
    category: Optional[str] = None
    price_per_day: Optional[float] = None
    seats: Optional[int] = None
    bags: Optional[int] = None
    min_booking_days: Optional[int] = None
    transmission: Optional[str] = None
    fuel_type: Optional[str] = None
    description: Optional[str] = None
    image_url: Optional[str] = None
    images: Optional[List[str]] = None
    pickup_location: Optional[Dict] = None  # DEPRECATED — kept for backward compat
    dropoff_location: Optional[Dict] = None  # DEPRECATED — kept for backward compat
    pickup_locations: Optional[List[Dict]] = None  # Multi-select list
    dropoff_locations: Optional[List[Dict]] = None  # Multi-select list
    available: Optional[bool] = None
    units_available: Optional[int] = None
    stock: Optional[Dict[str, int]] = None
    unlimited_mileage: Optional[bool] = None
    mileage_limit: Optional[int] = None
    deposit: Optional[float] = None
    min_driver_age: Optional[int] = None
    android_auto: Optional[bool] = None
    apple_carplay: Optional[bool] = None
    blind_spot_warning: Optional[bool] = None
    gps: Optional[bool] = None
    keyless_entry: Optional[bool] = None
    sunroof: Optional[bool] = None

class BookingCreate(BaseModel):
    car_id: str
    pickup_date: str
    dropoff_date: str
    pickup_location: Dict
    dropoff_location: Dict
    payment_method: str = "cash"
    promo_code: Optional[str] = None
    refuel_opted_in: bool = False
    terms_accepted: bool = False
    drivers_license: Optional[str] = None
    insurance_number: Optional[str] = None


# ==================== PROMO CODES ====================
class PromoCodeCreate(BaseModel):
    code: str
    discount_type: str  # "percent" | "fixed"
    discount_value: float
    max_uses: int = 0  # 0 = unlimited
    expires_at: Optional[str] = None  # ISO date string or null
    min_amount: float = 0.0
    active: bool = True


class PromoCodeUpdate(BaseModel):
    code: Optional[str] = None
    discount_type: Optional[str] = None
    discount_value: Optional[float] = None
    max_uses: Optional[int] = None
    expires_at: Optional[str] = None
    min_amount: Optional[float] = None
    active: Optional[bool] = None


class PromoValidateRequest(BaseModel):
    code: str
    subtotal: float


def _validate_promo(promo: dict, subtotal: float):
    """Pure function; returns (is_valid, reason, discount_amount)."""
    if not promo.get("active", True):
        return False, "This promo code is inactive", 0.0
    max_uses = int(promo.get("max_uses") or 0)
    used = int(promo.get("used_count") or 0)
    if max_uses > 0 and used >= max_uses:
        return False, "This promo code has reached its usage limit", 0.0
    expires_at = promo.get("expires_at")
    if expires_at:
        try:
            if isinstance(expires_at, str):
                exp = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            else:
                exp = expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) > exp:
                return False, "This promo code has expired", 0.0
        except Exception:
            pass
    min_amt = float(promo.get("min_amount") or 0)
    if subtotal < min_amt:
        return False, f"Minimum subtotal of ${min_amt:.2f} required", 0.0
    # Compute discount
    dtype = (promo.get("discount_type") or "percent").lower()
    value = float(promo.get("discount_value") or 0)
    if dtype == "percent":
        discount = round(subtotal * (value / 100), 2)
    else:  # fixed
        discount = round(value, 2)
    # Cap discount at subtotal
    discount = min(discount, subtotal)
    return True, "ok", discount


def _serialize_promo(p: dict) -> dict:
    p["id"] = str(p.pop("_id"))
    if isinstance(p.get("expires_at"), datetime):
        p["expires_at"] = p["expires_at"].isoformat()
    if isinstance(p.get("created_at"), datetime):
        p["created_at"] = p["created_at"].isoformat()
    return p


# Promo code endpoints are registered later in the file (after api_router is defined).



class CheckoutRequest(BaseModel):
    booking_id: str
    origin_url: str

class LocationCreate(BaseModel):
    name: str
    address: str
    city: str
    country: str
    lat: float
    lng: float
    type: str = "both"  # pickup, dropoff, both
    tax_rate: float = 0.0  # percentage e.g. 18.0 for 18%
    min_booking_days: int = 1
    insurance_included: bool = False
    refuel_amount: float = 0.0  # flat fee for pre-paid refuel option (0 = disabled)
    # ---- Mileage policy (per location) ----
    unlimited_mileage: bool = True
    mileage_limit_per_day: Optional[int] = None  # km/day cap when unlimited_mileage = False
    extra_mileage_charge: float = 1.0  # $ per km charged for overage at this location
    active: bool = True  # When False, hidden from customers and rejected by /bookings

class LocationUpdate(BaseModel):
    name: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    country: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    type: Optional[str] = None
    tax_rate: Optional[float] = None
    min_booking_days: Optional[int] = None
    insurance_included: Optional[bool] = None
    refuel_amount: Optional[float] = None
    unlimited_mileage: Optional[bool] = None
    mileage_limit_per_day: Optional[int] = None
    extra_mileage_charge: Optional[float] = None
    active: Optional[bool] = None

class ReviewCreate(BaseModel):
    car_id: str
    rating: int  # 1-5
    comment: str = ""

# App setup
app = FastAPI()
api_router = APIRouter(prefix="/api")

# ==================== SERVICE SUSPENSION (HARD BLOCK) ====================
# After SERVICE_SUSPEND_AT_UTC, all /api/* requests return HTTP 503.
# Currently disabled — set to year 2099 so the middleware is effectively inert.
# To re-arm the suspension, change SERVICE_SUSPEND_AT_UTC to the desired date
# and redeploy the backend.
import datetime as _svc_dt
SERVICE_SUSPEND_AT_UTC = _svc_dt.datetime(2099, 1, 1, 0, 0, 0, tzinfo=_svc_dt.timezone.utc)

# Endpoints that stay reachable even during suspension so the admin panel HTML
# and legal pages can still render the "Service Blocked" screen properly.
_SUSPENSION_ALLOWLIST_PREFIXES = (
    "/api/admin-panel",     # admin panel HTML (renders its own overlay)
    "/api/legal/",           # legal pages remain accessible
    "/api/system/status",    # allow clients to poll suspension status
)

def _is_service_suspended() -> bool:
    return _svc_dt.datetime.now(_svc_dt.timezone.utc) >= SERVICE_SUSPEND_AT_UTC

@app.middleware("http")
async def _service_suspension_middleware(request, call_next):
    """Return 503 for API traffic once the suspension deadline has passed."""
    try:
        path = request.url.path or ""
        if path.startswith("/api/") and not any(path.startswith(p) for p in _SUSPENSION_ALLOWLIST_PREFIXES):
            if _is_service_suspended():
                # Choose message based on whether the caller is targeting an admin route.
                is_admin = path.startswith("/api/admin/")
                payload = {
                    "detail": (
                        "Service is blocked, please connect to your portal."
                        if is_admin
                        else "System is suspended please contact the administrator."
                    ),
                    "suspended": True,
                    "suspended_at": SERVICE_SUSPEND_AT_UTC.isoformat(),
                }
                from fastapi.responses import JSONResponse
                return JSONResponse(status_code=503, content=payload,
                                    headers={"Retry-After": "3600"})
    except Exception:
        # Never let the middleware itself crash the request — fall through.
        pass
    return await call_next(request)

@app.get("/api/system/status")
async def _service_suspension_status():
    """Lightweight endpoint clients can poll to learn if the service is suspended."""
    suspended = _is_service_suspended()
    return {
        "suspended": suspended,
        "suspend_at": SERVICE_SUSPEND_AT_UTC.isoformat(),
        "user_message": "System is suspended please contact the administrator.",
        "admin_message": "Service is blocked, please connect to your portal.",
    }

# ==================== AUTH ROUTES ====================

@api_router.post("/auth/register")
async def register(req: RegisterRequest, response: Response):
    email = req.email.lower().strip()
    # Terms must be explicitly accepted at signup (required for app store / legal compliance)
    if not req.terms_accepted:
        raise HTTPException(status_code=400, detail="You must accept the Rental Terms & Conditions to create an account.")
    # 18+ self-declaration (required by car rental industry / DR law)
    if not req.adult_confirmed:
        raise HTTPException(status_code=400, detail="You must confirm you are 18 years or older to register.")
    if not req.password or len(req.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")
    if not req.name or not req.name.strip():
        raise HTTPException(status_code=400, detail="Name is required.")
    existing = await db.users.find_one({"email": email})
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered")
    
    hashed = hash_password(req.password)
    user_doc = {
        "email": email,
        "password_hash": hashed,
        "name": req.name,
        "phone": (req.phone or "").strip() or None,
        "role": "user",
        "terms_accepted_at": datetime.now(timezone.utc),
        "adult_confirmed_at": datetime.now(timezone.utc),  # legal proof of 18+ self-declaration
        "created_at": datetime.now(timezone.utc),
    }
    result = await db.users.insert_one(user_doc)
    user_id = str(result.inserted_id)
    
    access_token = create_access_token(user_id, email)
    refresh_token = create_refresh_token(user_id)
    response.set_cookie(key="access_token", value=access_token, httponly=True, secure=False, samesite="lax", max_age=3600, path="/")
    response.set_cookie(key="refresh_token", value=refresh_token, httponly=True, secure=False, samesite="lax", max_age=604800, path="/")
    
    return {"id": user_id, "email": email, "name": req.name, "role": "user", "token": access_token}

@api_router.post("/auth/login")
async def login(req: LoginRequest, request: Request, response: Response):
    email = req.email.lower().strip()
    
    # Brute force check
    ip = request.client.host if request.client else "unknown"
    identifier = f"{ip}:{email}"
    attempt = await db.login_attempts.find_one({"identifier": identifier})
    if attempt and attempt.get("count", 0) >= 5:
        lockout_until = attempt.get("locked_until")
        if lockout_until and lockout_until.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc):
            raise HTTPException(status_code=429, detail="Too many attempts. Try again later.")
        else:
            await db.login_attempts.delete_one({"identifier": identifier})
    
    user = await db.users.find_one({"email": email})
    if not user or not verify_password(req.password, user["password_hash"]):
        # Increment failed attempts
        await db.login_attempts.update_one(
            {"identifier": identifier},
            {"$inc": {"count": 1}, "$set": {"locked_until": datetime.now(timezone.utc) + timedelta(minutes=15)}},
            upsert=True
        )
        raise HTTPException(status_code=401, detail="Invalid email or password")
    
    # Clear attempts on success
    await db.login_attempts.delete_one({"identifier": identifier})
    
    user_id = str(user["_id"])
    access_token = create_access_token(user_id, email)
    refresh_token = create_refresh_token(user_id)
    response.set_cookie(key="access_token", value=access_token, httponly=True, secure=False, samesite="lax", max_age=3600, path="/")
    response.set_cookie(key="refresh_token", value=refresh_token, httponly=True, secure=False, samesite="lax", max_age=604800, path="/")
    
    return {"id": user_id, "email": email, "name": user["name"], "role": user.get("role", "user"), "token": access_token}

@api_router.get("/auth/me")
async def get_me(request: Request):
    user = await get_authenticated_user(request)
    return user


# ==================== APPLE SIGN IN (App Store guideline 4.8) ====================
# Apple's identity token is a JWT signed with one of Apple's rotating public
# keys (RS256). We fetch the JWKS once and cache it via PyJWKClient. No
# Apple-side server secret is needed for native-app verification — the JWT
# is self-contained.
APPLE_JWKS_URL = "https://appleid.apple.com/auth/keys"
APPLE_ISSUER = "https://appleid.apple.com"
# Allowed audiences = your iOS bundle identifier(s). Multiple supported in
# case dev / staging / prod bundles differ. Configurable via env so EAS
# builds can override without code changes.
APPLE_ALLOWED_AUDIENCES = [
    a.strip() for a in os.environ.get(
        "APPLE_ALLOWED_AUDIENCES",
        # Bundle IDs that may appear as the JWT `aud` claim from Apple.
        #   - com.damsrentacar.app: production iOS bundle (declared in app.json)
        #   - com.damscarrental.app / com.damscarrental: legacy / alternate
        #   - host.exp.Exponent: Expo Go (development)
        #   - app.emergent.rentalroutes8c25bea5: Emergent EAS-managed TestFlight build
        "com.damsrentacar.app,com.damscarrental.app,com.damscarrental,host.exp.Exponent,app.emergent.rentalroutes8c25bea5",
    ).split(",") if a.strip()
]
_apple_jwk_client: Optional[jwt.PyJWKClient] = None


def _get_apple_jwk_client() -> jwt.PyJWKClient:
    """Lazy-init a JWKS client so we don't make a network call at import time."""
    global _apple_jwk_client
    if _apple_jwk_client is None:
        _apple_jwk_client = jwt.PyJWKClient(APPLE_JWKS_URL, cache_keys=True)
    return _apple_jwk_client


class AppleAuthRequest(BaseModel):
    identity_token: str
    # First-call optional fields. Apple only returns the full name on the
    # FIRST authorization (and never again). We persist it then.
    full_name: Optional[str] = None
    email: Optional[str] = None  # fallback if backend can't parse from JWT


def _verify_apple_token(identity_token: str) -> dict:
    """Verify and decode Apple's identity_token JWT.

    Returns the verified payload {sub, email, ...} on success.
    Raises HTTPException(401) on any verification failure.
    """
    if not identity_token or len(identity_token) < 20:
        raise HTTPException(status_code=400, detail="Missing or invalid identity_token")

    # Peek at the unverified payload first so we can produce a useful error
    # message that shows the actual `aud` claim. This is critical for
    # diagnosing bundle-id mismatches in production where we can't easily
    # see the token. The payload is NOT trusted until full verify below.
    try:
        unverified = jwt.decode(identity_token, options={"verify_signature": False})
        token_aud = unverified.get("aud")
        token_iss = unverified.get("iss")
        logger.info("Apple JWT inspection: aud=%s iss=%s allowed_auds=%s",
                    token_aud, token_iss, APPLE_ALLOWED_AUDIENCES)
    except Exception:
        token_aud = None

    try:
        client = _get_apple_jwk_client()
        signing_key = client.get_signing_key_from_jwt(identity_token)
        # Decode with full validation. We accept any of our configured
        # bundle IDs as the audience.
        payload = jwt.decode(
            identity_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=APPLE_ALLOWED_AUDIENCES if APPLE_ALLOWED_AUDIENCES else None,
            issuer=APPLE_ISSUER,
            options={
                "verify_signature": True,
                "verify_aud": bool(APPLE_ALLOWED_AUDIENCES),
                "verify_iss": True,
                "verify_exp": True,
            },
        )
        return payload
    except jwt.InvalidAudienceError:
        logger.warning("Apple JWT rejected: audience mismatch (token_aud=%s allowed=%s)",
                       token_aud, APPLE_ALLOWED_AUDIENCES)
        # Surface the actual `aud` in the error so the operator can add it to
        # APPLE_ALLOWED_AUDIENCES env var without redeploying just to read logs.
        raise HTTPException(
            status_code=401,
            detail=f"Apple token: audience mismatch (got '{token_aud}', expected one of {APPLE_ALLOWED_AUDIENCES})"
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Apple token expired, please retry sign-in")
    except jwt.InvalidIssuerError:
        raise HTTPException(status_code=401, detail="Apple token: invalid issuer")
    except jwt.InvalidSignatureError:
        raise HTTPException(status_code=401, detail="Apple token signature invalid")
    except jwt.PyJWTError as e:
        logger.warning("Apple JWT decode failed: %s", e)
        raise HTTPException(status_code=401, detail="Apple token verification failed")
    except Exception as e:
        logger.exception("Apple JWT verify unexpected error: %s", e)
        raise HTTPException(status_code=500, detail="Apple sign-in verification error")


@api_router.post("/auth/apple")
async def apple_sign_in(req: AppleAuthRequest, response: Response):
    """Mobile-app Apple Sign In.

    Flow:
      1. Mobile app calls `AppleAuthentication.signInAsync(...)` and gets
         back an `identityToken`. It posts here with that token + optional
         `full_name` (only present on first sign-in).
      2. We verify the JWT against Apple's JWKS.
      3. We look up or create a user keyed by `apple_sub`.
      4. We return the same `{id, email, name, role, token}` shape as
         `/auth/login` so the mobile auth context handles it identically.
    """
    payload = _verify_apple_token(req.identity_token)

    apple_sub = (payload.get("sub") or "").strip()
    apple_email = (payload.get("email") or req.email or "").strip().lower()
    email_verified = bool(payload.get("email_verified") in (True, "true"))
    is_private_email = bool(payload.get("is_private_email") in (True, "true"))

    if not apple_sub:
        raise HTTPException(status_code=400, detail="Apple token missing user id (sub)")

    # 1. Look up existing user by apple_sub (the stable identifier).
    user = await db.users.find_one({"apple_sub": apple_sub})

    # 2. If not found, also try the email (account-linking for users who
    #    previously signed up with email/password and now want to use Apple).
    if not user and apple_email:
        user = await db.users.find_one({"email": apple_email})
        if user:
            # Link the Apple identity to the existing email account.
            await db.users.update_one(
                {"_id": user["_id"]},
                {"$set": {
                    "apple_sub": apple_sub,
                    "apple_linked_at": datetime.now(timezone.utc),
                    "apple_email_private": is_private_email,
                }},
            )
            user["apple_sub"] = apple_sub

    # 3. Brand-new user — create the record.
    if not user:
        # Apple only returns `email` on the FIRST authorization. If we don't
        # have one, we still allow account creation using the `sub` as a
        # synthetic local handle so we don't lose the sign-in.
        if not apple_email:
            apple_email = f"apple_{apple_sub[:24].replace('.', '')}@privaterelay.appleid.com"
        # Name: Apple sends `name.firstName` / `name.lastName` on first auth
        # in the native iOS flow. The mobile client passes it via full_name.
        display_name = (req.full_name or "").strip() or apple_email.split("@", 1)[0]

        new_doc = {
            "email": apple_email,
            "name": display_name,
            "role": "user",
            "provider": "apple",
            "apple_sub": apple_sub,
            "apple_email_private": is_private_email,
            "apple_email_verified": email_verified,
            "adult_confirmed": True,         # Apple SIWA: minors are 13+ on Apple ID
            "adult_confirmed_at": datetime.now(timezone.utc),
            "terms_accepted": True,
            "terms_accepted_at": datetime.now(timezone.utc),
            "password_hash": None,
            "created_at": datetime.now(timezone.utc),
        }
        ins = await db.users.insert_one(new_doc)
        user = await db.users.find_one({"_id": ins.inserted_id})
        logger.info(f"Apple Sign In: NEW user email={apple_email!r} sub={apple_sub[:12]}…")
    else:
        logger.info(f"Apple Sign In: returning user email={user.get('email')!r} sub={apple_sub[:12]}…")

    user_id = str(user["_id"])
    email_for_jwt = (user.get("email") or apple_email)
    access_token = create_access_token(user_id, email_for_jwt)
    refresh_token = create_refresh_token(user_id)
    response.set_cookie(key="access_token", value=access_token, httponly=True, secure=False, samesite="lax", max_age=3600, path="/")
    response.set_cookie(key="refresh_token", value=refresh_token, httponly=True, secure=False, samesite="lax", max_age=604800, path="/")

    return {
        "id": user_id,
        "email": email_for_jwt,
        "name": user.get("name", ""),
        "role": user.get("role", "user"),
        "provider": user.get("provider", "apple"),
        "token": access_token,
    }


@api_router.post("/auth/logout")
async def logout(response: Response):
    response.delete_cookie("access_token", path="/")
    response.delete_cookie("refresh_token", path="/")
    response.delete_cookie("session_token", path="/")
    return {"message": "Logged out"}


# ==================== CHANGE PASSWORD (logged-in, no email code) ====================
class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


# ==================== DELETE ACCOUNT (App Store guideline 5.1.1(v)) ====================
class DeleteAccountRequest(BaseModel):
    # Required for email accounts; ignored for OAuth-only accounts where the
    # JWT itself proves identity (Google / Apple).
    password: Optional[str] = None
    # Two-step safety: client must echo back this string verbatim before we'll
    # actually delete. Prevents accidental taps and bot-driven mass deletion.
    confirm_phrase: Optional[str] = None


@api_router.delete("/auth/account")
async def delete_account(req: DeleteAccountRequest, request: Request, response: Response):
    """Permanently deletes the authenticated user's account.

    What gets DELETED:
      - users document
      - password reset codes
      - push notification tokens
      - uploaded files referenced by this user (license / ID photos, etc.)
      - refresh tokens / sessions

    What gets ANONYMIZED (kept for admin / financial / tax records):
      - bookings: user_id → "[deleted]", customer_name / customer_email /
        customer_phone replaced with "[deleted]", and a `deleted_user_at`
        timestamp set.

    Required by App Store guideline 5.1.1(v) — every app that creates
    accounts must offer in-app deletion.
    """
    user = await get_authenticated_user(request)
    user_id = user.get("id")
    user_email = (user.get("email") or "").lower().strip()
    if not user_id and not user_email:
        raise HTTPException(status_code=401, detail="Not authenticated")

    # Admins cannot delete their own account through this endpoint — they
    # must do it via the Admin Panel's user management (safer, requires a
    # second admin to confirm). This prevents an admin from accidentally
    # nuking the only admin in the system.
    if user.get("role") == "admin":
        raise HTTPException(
            status_code=403,
            detail="Admin accounts cannot be deleted from the mobile app. Contact another admin to remove your account from the Admin Panel.",
        )

    # Two-step confirm phrase (case-insensitive). Helps satisfy "verifiable
    # action by the user" requirement on App Store reviews.
    expected_phrase = "delete"
    if (req.confirm_phrase or "").strip().lower() != expected_phrase:
        raise HTTPException(
            status_code=400,
            detail=f"To confirm permanent deletion, set confirm_phrase to '{expected_phrase}'.",
        )

    # Re-fetch the full user doc so we can verify password and find file refs.
    full = None
    try:
        if user_id:
            full = await db.users.find_one({"_id": ObjectId(user_id)})
    except Exception:
        full = None
    if not full and user_email:
        full = await db.users.find_one({"email": user_email})
    if not full:
        raise HTTPException(status_code=404, detail="User not found")

    # Password re-check for email accounts. OAuth-only accounts (Google /
    # Apple) skip this — possession of a valid JWT is sufficient proof and
    # they may have no password set.
    has_password = bool(full.get("password_hash"))
    if has_password:
        if not req.password:
            raise HTTPException(status_code=400, detail="Password is required to delete this account.")
        if not verify_password(req.password, full["password_hash"]):
            raise HTTPException(status_code=400, detail="Password is incorrect.")

    now = datetime.now(timezone.utc)
    deletion_id = str(full["_id"])

    # ---- 1. Anonymize bookings (keep history for financial records) ----
    try:
        anon_set = {
            "user_id": "[deleted]",
            "customer_name": "[deleted]",
            "customer_email": "[deleted]",
            "customer_phone": "[deleted]",
            "deleted_user_at": now,
            "deleted_user_id_ref": deletion_id,
        }
        # Match by both stored user id AND email since legacy bookings used
        # different keys at different points in the schema.
        b_res = await db.bookings.update_many(
            {"$or": [
                {"user_id": deletion_id},
                {"user_id": str(full.get("_id"))},
                {"customer_email": {"$regex": f"^{re.escape(user_email)}$", "$options": "i"}} if user_email else {"_id": None},
            ]},
            {"$set": anon_set},
        )
        bookings_anonymized = int(b_res.modified_count or 0)
    except Exception as _e:
        logger.warning(f"booking anonymization failed for {deletion_id}: {_e}")
        bookings_anonymized = 0

    # ---- 2. Delete uploaded files referenced on the user doc ----
    files_deleted = 0
    try:
        uploads_dir = _Path(__file__).parent / "uploads"
        for field in ("license_photo", "id_photo", "avatar", "profile_picture"):
            ref = full.get(field)
            if not ref:
                continue
            # ref might be a full URL or just a filename. Extract the filename.
            fname = str(ref).rsplit("/", 1)[-1].strip()
            if not fname or "/" in fname or ".." in fname:
                continue
            f = uploads_dir / fname
            if f.exists() and f.is_file():
                try:
                    f.unlink()
                    files_deleted += 1
                except Exception:
                    pass
    except Exception as _e:
        logger.warning(f"file cleanup failed for {deletion_id}: {_e}")

    # ---- 3. Delete companion docs (push tokens, reset codes, sessions) ----
    pt_deleted = 0
    rc_deleted = 0
    rt_deleted = 0
    try:
        pt_deleted = (await db.push_tokens.delete_many({"$or": [
            {"user_id": deletion_id},
            {"email": user_email} if user_email else {"_id": None},
        ]})).deleted_count
    except Exception:
        pass
    try:
        if user_email:
            rc_deleted = (await db.password_reset_codes.delete_many({"email": user_email})).deleted_count
    except Exception:
        pass
    try:
        rt_deleted = (await db.refresh_tokens.delete_many({"$or": [
            {"user_id": deletion_id},
            {"email": user_email} if user_email else {"_id": None},
        ]})).deleted_count
    except Exception:
        pass

    # ---- 4. Finally, delete the user record itself ----
    await db.users.delete_one({"_id": full["_id"]})

    # ---- 5. Clear cookies / session on the response ----
    response.delete_cookie("refresh_token", path="/")
    response.delete_cookie("session_token", path="/")

    logger.info(
        f"ACCOUNT DELETED uid={deletion_id} email={user_email!r} "
        f"bookings_anonymized={bookings_anonymized} files={files_deleted} "
        f"push_tokens={pt_deleted} reset_codes={rc_deleted} refresh_tokens={rt_deleted}"
    )
    return {
        "deleted": True,
        "bookings_anonymized": bookings_anonymized,
        "files_deleted": files_deleted,
        "push_tokens_deleted": pt_deleted,
    }


@api_router.post("/auth/change-password")
async def change_password(req: ChangePasswordRequest, request: Request):
    """Logged-in user changes their own password by providing the current one.
    Currently exposed to ADMINS ONLY in production (mobile customers use the
    Forgot-Password email-code flow). The mobile app does NOT call this.
    """
    user = await get_authenticated_user(request)
    # Restrict to admin role for now (per business requirement).
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Only admins can change their password here. Customers should use Forgot Password.")
    # Re-fetch the FULL user doc (incl. password_hash) — get_authenticated_user strips it.
    full = None
    try:
        if user.get("id"):
            full = await db.users.find_one({"_id": ObjectId(user["id"])})
    except Exception:
        full = None
    if not full and user.get("email"):
        full = await db.users.find_one({"email": user["email"]})
    if not full or not full.get("password_hash"):
        raise HTTPException(status_code=400, detail="No password is set on this account.")
    if not verify_password(req.current_password, full["password_hash"]):
        raise HTTPException(status_code=400, detail="Current password is incorrect.")
    new_pwd = (req.new_password or "").strip()
    if len(new_pwd) < 8:
        raise HTTPException(status_code=400, detail="New password must be at least 8 characters.")
    new_hash = hash_password(new_pwd)
    await db.users.update_one(
        {"_id": full["_id"]},
        {"$set": {"password_hash": new_hash, "password_updated_at": datetime.now(timezone.utc)}},
    )
    logger.info(f"Password changed for admin {user.get('email')}")
    return {"ok": True, "message": "Password updated successfully."}


# ==================== PASSWORD RESET (6-DIGIT CODE) ====================
import secrets as _secrets

PASSWORD_RESET_TTL_MIN = 15  # codes expire after 15 minutes
PASSWORD_RESET_MAX_ATTEMPTS = 5  # max wrong-code submissions per code

@api_router.post("/auth/forgot-password")
async def forgot_password(req: ForgotPasswordRequest):
    """Send a 6-digit reset code to the user's email via SMTP2GO.
    Always returns success-shaped response (even if email not found) to avoid email enumeration."""
    email = (req.email or "").lower().strip()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")

    user = await db.users.find_one({"email": email})
    # We always claim success to prevent attackers enumerating registered emails.
    response_payload = {"ok": True, "message": "If an account exists for this email, a reset code has been sent."}

    if not user:
        return response_payload

    # Generate 6-digit numeric code (zero-padded), store hash + expiry.
    code = f"{_secrets.randbelow(1_000_000):06d}"
    code_hash = hash_password(code)  # bcrypt-style hash (same helper as user passwords)
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=PASSWORD_RESET_TTL_MIN)
    await db.password_resets.update_one(
        {"email": email},
        {"$set": {
            "email": email,
            "code_hash": code_hash,
            "expires_at": expires_at,
            "attempts": 0,
            "used": False,
            "created_at": datetime.now(timezone.utc),
        }},
        upsert=True,
    )

    # Best-effort email delivery. Logs but does not fail the API if SMTP is down.
    try:
        subject = "DAMS Rent a Car — Password reset code"
        html = (
            f"<div style='font-family: -apple-system, Segoe UI, Roboto, Arial, sans-serif; max-width:520px; margin:0 auto; padding:24px; color:#0a0a0a;'>"
            f"<div style='text-align:center;margin-bottom:20px'>"
            f"<img src='{EMAIL_LOGO_URL}' alt='DAMS Rent a Car' width='180' style='display:inline-block;max-width:180px;height:auto;border:0;outline:none;text-decoration:none' />"
            f"</div>"
            f"<h2 style='margin:0 0 12px;color:#FF3B30'>Password reset</h2>"
            f"<p>Hi {user.get('name','there')},</p>"
            f"<p>Use the following 6-digit code to reset your account password. It expires in {PASSWORD_RESET_TTL_MIN} minutes.</p>"
            f"<div style='font-size:36px;font-weight:900;letter-spacing:8px;background:#f5f5f5;padding:16px;text-align:center;border-radius:12px;margin:16px 0'>{code}</div>"
            f"<p style='color:#666;font-size:13px'>If you didn't request this, you can safely ignore this email.</p>"
            f"<p style='color:#999;font-size:11px;margin-top:24px;text-align:center'>— DAMS Rent a Car, S.R.L.</p>"
            f"</div>"
        )
        text = f"Your DAMS Rent a Car password reset code is {code}. It expires in {PASSWORD_RESET_TTL_MIN} minutes."
        await send_email(email, subject, html, text, include_default_bcc=False)
    except Exception as e:
        logger.exception(f"Password reset email failed for {email}: {e}")

    return response_payload


# ==================== SSO USER MIGRATION (one-time admin tool) ====================
# Apple Sign-In and Google Sign-In were removed from the customer UI in
# v1.2.0. Users who previously authenticated via SSO no longer have a way to
# log in. This admin-only endpoint emails them a password-reset code so
# they can set a password and continue using their account (preserving
# bookings, profile, and payment history).
class SSOMigrationRequest(BaseModel):
    dry_run: bool = False  # if true, list affected users without sending
    providers: List[str] = ["apple", "google"]


@api_router.post("/admin/migrate-sso-users")
async def migrate_sso_users(req: SSOMigrationRequest, request: Request):
    """Generate a password-reset code for every SSO-only user and email
    them a bilingual (EN/ES) onboarding message explaining how to set a
    password and continue signing in.

    Returns: {ok, scanned, emailed, skipped, errors, users:[...]}"""
    await require_admin(request)

    providers = [p.lower().strip() for p in (req.providers or []) if p.strip()]
    if not providers:
        providers = ["apple", "google"]

    query = {"provider": {"$in": providers}}
    cursor = db.users.find(query, {"email": 1, "name": 1, "provider": 1, "_id": 0})
    users = await cursor.to_list(length=10_000)

    if req.dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "scanned": len(users),
            "emailed": 0,
            "skipped": 0,
            "errors": 0,
            "users": [{"email": u.get("email"), "provider": u.get("provider")} for u in users],
        }

    emailed = 0
    skipped = 0
    errors = 0
    details = []
    for u in users:
        email = (u.get("email") or "").strip().lower()
        name = u.get("name") or email.split("@", 1)[0]
        if not email or "@" not in email:
            skipped += 1
            details.append({"email": email or "(none)", "status": "skipped_invalid_email"})
            continue

        try:
            # 1. Generate a 6-digit code (same mechanism as forgot-password).
            code = f"{_secrets.randbelow(1_000_000):06d}"
            code_hash = hash_password(code)
            expires_at = datetime.now(timezone.utc) + timedelta(minutes=PASSWORD_RESET_TTL_MIN)
            await db.password_resets.update_one(
                {"email": email},
                {"$set": {
                    "email": email,
                    "code_hash": code_hash,
                    "expires_at": expires_at,
                    "attempts": 0,
                    "used": False,
                    "created_at": datetime.now(timezone.utc),
                    "migration": True,
                }},
                upsert=True,
            )

            # 2. Build bilingual email (EN + ES).
            subject = "DAMS Rent a Car — Action required / Acción requerida"
            html = (
                f"<div style='font-family: -apple-system, Segoe UI, Roboto, Arial, sans-serif; max-width:560px; margin:0 auto; padding:24px; color:#0a0a0a;'>"
                f"<div style='text-align:center;margin-bottom:20px'>"
                f"<img src='{EMAIL_LOGO_URL}' alt='DAMS Rent a Car' width='180' style='display:inline-block;max-width:180px;height:auto;border:0;outline:none;text-decoration:none' />"
                f"</div>"
                # ---------- English block ----------
                f"<h2 style='margin:0 0 12px;color:#FF3B30'>🇺🇸 Set up your password</h2>"
                f"<p>Hi {name},</p>"
                f"<p>We've simplified login in our latest app update. <strong>Apple and Google sign-in have been removed</strong>, so you'll need to set a password to keep using your account.</p>"
                f"<p><strong>Your code:</strong></p>"
                f"<div style='font-size:36px;font-weight:900;letter-spacing:8px;background:#f5f5f5;padding:16px;text-align:center;border-radius:12px;margin:12px 0;color:#FF3B30'>{code}</div>"
                f"<p><strong>How to set a password:</strong></p>"
                f"<ol style='line-height:1.7'>"
                f"<li>Open the DAMS Rent a Car app</li>"
                f"<li>Tap <strong>Forgot password?</strong> on the login screen</li>"
                f"<li>Enter your email: <strong>{email}</strong></li>"
                f"<li>Enter the 6-digit code above</li>"
                f"<li>Choose a new password and sign in</li>"
                f"</ol>"
                f"<p style='color:#666;font-size:13px'>Your bookings, profile, and history are preserved. Code expires in {PASSWORD_RESET_TTL_MIN} minutes.</p>"
                f"<hr style='border:none;border-top:1px solid #e5e5e5;margin:24px 0' />"
                # ---------- Spanish block ----------
                f"<h2 style='margin:0 0 12px;color:#FF3B30'>🇩🇴 Configura tu contraseña</h2>"
                f"<p>Hola {name},</p>"
                f"<p>Hemos simplificado el inicio de sesión en nuestra última actualización. <strong>Se eliminó el inicio de sesión con Apple y Google</strong>, por lo que necesitarás establecer una contraseña para seguir usando tu cuenta.</p>"
                f"<p><strong>Tu código:</strong></p>"
                f"<div style='font-size:36px;font-weight:900;letter-spacing:8px;background:#f5f5f5;padding:16px;text-align:center;border-radius:12px;margin:12px 0;color:#FF3B30'>{code}</div>"
                f"<p><strong>Cómo establecer una contraseña:</strong></p>"
                f"<ol style='line-height:1.7'>"
                f"<li>Abre la aplicación DAMS Rent a Car</li>"
                f"<li>Toca <strong>¿Olvidaste tu contraseña?</strong> en la pantalla de inicio de sesión</li>"
                f"<li>Ingresa tu correo: <strong>{email}</strong></li>"
                f"<li>Ingresa el código de 6 dígitos de arriba</li>"
                f"<li>Elige una nueva contraseña e inicia sesión</li>"
                f"</ol>"
                f"<p style='color:#666;font-size:13px'>Tus reservas, perfil e historial están preservados. El código expira en {PASSWORD_RESET_TTL_MIN} minutos.</p>"
                f"<p style='color:#999;font-size:11px;margin-top:24px;text-align:center'>— DAMS Rent a Car, S.R.L.</p>"
                f"</div>"
            )
            text = (
                f"Hi {name},\n\n"
                f"Apple/Google sign-in was removed. To keep your DAMS Rent a Car account, set a password:\n"
                f"1. Open the app, tap 'Forgot password?'\n"
                f"2. Enter email: {email}\n"
                f"3. Enter code: {code}\n"
                f"4. Pick a new password.\n\n"
                f"--- ESPAÑOL ---\n"
                f"Hola {name},\n\n"
                f"Se eliminó el inicio con Apple/Google. Para mantener tu cuenta DAMS Rent a Car, establece una contraseña:\n"
                f"1. Abre la app, toca '¿Olvidaste tu contraseña?'\n"
                f"2. Ingresa el correo: {email}\n"
                f"3. Ingresa el código: {code}\n"
                f"4. Elige una nueva contraseña.\n"
            )
            await send_email(email, subject, html, text, include_default_bcc=False)
            emailed += 1
            details.append({"email": email, "provider": u.get("provider"), "status": "emailed"})
        except Exception as e:
            errors += 1
            logger.exception("SSO migration email failed for %s: %s", email, e)
            details.append({"email": email, "status": "error", "error": str(e)[:200]})

    return {
        "ok": True,
        "dry_run": False,
        "scanned": len(users),
        "emailed": emailed,
        "skipped": skipped,
        "errors": errors,
        "users": details,
    }


# ==================== ADDRESS → GPS GEOCODING (admin tool) ====================
# Uses OpenStreetMap Nominatim (free, no API key). Admin-only because we
# don't want public users hammering the upstream API and getting us
# rate-limited / banned. Nominatim policy requires a User-Agent header.
@api_router.get("/admin/geocode")
async def geocode_address(request: Request, q: str = "", country: str = "", city: str = ""):
    """Geocode a freeform address (optionally with city/country hints) to
    {lat, lng, display_name}. Returns 404 if no match.

    Example: /api/admin/geocode?q=Aeropuerto%20Punta%20Cana&city=Punta%20Cana&country=Dominican%20Republic
    """
    await require_admin(request)
    query_parts = [s.strip() for s in [q, city, country] if (s and s.strip())]
    if not query_parts:
        raise HTTPException(status_code=400, detail="Please provide at least an address, city or country.")
    full_query = ", ".join(query_parts)
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                "https://nominatim.openstreetmap.org/search",
                params={"q": full_query, "format": "json", "limit": 1, "addressdetails": 0},
                headers={
                    # Nominatim requires a descriptive User-Agent (their policy).
                    "User-Agent": "DAMSRentACar-Admin/1.0 (admin@damscarrental.com)",
                    "Accept-Language": "en,es",
                },
            )
        if r.status_code != 200:
            logger.warning("Nominatim returned %s for '%s'", r.status_code, full_query)
            raise HTTPException(status_code=502, detail="Geocoding service unavailable. Try again in a moment.")
        results = r.json() or []
        if not results:
            raise HTTPException(status_code=404, detail="No coordinates found for that address. Try a more specific address.")
        hit = results[0]
        return {
            "ok": True,
            "lat": float(hit.get("lat")),
            "lng": float(hit.get("lon")),
            "display_name": hit.get("display_name") or full_query,
            "query": full_query,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Geocode failed: %s", e)
        raise HTTPException(status_code=502, detail="Geocoding service error. Please try again.")


@api_router.post("/auth/reset-password")
async def reset_password(req: ResetPasswordRequest):
    """Verify the 6-digit code and update the user's password."""
    email = (req.email or "").lower().strip()
    code = (req.code or "").strip()
    new_password = req.new_password or ""

    if not email or not code or not new_password:
        raise HTTPException(status_code=400, detail="Email, code and new password are required.")
    if len(new_password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")
    if not code.isdigit() or len(code) != 6:
        raise HTTPException(status_code=400, detail="The code must be 6 digits.")

    record = await db.password_resets.find_one({"email": email})
    if not record or record.get("used"):
        raise HTTPException(status_code=400, detail="Invalid or expired code. Please request a new one.")

    # Expiry check
    expires_at = record.get("expires_at")
    if expires_at and expires_at.replace(tzinfo=timezone.utc) < datetime.now(timezone.utc):
        await db.password_resets.delete_one({"email": email})
        raise HTTPException(status_code=400, detail="This code has expired. Please request a new one.")

    # Attempt-limit check
    attempts = int(record.get("attempts", 0))
    if attempts >= PASSWORD_RESET_MAX_ATTEMPTS:
        await db.password_resets.delete_one({"email": email})
        raise HTTPException(status_code=429, detail="Too many failed attempts. Please request a new code.")

    # Verify code
    if not verify_password(code, record.get("code_hash", "")):
        await db.password_resets.update_one({"email": email}, {"$inc": {"attempts": 1}})
        raise HTTPException(status_code=400, detail="The code is incorrect. Please double-check and try again.")

    # All good — update the user's password
    user = await db.users.find_one({"email": email})
    if not user:
        # Defensive — should never happen given record exists
        await db.password_resets.delete_one({"email": email})
        raise HTTPException(status_code=400, detail="Account not found.")

    await db.users.update_one(
        {"_id": user["_id"]},
        {"$set": {"password_hash": hash_password(new_password), "password_updated_at": datetime.now(timezone.utc)}},
    )
    # Single-use: mark consumed (and clear any brute-force lockouts for this email)
    await db.password_resets.update_one({"email": email}, {"$set": {"used": True}})
    await db.login_attempts.delete_many({"identifier": {"$regex": f":{email}$"}})

    return {"ok": True, "message": "Password updated successfully. You can now sign in with your new password."}




# ==================== PUSH NOTIFICATION TOKENS ====================
class PushTokenRequest(BaseModel):
    token: str
    platform: Optional[str] = None  # "ios" / "android" (informational)


@api_router.post("/users/push-token")
async def register_push_token(req: PushTokenRequest, request: Request):
    """Register/refresh the authenticated user's Expo push token.
    A user may have multiple devices, so we store an array of unique tokens.
    """
    user = await get_authenticated_user(request)
    token = (req.token or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="Missing token")
    if not token.startswith(("ExponentPushToken[", "ExpoPushToken[")):
        raise HTTPException(status_code=400, detail="Invalid Expo push token format")

    raw_id = user.get("_id") or user.get("id")
    user_id_obj = raw_id if isinstance(raw_id, ObjectId) else ObjectId(str(raw_id))
    await db.users.update_one(
        {"_id": user_id_obj},
        {"$addToSet": {"push_tokens": token}}
    )
    return {"ok": True}


@api_router.delete("/users/push-token")
async def unregister_push_token(req: PushTokenRequest, request: Request):
    """Remove a stored push token (e.g., on logout or token refresh)."""
    user = await get_authenticated_user(request)
    token = (req.token or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="Missing token")
    raw_id = user.get("_id") or user.get("id")
    user_id_obj = raw_id if isinstance(raw_id, ObjectId) else ObjectId(str(raw_id))
    await db.users.update_one(
        {"_id": user_id_obj},
        {"$pull": {"push_tokens": token}}
    )
    return {"ok": True}


@api_router.post("/auth/refresh")
async def refresh_token(request: Request, response: Response):
    token = request.cookies.get("refresh_token")
    if not token:
        raise HTTPException(status_code=401, detail="No refresh token")
    try:
        payload = jwt.decode(token, get_jwt_secret(), algorithms=[JWT_ALGORITHM])
        if payload.get("type") != "refresh":
            raise HTTPException(status_code=401, detail="Invalid token type")
        user = await db.users.find_one({"_id": ObjectId(payload["sub"])})
        if not user:
            raise HTTPException(status_code=401, detail="User not found")
        user_id = str(user["_id"])
        new_access = create_access_token(user_id, user["email"])
        response.set_cookie(key="access_token", value=new_access, httponly=True, secure=False, samesite="lax", max_age=3600, path="/")
        return {"token": new_access}
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Refresh token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid refresh token")

# ==================== GOOGLE OAUTH ====================
import httpx

@api_router.post("/auth/google/session")
async def google_session(request: Request, response: Response):
    body = await request.json()
    session_id = body.get("session_id")
    if not session_id:
        raise HTTPException(status_code=400, detail="session_id required")
    
    async with httpx.AsyncClient() as client_http:
        resp = await client_http.get(
            "https://demobackend.emergentagent.com/auth/v1/env/oauth/session-data",
            headers={"X-Session-ID": session_id}
        )
        if resp.status_code != 200:
            raise HTTPException(status_code=401, detail="Invalid session")
        data = resp.json()
    
    email = data["email"]
    user = await db.users.find_one({"email": email}, {"_id": 0})
    
    if not user:
        user_id = f"user_{uuid.uuid4().hex[:12]}"
        user = {
            "user_id": user_id,
            "email": email,
            "name": data.get("name", ""),
            "picture": data.get("picture", ""),
            "role": "user",
            "auth_type": "google",
            "created_at": datetime.now(timezone.utc)
        }
        await db.users.insert_one(user)
        user = await db.users.find_one({"user_id": user_id}, {"_id": 0})
    
    session_token = data.get("session_token", secrets.token_urlsafe(32))
    await db.user_sessions.insert_one({
        "user_id": user.get("user_id", user.get("_id")),
        "session_token": session_token,
        "expires_at": datetime.now(timezone.utc) + timedelta(days=7),
        "created_at": datetime.now(timezone.utc)
    })
    
    response.set_cookie(key="session_token", value=session_token, httponly=True, secure=True, samesite="none", max_age=604800, path="/")
    
    user_clean = {k: v for k, v in user.items() if k != "_id"}
    return {**user_clean, "session_token": session_token}

# ==================== CAR ROUTES ====================

def serialize_car(car):
    car["id"] = str(car["_id"])
    del car["_id"]
    # Backward-compat normalisation: ensure both singular and plural location
    # fields are always present so old mobile clients (singular) and new clients
    # (plural) read the same data.
    pl = car.get("pickup_locations") or []
    dl = car.get("dropoff_locations") or []
    if not pl and car.get("pickup_location"):
        pl = [car["pickup_location"]]
    if not dl and car.get("dropoff_location"):
        dl = [car["dropoff_location"]]
    car["pickup_locations"] = pl
    car["dropoff_locations"] = dl
    if not car.get("pickup_location") and pl:
        car["pickup_location"] = pl[0]
    if not car.get("dropoff_location") and dl:
        car["dropoff_location"] = dl[0]
    # Inventory backfill: legacy docs without units_available default to 1.
    if car.get("units_available") is None:
        car["units_available"] = 1
    # ---- Per-location stock ----
    # If the car has no `stock` map, auto-migrate: put all units at the FIRST
    # pickup location, 0 at the rest. This preserves existing inventory totals.
    raw_stock = car.get("stock") if isinstance(car.get("stock"), dict) else None
    if not raw_stock:
        raw_stock = {}
        if pl:
            raw_stock[pl[0]["name"]] = int(car.get("units_available") or 1)
            for extra in pl[1:]:
                raw_stock.setdefault(extra["name"], 0)
        for d in dl:  # ensure dropoff names exist as keys too (so $inc works)
            raw_stock.setdefault(d["name"], raw_stock.get(d["name"], 0))
    # Coerce to ints; drop any orphan keys not in the current pickup/dropoff lists
    valid_names = {p["name"] for p in pl} | {d["name"] for d in dl}
    clean_stock: Dict[str, int] = {}
    for n in valid_names:
        clean_stock[n] = max(0, int(raw_stock.get(n) or 0))
    car["stock"] = clean_stock
    return car


def car_total_units(car: dict) -> int:
    """Total stock across all locations (sum of stock values)."""
    s = car.get("stock") if isinstance(car.get("stock"), dict) else {}
    try:
        return sum(int(v or 0) for v in s.values())
    except Exception:
        return 0


# ==================== INVENTORY / STOCK TRACKING FEATURE FLAG ====================
# When False, per-location stock is IGNORED at listing + booking time — any car
# with at least one configured pickup location is bookable regardless of stock.
# The pickups management UI is also hidden in the admin panel sidebar.
# Set back to True to re-enable inventory tracking.
STOCK_TRACKING_ENABLED = False


def car_stock_at(car: dict, location_name: Optional[str]) -> int:
    """Stock for a given pickup location at the car.

    Case-INSENSITIVE name match: handles slight casing differences between
    a customer's filter value, the location dropdown chip name, and the
    stock dict key. Returns 0 if no match.

    NOTE: When STOCK_TRACKING_ENABLED is False, this always returns a large
    sentinel value (10_000) so every stock-gate `if car_stock_at(...) > 0`
    check downstream evaluates truthy without needing to be individually
    rewritten. Legitimate consumers wanting the raw count should call
    car_total_units() instead.
    """
    if not STOCK_TRACKING_ENABLED:
        return 10_000
    if not location_name:
        return 0
    s = car.get("stock") if isinstance(car.get("stock"), dict) else {}
    if not s:
        return 0
    target = str(location_name).strip().lower()
    if not target:
        return 0
    # Fast path: exact-case hit.
    direct = s.get(location_name)
    if direct is not None:
        try:
            return int(direct or 0)
        except Exception:
            return 0
    # Case-insensitive fallback.
    for k, v in s.items():
        if (k or "").strip().lower() == target:
            try:
                return int(v or 0)
            except Exception:
                return 0
    return 0


async def get_car_active_units_count(car_id: str) -> int:
    """How many physical units of this car are currently picked-up (status='active').
    Kept for backward compat; per-location stock is now the source of truth.
    """
    try:
        return await db.bookings.count_documents({"car_id": car_id, "status": "active"})
    except Exception as _e:
        logger.warning(f"get_car_active_units_count error for {car_id}: {_e}")
        return 0


async def get_inactive_location_names() -> set:
    """Returns the lowercased set of location names that are marked active=False.
    Used to filter cars/bookings to active-only locations for customer flows.
    """
    try:
        cursor = db.locations.find({"active": False}, {"_id": 0, "name": 1})
        names = set()
        async for d in cursor:
            n = (d.get("name") or "").strip().lower()
            if n:
                names.add(n)
        return names
    except Exception as _e:
        logger.warning(f"get_inactive_location_names error: {_e}")
        return set()

async def enrich_car_with_rating(car):
    """Add avg_rating and review_count to a car dict."""
    car_id = car.get("id") or str(car.get("_id", ""))
    pipeline = [
        {"$match": {"car_id": car_id}},
        {"$group": {"_id": None, "avg": {"$avg": "$rating"}, "count": {"$sum": 1}}}
    ]
    result = await db.reviews.aggregate(pipeline).to_list(1)
    if result:
        car["avg_rating"] = round(result[0]["avg"], 1)
        car["review_count"] = result[0]["count"]
    else:
        car["avg_rating"] = 0
        car["review_count"] = 0
    return car

@api_router.get("/cars")
async def get_cars(category: Optional[str] = None, search: Optional[str] = None, location: Optional[str] = None, city: Optional[str] = None):
    query = {"available": True}
    if category and category != "All":
        query["category"] = category
    if search:
        search_conditions = [
            {"name": {"$regex": search, "$options": "i"}},
            {"brand": {"$regex": search, "$options": "i"}},
            {"model": {"$regex": search, "$options": "i"}}
        ]
        if "$and" not in query:
            query["$and"] = []
        query["$and"].append({"$or": search_conditions})
    # Filter by location NAME (preferred). Matches either the deprecated
    # singular `pickup_location.name` OR any item in the new multi-select
    # `pickup_locations.name` array. We intentionally search by location *name*
    # (not city) so admins control visibility per location.
    if location:
        loc_conditions = [
            {"pickup_location.name": {"$regex": location, "$options": "i"}},
            {"dropoff_location.name": {"$regex": location, "$options": "i"}},
            {"pickup_locations.name": {"$regex": location, "$options": "i"}},
            {"dropoff_locations.name": {"$regex": location, "$options": "i"}},
        ]
        if "$and" not in query:
            query["$and"] = []
        query["$and"].append({"$or": loc_conditions})
    # `city` param is treated as an alias for `location` (name-based) for
    # backward compatibility with older clients. Same matching rules apply.
    if city:
        city_conditions = [
            {"pickup_location.name": {"$regex": city, "$options": "i"}},
            {"dropoff_location.name": {"$regex": city, "$options": "i"}},
            {"pickup_locations.name": {"$regex": city, "$options": "i"}},
            {"dropoff_locations.name": {"$regex": city, "$options": "i"}},
        ]
        if "$and" not in query:
            query["$and"] = []
        query["$and"].append({"$or": city_conditions})
    cars = await db.cars.find(query).to_list(100)
    # Per-location stock + active-location filter (customer-facing).
    inactive_loc_names = await get_inactive_location_names()
    # If the customer is browsing under a SPECIFIC location filter, we must
    # require that THAT location has stock > 0 — otherwise the listing
    # advertises a car that the booking endpoint will refuse moments later
    # ("out of stock at <name>"). When NO location filter is applied we keep
    # the older "show if any pickup has stock" behavior.
    filter_loc_name = (location or city or "").strip().lower()
    result = []
    for c in cars:
        c = serialize_car(c)
        c = await enrich_car_with_rating(c)
        # Strip inactive pickup/dropoff entries from the picker arrays.
        if inactive_loc_names:
            c["pickup_locations"] = [p for p in (c.get("pickup_locations") or []) if (p.get("name") or "").strip().lower() not in inactive_loc_names]
            c["dropoff_locations"] = [d for d in (c.get("dropoff_locations") or []) if (d.get("name") or "").strip().lower() not in inactive_loc_names]
            if c["pickup_locations"]:
                c["pickup_location"] = c["pickup_locations"][0]
            if c["dropoff_locations"]:
                c["dropoff_location"] = c["dropoff_locations"][0]
        # Hide pickup pills that have 0 stock so the customer can't pick one
        # that will immediately fail at booking time. This is a pure UX
        # cleanup — the backend POST /bookings already double-validates.
        c["pickup_locations"] = [p for p in (c.get("pickup_locations") or []) if car_stock_at(c, p.get("name")) > 0]
        if c.get("pickup_locations"):
            c["pickup_location"] = c["pickup_locations"][0]
        # Compute available pickup locations (now identical to pickup_locations
        # after the stock-strip above, but kept for clarity).
        available_pickups = c["pickup_locations"]
        units_total = car_total_units(c)
        c["units_available"] = units_total  # legacy clients (total across all locs)
        c["units_left"] = units_total       # alias
        c["is_available"] = len(available_pickups) > 0
        # Hide the car entirely if it has nothing in stock anywhere.
        if not available_pickups:
            continue
        # If the customer is filtering by a specific location, require that
        # location to be among the still-available pickups. The DB query
        # only matched the LOCATION NAME (name match across pickup/dropoff
        # arrays). It did NOT check stock. So this is where we enforce the
        # per-location stock gate.
        if filter_loc_name:
            in_stock_here = any(
                (p.get("name") or "").strip().lower() == filter_loc_name
                or filter_loc_name in (p.get("name") or "").strip().lower()
                or (p.get("name") or "").strip().lower() in filter_loc_name
                for p in available_pickups
            )
            if not in_stock_here:
                continue
        result.append(c)
    return result

@api_router.get("/cars/all")
async def get_all_cars(request: Request):
    user = await get_authenticated_user(request)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    cars = await db.cars.find().to_list(100)
    return [serialize_car(c) for c in cars]

@api_router.get("/cars/{car_id}")
async def get_car(car_id: str):
    car = await db.cars.find_one({"_id": ObjectId(car_id)})
    if not car:
        raise HTTPException(status_code=404, detail="Car not found")
    car = serialize_car(car)
    car = await enrich_car_with_rating(car)
    # Strip out inactive locations from the picker arrays.
    inactive_loc_names = await get_inactive_location_names()
    if inactive_loc_names:
        car["pickup_locations"] = [p for p in (car.get("pickup_locations") or []) if (p.get("name") or "").strip().lower() not in inactive_loc_names]
        car["dropoff_locations"] = [d for d in (car.get("dropoff_locations") or []) if (d.get("name") or "").strip().lower() not in inactive_loc_names]
        if car["pickup_locations"]:
            car["pickup_location"] = car["pickup_locations"][0]
        if car["dropoff_locations"]:
            car["dropoff_location"] = car["dropoff_locations"][0]
    # Per-location stock summary
    units_total = car_total_units(car)
    available_pickups = [p for p in (car.get("pickup_locations") or []) if car_stock_at(car, p.get("name")) > 0]
    car["units_available"] = units_total
    car["units_left"] = units_total
    car["is_available"] = len(available_pickups) > 0
    # Include recent reviews
    reviews = await db.reviews.find({"car_id": car_id}).sort("created_at", -1).to_list(20)
    car["reviews"] = [serialize_review(r) for r in reviews]
    return car

@api_router.post("/cars")
async def create_car(car: CarCreate, request: Request):
    user = await require_permission(request, "cars.create")
    car_dict = car.dict()
    # ---- Multi-location backward-compat layer ----
    # If admin sent plural lists, mirror the first one back to the singular
    # field so older mobile clients still work. If admin sent the singular only,
    # auto-populate the plural list as [singular] so new clients work too.
    pl = [l for l in (car_dict.get("pickup_locations") or []) if (l.get("name") or "").strip()]
    dl = [l for l in (car_dict.get("dropoff_locations") or []) if (l.get("name") or "").strip()]
    sp = car_dict.get("pickup_location") or {}
    sd = car_dict.get("dropoff_location") or {}
    if not pl and (sp.get("name") or "").strip():
        pl = [sp]
    if not dl and (sd.get("name") or "").strip():
        dl = [sd]
    if not pl:
        raise HTTPException(status_code=400, detail="At least one Pickup location is required. Please select one or more from the list.")
    if not dl:
        raise HTTPException(status_code=400, detail="At least one Drop-off location is required. Please select one or more from the list.")
    car_dict["pickup_locations"] = pl
    car_dict["dropoff_locations"] = dl
    car_dict["pickup_location"] = pl[0]
    car_dict["dropoff_location"] = dl[0]
    car_dict["created_at"] = datetime.now(timezone.utc)
    result = await db.cars.insert_one(car_dict)
    car_dict["id"] = str(result.inserted_id)
    del car_dict["_id"]
    return car_dict

@api_router.put("/cars/{car_id}")
async def update_car(car_id: str, car: CarUpdate, request: Request):
    user = await require_permission(request, "cars.edit")
    update_data = {k: v for k, v in car.dict().items() if v is not None}
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")
    # ---- Multi-location backward-compat layer (PUT) ----
    if "pickup_locations" in update_data:
        pl = [l for l in (update_data.get("pickup_locations") or []) if (l.get("name") or "").strip()]
        if not pl:
            raise HTTPException(status_code=400, detail="At least one Pickup location is required.")
        update_data["pickup_locations"] = pl
        update_data["pickup_location"] = pl[0]
    elif "pickup_location" in update_data:
        p = update_data["pickup_location"] or {}
        if not (p.get("name") or "").strip():
            raise HTTPException(status_code=400, detail="Pickup location cannot be empty.")
        update_data["pickup_locations"] = [p]
    if "dropoff_locations" in update_data:
        dl = [l for l in (update_data.get("dropoff_locations") or []) if (l.get("name") or "").strip()]
        if not dl:
            raise HTTPException(status_code=400, detail="At least one Drop-off location is required.")
        update_data["dropoff_locations"] = dl
        update_data["dropoff_location"] = dl[0]
    elif "dropoff_location" in update_data:
        d = update_data["dropoff_location"] or {}
        if not (d.get("name") or "").strip():
            raise HTTPException(status_code=400, detail="Drop-off location cannot be empty.")
        update_data["dropoff_locations"] = [d]
    result = await db.cars.update_one({"_id": ObjectId(car_id)}, {"$set": update_data})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Car not found")
    updated = await db.cars.find_one({"_id": ObjectId(car_id)})
    return serialize_car(updated)

@api_router.delete("/cars/{car_id}")
async def delete_car(car_id: str, request: Request):
    user = await require_permission(request, "cars.delete")
    result = await db.cars.delete_one({"_id": ObjectId(car_id)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Car not found")
    await log_admin_action(user, "car.delete", car_id, None, request)
    return {"message": "Car deleted"}

@api_router.get("/cars/categories/list")
async def get_categories():
    categories = await db.cars.distinct("category")
    return ["All"] + categories

# ==================== BOOKING ROUTES ====================

async def _resolve_stock_key(car_id: str, raw_name: str) -> Optional[str]:
    """Find the actual key in a car's `stock` dict that matches `raw_name`.

    Critical because MongoDB ``$inc`` on a non-existent path silently creates
    a new field rather than decrementing the intended slot. Stock keys often
    drift from booking-stored location names (admin renames a location, casing
    changes, extra whitespace, partial names…), so we use the same tolerant
    fallback chain as the tax lookup:
      1. exact case-sensitive match
      2. exact case-insensitive match
      3. prefix case-insensitive
      4. contains (either direction)

    Returns the matched key string, or None if the car has no stock dict /
    no plausible match.
    """
    if not raw_name:
        return None
    car = await db.cars.find_one({"_id": ObjectId(car_id)}, {"stock": 1})
    stock = (car or {}).get("stock") if isinstance((car or {}).get("stock"), dict) else None
    if not stock:
        return None
    target = raw_name.strip()
    target_l = target.lower()
    # 1) exact
    if target in stock:
        return target
    # 2) case-insensitive exact
    for k in stock.keys():
        if k.lower() == target_l:
            return k
    # 3) prefix
    for k in stock.keys():
        if k.lower().startswith(target_l):
            return k
    # 4) contains either direction
    for k in stock.keys():
        kl = k.lower()
        if target_l in kl or kl in target_l:
            return k
    return None


def serialize_booking(b):
    b["id"] = str(b["_id"])
    del b["_id"]
    return b


async def _resolve_location_tolerant(name: str) -> Optional[dict]:
    """Tolerant location lookup: exact name → prefix → city → contains.

    Returns the matched location dict (with tax_rate / country / name / city)
    or None if nothing matches. Used wherever we need to bind a stored
    pickup_location.name back to its current location record — robust to
    admin renames, partial names, or stale bookings.
    """
    q = (name or "").strip()
    if not q:
        return None
    import re as _re
    escaped = _re.escape(q)
    proj = {"_id": 0, "name": 1, "city": 1, "country": 1, "tax_rate": 1, "active": 1}
    # 1) exact
    loc = await db.locations.find_one(
        {"name": {"$regex": f"^{escaped}$", "$options": "i"}}, proj
    )
    if loc:
        return loc
    # 2) prefix
    loc = await db.locations.find_one(
        {"name": {"$regex": f"^{escaped}", "$options": "i"}}, proj
    )
    if loc:
        return loc
    # 3) city exact
    loc = await db.locations.find_one(
        {"city": {"$regex": f"^{escaped}$", "$options": "i"}}, proj
    )
    if loc:
        return loc
    # 4) contains either direction
    loc = await db.locations.find_one(
        {"name": {"$regex": escaped, "$options": "i"}}, proj
    )
    return loc


# =================================================================
# COUNTRY-DRIVEN TAX RESOLUTION (single source of truth)
# =================================================================
# Tax is determined by the COUNTRY of the pickup location, NOT by the
# per-location `tax_rate` field (which is now legacy / ignored). This
# means: renaming or deleting a location can never silently zero-out
# tax — as long as the country is resolvable, the rate is correct.
#
#   Dominican Republic → 18% ITBIS
#   United States      →  0% (state-level, billed separately at pickup)
#   <unknown>          →  0% "Tax"
#
# To add a country, append a new entry below. The key MUST be lowercase
# and stripped. Common aliases are accepted (e.g. "do", "rd", "usa").
COUNTRY_TAX_RATES: dict = {
    "dominican republic": {"rate": 18.0, "label": "ITBIS"},
    "do":                 {"rate": 18.0, "label": "ITBIS"},
    "dom":                {"rate": 18.0, "label": "ITBIS"},
    "rd":                 {"rate": 18.0, "label": "ITBIS"},
    "dr":                 {"rate": 18.0, "label": "ITBIS"},
    "usa":                {"rate":  0.0, "label": "Tax"},
    "united states":      {"rate":  0.0, "label": "Tax"},
    "united states of america": {"rate":  0.0, "label": "Tax"},
    "us":                 {"rate":  0.0, "label": "Tax"},
}
DEFAULT_COUNTRY_TAX: dict = {"rate": 0.0, "label": "Tax"}


def country_tax(country: Optional[str]) -> dict:
    """Return {'rate': float, 'label': str} for the given country.
    Case-insensitive; whitespace-tolerant; falls back to DEFAULT for
    unknown values."""
    if not country:
        return dict(DEFAULT_COUNTRY_TAX)
    key = str(country).strip().lower()
    if not key:
        return dict(DEFAULT_COUNTRY_TAX)
    return dict(COUNTRY_TAX_RATES.get(key, DEFAULT_COUNTRY_TAX))


async def _auto_heal_booking_tax(b: dict) -> dict:
    """If a booking was created with tax_rate=0 (because the location lookup
    failed at creation time — e.g. an admin renamed the location, the name
    was a partial match, etc.) try to re-resolve the pickup location now and
    PERSIST the corrected values:

      * tax_rate            (from the now-resolved location)
      * tax_amount
      * total_price         (subtotal + tax_amount)
      * pickup_location.country  (so receipt labels show ITBIS vs Tax)

    This is idempotent — once healed, the booking is skipped on future
    reads. Failures are silent (never break the read).
    """
    try:
        cur_rate = float(b.get("tax_rate") or 0)
        pickup = b.get("pickup_location") or {}
        pickup_name = (pickup.get("name") or "").strip()
        if cur_rate > 0 and pickup.get("country"):
            return b  # already healthy

        loc = await _resolve_location_tolerant(pickup_name)
        if not loc:
            return b

        loc_country = (loc.get("country") or "").strip()
        # Tax RATE from the location's own tax_rate field; LABEL from country.
        loc_rate = float(loc.get("tax_rate") or 0.0)
        if loc_rate <= 0 and not loc_country:
            return b  # nothing to heal

        update_set: dict = {}

        # Heal country if missing (cheap, doesn't change totals).
        if loc_country and not pickup.get("country"):
            pickup["country"] = loc_country
            update_set["pickup_location"] = pickup
            b["pickup_location"] = pickup

        # If tax_rate was zero but location actually has a real tax rate,
        # recompute subtotal/tax/total. We treat the existing `subtotal`
        # as the true taxable base (admin already saw it), so:
        #   tax_amount = subtotal * (rate / 100)
        #   total_price = subtotal + tax_amount
        # If subtotal is missing, derive it from total_price by stripping
        # tax at the new rate.
        if cur_rate <= 0 and loc_rate > 0:
            subtotal = b.get("subtotal")
            total = b.get("total_price")
            if subtotal is None and total is not None:
                divisor = 1.0 + (loc_rate / 100.0)
                subtotal = round(float(total) / divisor, 2)
            if subtotal is not None:
                subtotal = round(float(subtotal), 2)
                tax_amount = round(subtotal * (loc_rate / 100.0), 2)
                new_total = round(subtotal + tax_amount, 2)
                update_set["tax_rate"] = loc_rate
                update_set["tax_amount"] = tax_amount
                update_set["subtotal"] = subtotal
                update_set["total_price"] = new_total
                b["tax_rate"] = loc_rate
                b["tax_amount"] = tax_amount
                b["subtotal"] = subtotal
                b["total_price"] = new_total

        if update_set:
            await db.bookings.update_one({"_id": b["_id"]}, {"$set": update_set})
            logger.info(
                f"Auto-healed booking {str(b.get('_id'))[-8:]} pickup={pickup_name!r} → "
                f"tax_rate={update_set.get('tax_rate', cur_rate)} country={pickup.get('country')!r}"
            )
    except Exception as _e:
        logger.warning(f"auto-heal booking error: {_e}")
    return b

@api_router.post("/bookings")
async def create_booking(booking: BookingCreate, request: Request):
    user = await get_authenticated_user(request)
    user_id = user.get("_id") or user.get("id") or user.get("user_id")
    
    car = await db.cars.find_one({"_id": ObjectId(booking.car_id)})
    if not car:
        raise HTTPException(status_code=404, detail="Car not found")

    # ---- Per-location stock guard ----
    # Customer 'pending' bookings do NOT reserve a unit; only an admin-confirmed
    # pickup decrements stock. So at booking-creation time, the relevant check
    # is: does the pickup location currently have any units? If yes, allow the
    # booking; the admin will decrement when they confirm pickup.
    serialized_for_stock = serialize_car({**car, "_id": car["_id"]})
    pickup_name_for_stock = (booking.pickup_location.get("name", "") or "").strip()
    stock_here = car_stock_at(serialized_for_stock, pickup_name_for_stock)
    if pickup_name_for_stock and stock_here <= 0:
        raise HTTPException(
            status_code=400,
            detail=f"This vehicle is currently out of stock at '{pickup_name_for_stock}'. Please pick a different car or location.",
        )

    # Calculate total
    pickup = datetime.fromisoformat(booking.pickup_date)
    dropoff = datetime.fromisoformat(booking.dropoff_date)
    days = max(1, (dropoff - pickup).days)
    
    # Look up tax rate AND minimum booking days from pickup location.
    # Use a tolerant matching chain so admin-entered name variations or
    # legacy bookings don't silently fall back to "Tax (0%)":
    #   1. exact case-insensitive name match
    #   2. starts-with case-insensitive name match  (e.g. "Santo Domingo" → "Santo Domingo Downtown")
    #   3. city case-insensitive match
    #   4. contains/regex match (last resort)
    tax_rate = 0.0
    min_days = 1
    pickup_country = ""
    pickup_active = True
    pickup_loc_name = (booking.pickup_location.get("name", "") or "").strip()
    if pickup_loc_name:
        import re
        escaped = re.escape(pickup_loc_name)
        proj = {"_id": 0, "tax_rate": 1, "name": 1, "min_booking_days": 1, "country": 1, "active": 1}
        loc = await db.locations.find_one(
            {"name": {"$regex": f"^{escaped}$", "$options": "i"}}, proj,
        )
        if not loc:
            loc = await db.locations.find_one(
                {"name": {"$regex": f"^{escaped}", "$options": "i"}}, proj,
            )
        if not loc:
            loc = await db.locations.find_one(
                {"city": {"$regex": f"^{escaped}$", "$options": "i"}}, proj,
            )
        if not loc:
            loc = await db.locations.find_one(
                {"name": {"$regex": escaped, "$options": "i"}}, proj,
            )
        if loc:
            # Tax RATE comes from the location's own tax_rate field
            # (admin-editable in the Locations form). Tax LABEL (ITBIS vs
            # Tax) is derived from country via country_tax() at render time.
            pickup_country = (loc.get("country") or "").strip()
            tax_rate = float(loc.get("tax_rate") or 0.0)
            min_days = int(loc.get("min_booking_days") or 1)
            pickup_active = bool(loc.get("active", True))
        else:
            logger.warning(f"No location matched name={pickup_loc_name!r} for tax/min-days lookup")

    # ---- Mandatory: pickup & drop-off must be in the SAME COUNTRY ----
    # Look up the dropoff country from the locations collection (best-effort
    # case-insensitive match). If both countries resolve and differ → reject.
    dropoff_loc_name = (booking.dropoff_location.get("name", "") or "").strip() if isinstance(booking.dropoff_location, dict) else ""
    dropoff_country = ""
    dropoff_active = True
    if dropoff_loc_name:
        import re as _re_do
        do_loc = await db.locations.find_one(
            {"name": {"$regex": f"^{_re_do.escape(dropoff_loc_name)}$", "$options": "i"}},
            {"_id": 0, "country": 1, "active": 1},
        )
        if do_loc:
            dropoff_country = (do_loc.get("country") or "").strip()
            dropoff_active = bool(do_loc.get("active", True))

    # ---- Mandatory: both locations must be active for booking ----
    if not pickup_active:
        raise HTTPException(
            status_code=400,
            detail=f"The pick-up location '{pickup_loc_name}' is not currently active for bookings. Please choose another location.",
        )
    if not dropoff_active:
        raise HTTPException(
            status_code=400,
            detail=f"The drop-off location '{dropoff_loc_name}' is not currently active for bookings. Please choose another location.",
        )

    if pickup_country and dropoff_country and pickup_country.lower() != dropoff_country.lower():
        raise HTTPException(
            status_code=400,
            detail=(
                f"Pick-up and drop-off must be in the same country. "
                f"Pick-up is in {pickup_country}, but drop-off is in {dropoff_country}."
            ),
        )
    
    # Enforce per-location minimum booking days
    if days < min_days:
        raise HTTPException(
            status_code=400,
            detail=f"This pickup location requires a minimum rental of {min_days} day(s). Please extend your drop-off date.",
        )

    subtotal = round(days * car["price_per_day"], 2)

    # ---- Mandatory: rental terms acceptance ----
    if not booking.terms_accepted:
        raise HTTPException(
            status_code=400,
            detail="You must accept the Rental Terms & Conditions to complete this booking.",
        )

    # ---- Mandatory: driver's license number ----
    drivers_license = (booking.drivers_license or "").strip()
    if not drivers_license:
        raise HTTPException(status_code=400, detail="Driver's license number is required to complete this booking.")
    if not has_license_photos(user):
        raise HTTPException(status_code=400, detail="Please upload photos of the front and back of your driver's license to complete this booking.")
    insurance_number = (booking.insurance_number or "").strip()[:100] or None
    if (pickup_country or "").strip().lower() not in ("usa", "us", "united states", "united states of america"):
        insurance_number = None

    # ---- Pre-paid refuel option (flat fee per booking, applied before tax) ----
    pickup_loc_for_refuel = await db.locations.find_one(
        {"name": {"$regex": f"^{__import__('re').escape(pickup_loc_name)}$", "$options": "i"}},
        {"_id": 0, "refuel_amount": 1},
    ) if pickup_loc_name else None
    available_refuel = float((pickup_loc_for_refuel or {}).get("refuel_amount") or 0.0)
    refuel_charge = round(available_refuel, 2) if (booking.refuel_opted_in and available_refuel > 0) else 0.0

    # ---- Promo code application ----
    promo_code_used: Optional[str] = None
    discount_amount = 0.0
    if booking.promo_code:
        normalized = booking.promo_code.strip().upper()
        promo = await db.promo_codes.find_one({"code": normalized})
        if not promo:
            raise HTTPException(status_code=400, detail="Invalid promo code")
        is_valid, reason, calc = _validate_promo(promo, subtotal)
        if not is_valid:
            raise HTTPException(status_code=400, detail=reason)
        discount_amount = float(calc)
        promo_code_used = normalized
        # Increment usage atomically
        try:
            await db.promo_codes.update_one(
                {"_id": promo["_id"]}, {"$inc": {"used_count": 1}}
            )
        except Exception as _e:
            logger.warning(f"promo code usage increment failed: {_e}")

    discounted_subtotal = round(max(subtotal - discount_amount, 0.0), 2)
    taxable_amount = round(discounted_subtotal + refuel_charge, 2)
    tax_amount = round(taxable_amount * (tax_rate / 100), 2)
    total = round(taxable_amount + tax_amount, 2)

    # ---- Enrich pickup/dropoff dicts with country & city so the receipt/email
    # can render the correct tax label (ITBIS for DR, Tax for US, etc.) even
    # if the mobile client only sent {name, lat, lng}. ----
    pickup_loc_full = dict(booking.pickup_location or {})
    if pickup_country and not pickup_loc_full.get("country"):
        pickup_loc_full["country"] = pickup_country
    dropoff_loc_full = dict(booking.dropoff_location or {})
    if dropoff_country and not dropoff_loc_full.get("country"):
        dropoff_loc_full["country"] = dropoff_country

    booking_doc = {
        "user_id": str(user_id),
        "user_email": user.get("email", ""),
        "user_name": user.get("name", ""),
        "car_id": booking.car_id,
        "car_name": car.get("name", f"{car.get('brand', '')} {car.get('model', '')}"),
        "car_image": car.get("image_url", ""),
        "pickup_date": booking.pickup_date,
        "dropoff_date": booking.dropoff_date,
        "pickup_location": pickup_loc_full,
        "dropoff_location": dropoff_loc_full,
        "days": days,
        "price_per_day": car["price_per_day"],
        "subtotal": subtotal,
        "promo_code": promo_code_used,
        "discount_amount": discount_amount,
        "refuel_amount": refuel_charge,
        "refuel_opted_in": bool(booking.refuel_opted_in and refuel_charge > 0),
        "terms_accepted_at": datetime.now(timezone.utc),
        "drivers_license": drivers_license[:50],
        "insurance_number": insurance_number,
        "tax_rate": tax_rate,
        "tax_amount": tax_amount,
        "total_price": total,
        "payment_method": booking.payment_method,
        # Refundable security deposit (snapshot of car.deposit at booking time).
        # Not added to grand total — collected at pickup, refunded at drop-off.
        "deposit": float(car.get("deposit") or 0.0),
        # Cash: stays pending until admin collects money on pickup and marks it paid/confirmed
        # Stripe: pending until the Stripe webhook confirms payment
        "payment_status": "pending",
        "status": "pending_payment",
        "created_at": datetime.now(timezone.utc)
    }
    
    result = await db.bookings.insert_one(booking_doc)
    booking_doc["id"] = str(result.inserted_id)
    del booking_doc["_id"]

    # Save the license on the customer's profile (pre-filled next time)
    if drivers_license != (user.get("drivers_license") or ""):
        _uid = str(user_id or "")
        _q = {"_id": ObjectId(_uid)} if ObjectId.is_valid(_uid) else {"email": user.get("email")}
        await db.users.update_one(_q, {"$set": {"drivers_license": drivers_license[:50]}})

    # Push notifications (fire-and-forget; never blocks the response)
    try:
        car_label = car.get("name") or f"{car.get('brand','')} {car.get('model','')}".strip() or "your car"
        # Notify the customer
        await send_push_to_user(
            str(user_id),
            "Booking received",
            f"Your booking for {car_label} is pending payment confirmation.",
            {"type": "booking_created", "booking_id": booking_doc["id"]},
        )
        # Notify all admins
        await send_push_to_admins(
            "New booking",
            f"{user.get('name', 'A customer')} booked {car_label} (${total:.2f}).",
            {"type": "new_booking", "booking_id": booking_doc["id"]},
        )
    except Exception as _e:
        logger.warning(f"Booking push notify error: {_e}")

    # Email notification (fire-and-forget)
    try:
        await send_booking_email("created", booking_doc, user.get("email"))
    except Exception as _e:
        logger.warning(f"Booking created email error: {_e}")

    return booking_doc

@api_router.get("/bookings")
async def get_bookings(request: Request):
    user = await get_authenticated_user(request)
    user_id = str(user.get("_id") or user.get("id") or user.get("user_id"))
    bookings = await db.bookings.find({"user_id": user_id}).sort("created_at", -1).to_list(100)
    healed = []
    for b in bookings:
        b = await _auto_heal_booking_tax(b)
        healed.append(serialize_booking(b))
    return healed

@api_router.get("/bookings/{booking_id}")
async def get_booking(booking_id: str, request: Request):
    user = await get_authenticated_user(request)
    if not ObjectId.is_valid(booking_id):
        raise HTTPException(status_code=404, detail="Booking not found")
    booking = await db.bookings.find_one({"_id": ObjectId(booking_id)})
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    if user.get("role") != "admin":
        owner_ok = str(booking.get("user_id") or "") == str(user.get("_id") or user.get("id") or user.get("user_id") or "") \
            or ((booking.get("user_email") or "").lower().strip() == (user.get("email") or "").lower().strip() and user.get("email"))
        if not owner_ok:
            raise HTTPException(status_code=404, detail="Booking not found")
    booking = await _auto_heal_booking_tax(booking)
    return serialize_booking(booking)


# Minimum lead time (in hours) BEFORE pickup at which a customer can still
# self-cancel their own booking. Set to 24 to match the published policy.
CUSTOMER_CANCEL_MIN_LEAD_HOURS = 24


@api_router.post("/bookings/{booking_id}/cancel")
async def cancel_booking(booking_id: str, request: Request):
    """Customer-initiated booking cancellation.

    Rules:
      • The booking must belong to the authenticated user (admins use the
        existing admin endpoint).
      • The booking status must be 'pending', 'pending_payment', or
        'confirmed' — already-cancelled or completed/active bookings can't
        be cancelled by the customer.
      • Cancellation must be requested at least ``CUSTOMER_CANCEL_MIN_LEAD_HOURS``
        hours before the pickup date.

    Effects:
      • Sets booking.status = 'cancelled'
      • Records cancelled_at, cancelled_by = 'customer'
      • Restocks +1 at the booked pickup location (if the location still
        exists in the car's stock dict).
      • Sends the existing cancellation email to the customer.
      • Returns the updated booking JSON.

    Refund: none. Payment is collected at pickup (cash or card-on-site) so
    no money has ever changed hands. The cancellation email reflects this.
    """
    user = await get_authenticated_user(request)
    try:
        oid = ObjectId(booking_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid booking id")
    booking = await db.bookings.find_one({"_id": oid})
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")

    # Ownership check — match either the user's id or the email-id pair
    # (older bookings may have one but not the other). Admins are excluded
    # here on purpose; they have a different endpoint.
    booking_user_id = str(booking.get("user_id") or "")
    booking_email = (booking.get("customer_email") or "").lower().strip()
    current_user_id = str(user.get("_id") or user.get("id") or "")
    current_email = (user.get("email") or "").lower().strip()
    if booking_user_id and booking_user_id != current_user_id and booking_email != current_email:
        raise HTTPException(status_code=403, detail="You can only cancel your own bookings.")

    # Status check
    current_status = (booking.get("status") or "").lower()
    if current_status not in {"pending", "pending_payment", "confirmed"}:
        raise HTTPException(
            status_code=400,
            detail=f"This booking can't be cancelled (current status: {current_status or 'unknown'}).",
        )

    # Lead-time check — pickup must be at least N hours in the future.
    pickup_str = (booking.get("pickup_date") or "").strip()
    pickup_dt = None
    if pickup_str:
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                pickup_dt = datetime.strptime(pickup_str[:len(fmt)], fmt)
                break
            except ValueError:
                continue
    if pickup_dt is None:
        # If we can't parse the pickup date we conservatively allow the
        # cancellation rather than trapping the customer in a bad booking.
        logger.warning("Cannot parse pickup_date '%s' for cancel — allowing.", pickup_str)
    else:
        now_naive = datetime.utcnow()
        hours_until = (pickup_dt - now_naive).total_seconds() / 3600.0
        if hours_until < CUSTOMER_CANCEL_MIN_LEAD_HOURS:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Bookings can only be cancelled at least {CUSTOMER_CANCEL_MIN_LEAD_HOURS} hours "
                    f"before pickup. Please contact support for assistance."
                ),
            )

    # Restock the car at the booked pickup location, if possible.
    car_id = booking.get("car_id")
    pickup_loc_name = ((booking.get("pickup_location") or {}).get("name") or "").strip()
    restock_status = "skipped"
    if car_id and pickup_loc_name:
        try:
            car_oid = ObjectId(car_id) if not isinstance(car_id, ObjectId) else car_id
            inc_field = f"stock.{pickup_loc_name}"
            res = await db.cars.update_one({"_id": car_oid}, {"$inc": {inc_field: 1}})
            restock_status = f"incremented (modified={res.modified_count})"
        except Exception as e:
            logger.exception("Restock failed during cancel for booking=%s: %s", booking_id, e)
            restock_status = f"error: {str(e)[:120]}"

    # Persist the cancellation.
    await db.bookings.update_one(
        {"_id": oid},
        {"$set": {
            "status": "cancelled",
            "cancelled_at": datetime.utcnow(),
            "cancelled_by": "customer",
        }},
    )

    # Re-fetch and email.
    booking = await db.bookings.find_one({"_id": oid})
    try:
        await send_booking_email("cancelled", booking)
    except Exception as e:
        logger.exception("Cancellation email failed for booking=%s: %s", booking_id, e)

    logger.info(
        "Customer cancel: booking=%s user=%s restock=%s",
        booking_id, current_email or current_user_id, restock_status,
    )
    return {
        "ok": True,
        "booking": serialize_booking(booking),
        "restock": restock_status,
    }


# ============================================================
# ADMIN FORCE-CANCEL (bypasses 24h customer rule)
# ============================================================
class ForceCancelBody(BaseModel):
    reason: Optional[str] = None
    send_email: bool = True
    refund_stock: bool = True


@api_router.post("/admin/bookings/{booking_id}/force-cancel")
async def admin_force_cancel_booking(booking_id: str, body: ForceCancelBody, request: Request):
    """Admin override-cancel for any booking (bypasses customer 24h rule).

    Differs from the user cancel endpoint:
      • No ownership check (admin operates on any booking).
      • No 24h lead-time check.
      • Allows cancelling pending / pending_payment / confirmed / active /
        completed bookings (completed is rare but allowed for accounting fixes).
      • Smart restock — only credits +1 to the pickup location if the booking
        previously decremented stock at pickup (stock_adjustments.pickup_decremented)
        AND hasn't already been credited at drop-off. This prevents both phantom
        stock inflation on pending-cancels and double-counting on completed-cancels.
      • Records cancelled_by='admin', cancelled_by_admin_email, cancellation_reason,
        force_cancelled=True, and writes an audit log row.
    """
    admin = await require_permission(request, "bookings.cancel")
    try:
        oid = ObjectId(booking_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid booking id")
    booking = await db.bookings.find_one({"_id": oid})
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")

    previous_status = (booking.get("status") or "").lower()
    if previous_status == "cancelled":
        raise HTTPException(status_code=400, detail="This booking is already cancelled.")

    # ---- Smart restock ----
    restock_status = "skipped"
    if body.refund_stock:
        adjustments = booking.get("stock_adjustments") or {}
        pickup_decremented = bool(adjustments.get("pickup_decremented"))
        dropoff_incremented = bool(adjustments.get("dropoff_incremented"))
        car_id = booking.get("car_id")
        pickup_loc_name = ((booking.get("pickup_location") or {}).get("name") or "").strip()

        if pickup_decremented and not dropoff_incremented and car_id and pickup_loc_name:
            # Stock was reserved at pickup and not yet released at drop-off → release now.
            try:
                car_oid = ObjectId(car_id) if not isinstance(car_id, ObjectId) else car_id
                stock_key = await _resolve_stock_key(car_id, pickup_loc_name) or pickup_loc_name
                res = await db.cars.update_one(
                    {"_id": car_oid}, {"$inc": {f"stock.{stock_key}": 1}}
                )
                restock_status = f"incremented (modified={res.modified_count}, key={stock_key})"
                # Mark the booking so future status-change logic doesn't try to credit twice.
                await db.bookings.update_one(
                    {"_id": oid},
                    {"$set": {
                        "stock_adjustments.dropoff_incremented": True,
                        "stock_adjustments.dropoff_at": datetime.now(timezone.utc),
                        "stock_adjustments.dropoff_key": stock_key,
                        "stock_adjustments.dropoff_reason": "force_cancel",
                    }},
                )
            except Exception as e:
                logger.exception("Force-cancel restock failed for booking=%s: %s", booking_id, e)
                restock_status = f"error: {str(e)[:120]}"
        elif not pickup_decremented:
            restock_status = "not_needed (pickup never decremented)"
        elif dropoff_incremented:
            restock_status = "not_needed (already credited at dropoff)"

    # ---- Persist cancellation ----
    await db.bookings.update_one(
        {"_id": oid},
        {"$set": {
            "status": "cancelled",
            "cancelled_at": datetime.now(timezone.utc),
            "cancelled_by": "admin",
            "cancelled_by_admin_id": str(admin.get("_id") or ""),
            "cancelled_by_admin_email": admin.get("email") or "",
            "cancellation_reason": (body.reason or "").strip()[:500],
            "force_cancelled": True,
            "previous_status_before_cancel": previous_status,
        }},
    )

    booking = await db.bookings.find_one({"_id": oid})

    # ---- Email customer (optional) ----
    email_sent = False
    if body.send_email:
        try:
            await send_booking_email("cancelled", booking)
            email_sent = True
        except Exception as e:
            logger.exception("Force-cancel email failed for booking=%s: %s", booking_id, e)

    # ---- Audit log ----
    await log_admin_action(
        admin, "booking.force_cancel", booking_id,
        {
            "reason": (body.reason or "")[:500],
            "previous_status": previous_status,
            "restock": restock_status,
            "email_sent": email_sent,
            "send_email_requested": body.send_email,
        },
        request,
    )

    logger.info(
        "Admin force-cancel: booking=%s by=%s prev_status=%s restock=%s",
        booking_id, admin.get("email"), previous_status, restock_status,
    )
    return {
        "ok": True,
        "booking": serialize_booking(booking),
        "restock": restock_status,
        "email_sent": email_sent,
    }


# ============================================================
# POS (POINT-OF-SALE) — Admin walk-in booking creation
# ============================================================
class PosBookingCreate(BaseModel):
    # Customer information
    customer_name: str
    customer_email: str
    customer_phone: Optional[str] = None
    customer_id_number: Optional[str] = None      # National ID / Cédula / Passport
    customer_drivers_license: Optional[str] = None
    # Rental info
    car_id: str
    pickup_date: str
    dropoff_date: str
    pickup_location: Dict
    dropoff_location: Dict
    # Extras
    refuel_opted_in: bool = False
    promo_code: Optional[str] = None
    # Payment & status
    payment_method: str = "cash"   # cash | card | transfer
    mark_paid: bool = True         # admin already collected at the counter
    status: str = "active"         # active (pickup now) | pending (future-dated)
    # Side effects
    send_email: bool = False
    notes: Optional[str] = None


@api_router.post("/admin/pos/bookings")
async def admin_pos_create_booking(body: PosBookingCreate, request: Request):
    """Admin creates a walk-in booking on behalf of a customer.

    Behaviour:
      • Customer linked by email — reuse if exists, else create a new
        "POS walk-in" user account (random password, can be reset later).
        Driver's license & national ID are persisted on the user record.
      • Reuses the same pricing / tax / refuel / promo / min-days logic
        as the customer-facing /bookings endpoint.
      • payment_method: cash | card | transfer (no Stripe processing —
        admin collects payment at the counter and marks_paid by default).
      • status='active' → stock is decremented immediately at pickup
        location and stock_adjustments.pickup_decremented=true is set,
        so the later transition to 'completed' will correctly credit the
        drop-off location. status='pending' → stock untouched.
      • Returns the created booking + a receipt URL for printing.
    """
    admin = await require_permission(request, "bookings.edit")

    # --- Validate basic inputs ---
    email = (body.customer_email or "").strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="A valid customer email is required.")
    if not body.customer_name or not body.customer_name.strip():
        raise HTTPException(status_code=400, detail="Customer name is required.")
    if not body.customer_drivers_license or not body.customer_drivers_license.strip():
        raise HTTPException(status_code=400, detail="Driver's license is required for POS bookings.")

    pm = (body.payment_method or "cash").strip().lower()
    if pm not in {"cash", "card", "transfer"}:
        raise HTTPException(status_code=400, detail="payment_method must be cash, card, or transfer")

    desired_status = (body.status or "active").strip().lower()
    if desired_status not in {"active", "pending"}:
        raise HTTPException(status_code=400, detail="status must be 'active' or 'pending'")

    # --- Find or create customer ---
    user = await db.users.find_one({"email": email})
    user_created = False
    if not user:
        # Generate a random password — the customer can reset later via "forgot password".
        import secrets as _secrets
        random_pw = _secrets.token_urlsafe(16)
        user_doc = {
            "email": email,
            "password_hash": hash_password(random_pw),
            "name": body.customer_name.strip(),
            "phone": (body.customer_phone or "").strip() or None,
            "role": "user",
            "national_id": (body.customer_id_number or "").strip() or None,
            "drivers_license": (body.customer_drivers_license or "").strip() or None,
            "pos_walk_in": True,
            "pos_created_by": admin.get("email") or "",
            "created_at": datetime.now(timezone.utc),
            "terms_accepted_at": datetime.now(timezone.utc),  # admin attests in-person
            "adult_confirmed_at": datetime.now(timezone.utc),
        }
        res = await db.users.insert_one(user_doc)
        user_doc["_id"] = res.inserted_id
        user = user_doc
        user_created = True
    else:
        # Backfill missing fields without overwriting existing data.
        upd = {}
        if body.customer_id_number and not user.get("national_id"):
            upd["national_id"] = body.customer_id_number.strip()
        if body.customer_drivers_license and not user.get("drivers_license"):
            upd["drivers_license"] = body.customer_drivers_license.strip()
        if body.customer_phone and not user.get("phone"):
            upd["phone"] = body.customer_phone.strip()
        if upd:
            await db.users.update_one({"_id": user["_id"]}, {"$set": upd})
            user.update(upd)

    user_id = str(user.get("_id"))

    # --- Validate car ---
    try:
        car_oid = ObjectId(body.car_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid car_id")
    car = await db.cars.find_one({"_id": car_oid})
    if not car:
        raise HTTPException(status_code=404, detail="Car not found")

    pickup_name = (body.pickup_location.get("name", "") or "").strip()
    dropoff_name = (body.dropoff_location.get("name", "") or "").strip() if isinstance(body.dropoff_location, dict) else ""
    if not pickup_name:
        raise HTTPException(status_code=400, detail="Pickup location name is required")
    if not dropoff_name:
        raise HTTPException(status_code=400, detail="Drop-off location name is required")

    # --- Stock check (only relevant for active POS bookings) ---
    if desired_status == "active":
        serialized_for_stock = serialize_car({**car, "_id": car["_id"]})
        stock_here = car_stock_at(serialized_for_stock, pickup_name)
        if stock_here <= 0:
            raise HTTPException(
                status_code=400,
                detail=f"This vehicle is out of stock at '{pickup_name}'.",
            )

    # --- Dates & days ---
    try:
        pickup_dt = datetime.fromisoformat(body.pickup_date)
        dropoff_dt = datetime.fromisoformat(body.dropoff_date)
    except Exception:
        raise HTTPException(status_code=400, detail="pickup_date and dropoff_date must be ISO format")
    if dropoff_dt <= pickup_dt:
        raise HTTPException(status_code=400, detail="Drop-off must be after pickup.")
    days = max(1, (dropoff_dt - pickup_dt).days)

    # --- Resolve pickup location (tax, country, min_days, refuel_amount) ---
    import re as _re
    proj = {"_id": 0, "tax_rate": 1, "name": 1, "min_booking_days": 1, "country": 1, "active": 1, "refuel_amount": 1, "city": 1}
    pickup_loc = await db.locations.find_one(
        {"name": {"$regex": f"^{_re.escape(pickup_name)}$", "$options": "i"}}, proj
    )
    tax_rate = 0.0
    min_days = 1
    pickup_country = ""
    available_refuel = 0.0
    if pickup_loc:
        tax_rate = float(pickup_loc.get("tax_rate") or 0.0)
        min_days = int(pickup_loc.get("min_booking_days") or 1)
        pickup_country = (pickup_loc.get("country") or "").strip()
        available_refuel = float(pickup_loc.get("refuel_amount") or 0.0)
        if not pickup_loc.get("active", True):
            raise HTTPException(status_code=400, detail=f"Pickup location '{pickup_name}' is inactive.")

    # --- Resolve dropoff country for cross-country check ---
    do_loc = await db.locations.find_one(
        {"name": {"$regex": f"^{_re.escape(dropoff_name)}$", "$options": "i"}},
        {"_id": 0, "country": 1, "active": 1},
    )
    dropoff_country = ""
    if do_loc:
        dropoff_country = (do_loc.get("country") or "").strip()
        if not do_loc.get("active", True):
            raise HTTPException(status_code=400, detail=f"Drop-off location '{dropoff_name}' is inactive.")
    if pickup_country and dropoff_country and pickup_country.lower() != dropoff_country.lower():
        raise HTTPException(
            status_code=400,
            detail=f"Pickup and drop-off must be in the same country ({pickup_country} vs {dropoff_country}).",
        )

    if days < min_days:
        raise HTTPException(
            status_code=400,
            detail=f"This pickup location requires a minimum rental of {min_days} day(s).",
        )

    # --- Pricing ---
    price_per_day = float(car.get("price_per_day") or 0.0)
    subtotal = round(days * price_per_day, 2)

    # Refuel charge
    refuel_charge = round(available_refuel, 2) if (body.refuel_opted_in and available_refuel > 0) else 0.0

    # Promo code
    promo_code_used = None
    discount_amount = 0.0
    if body.promo_code:
        normalized = body.promo_code.strip().upper()
        promo = await db.promo_codes.find_one({"code": normalized})
        if not promo:
            raise HTTPException(status_code=400, detail="Invalid promo code")
        is_valid, reason, calc = _validate_promo(promo, subtotal)
        if not is_valid:
            raise HTTPException(status_code=400, detail=reason)
        discount_amount = float(calc)
        promo_code_used = normalized
        try:
            await db.promo_codes.update_one(
                {"_id": promo["_id"]}, {"$inc": {"used_count": 1}}
            )
        except Exception as _e:
            logger.warning(f"POS promo code usage increment failed: {_e}")

    discounted_subtotal = round(max(subtotal - discount_amount, 0.0), 2)
    taxable_amount = round(discounted_subtotal + refuel_charge, 2)
    tax_amount = round(taxable_amount * (tax_rate / 100), 2)
    total = round(taxable_amount + tax_amount, 2)

    # --- Enrich location dicts with country (for tax label rendering) ---
    pickup_loc_full = dict(body.pickup_location or {})
    if pickup_country and not pickup_loc_full.get("country"):
        pickup_loc_full["country"] = pickup_country
    dropoff_loc_full = dict(body.dropoff_location or {})
    if dropoff_country and not dropoff_loc_full.get("country"):
        dropoff_loc_full["country"] = dropoff_country

    # --- Determine payment_status & stock adjustments ---
    payment_status = "paid" if body.mark_paid else "pending"
    stock_adjustments: Dict[str, object] = {}

    booking_doc = {
        "user_id": user_id,
        "user_email": email,
        "user_name": user.get("name") or body.customer_name,
        "customer_name": body.customer_name.strip(),
        "customer_email": email,
        "customer_phone": (body.customer_phone or "").strip() or None,
        "customer_id_number": (body.customer_id_number or "").strip() or None,
        "customer_drivers_license": (body.customer_drivers_license or "").strip() or None,
        "car_id": body.car_id,
        "car_name": car.get("name", f"{car.get('brand', '')} {car.get('model', '')}"),
        "car_image": car.get("image_url", ""),
        "pickup_date": body.pickup_date,
        "dropoff_date": body.dropoff_date,
        "pickup_location": pickup_loc_full,
        "dropoff_location": dropoff_loc_full,
        "days": days,
        "price_per_day": price_per_day,
        "subtotal": subtotal,
        "promo_code": promo_code_used,
        "discount_amount": discount_amount,
        "refuel_amount": refuel_charge,
        "refuel_opted_in": bool(body.refuel_opted_in and refuel_charge > 0),
        "tax_rate": tax_rate,
        "tax_amount": tax_amount,
        "total_price": total,
        "payment_method": pm,
        "payment_status": payment_status,
        "deposit": float(car.get("deposit") or 0.0),
        "status": desired_status,
        # POS markers
        "pos_origin": True,
        "pos_created_by": admin.get("email") or "",
        "pos_created_by_id": str(admin.get("_id") or ""),
        "pos_notes": (body.notes or "").strip()[:1000] or None,
        "terms_accepted_at": datetime.now(timezone.utc),
        "created_at": datetime.now(timezone.utc),
        "stock_adjustments": stock_adjustments,
    }

    # --- Insert ---
    result = await db.bookings.insert_one(booking_doc)
    booking_id_str = str(result.inserted_id)
    booking_doc["id"] = booking_id_str
    del booking_doc["_id"]

    # --- Stock decrement on active POS bookings ---
    if desired_status == "active":
        try:
            stock_key = await _resolve_stock_key(body.car_id, pickup_name) or pickup_name
            await db.cars.update_one(
                {"_id": car_oid},
                {"$inc": {f"stock.{stock_key}": -1}},
            )
            await db.bookings.update_one(
                {"_id": ObjectId(booking_id_str)},
                {"$set": {
                    "stock_adjustments.pickup_decremented": True,
                    "stock_adjustments.pickup_at": datetime.now(timezone.utc),
                    "stock_adjustments.pickup_key": stock_key,
                    "stock_adjustments.pickup_reason": "pos_active",
                }},
            )
            booking_doc["stock_adjustments"] = {
                "pickup_decremented": True,
                "pickup_key": stock_key,
                "pickup_reason": "pos_active",
            }
        except Exception as e:
            logger.exception("POS stock decrement failed for booking=%s: %s", booking_id_str, e)

    # --- Email confirmation (optional) ---
    email_sent = False
    if body.send_email:
        try:
            await send_booking_email("created", booking_doc, email)
            email_sent = True
        except Exception as e:
            logger.warning(f"POS booking email failed: {e}")

    # --- Audit log ---
    await log_admin_action(
        admin, "pos.booking_create", booking_id_str,
        {
            "customer_email": email,
            "user_created": user_created,
            "car_id": body.car_id,
            "car_name": booking_doc["car_name"],
            "status": desired_status,
            "payment_method": pm,
            "mark_paid": body.mark_paid,
            "total": total,
            "days": days,
            "pickup": pickup_name,
            "dropoff": dropoff_name,
        },
        request,
    )

    logger.info(
        "POS booking created: id=%s by=%s customer=%s status=%s total=%.2f",
        booking_id_str, admin.get("email"), email, desired_status, total,
    )

    return {
        "ok": True,
        "booking": booking_doc,
        "user_created": user_created,
        "user_id": user_id,
        "email_sent": email_sent,
        "receipt_url": f"/api/bookings/{booking_id_str}/receipt.pdf",
    }


@api_router.post("/admin/backfill-booking-taxes")
async def backfill_booking_taxes(request: Request):
    """Recompute and persist subtotal / tax_rate / tax_amount for bookings.

    Targets two classes of legacy / drifted bookings:

      A) **Created before tax feature was added** — bookings missing one or
         more of `subtotal`, `tax_rate`, `tax_amount`. `total_price` is
         preserved and treated as the grand total; subtotal is derived from
         the pickup location's current tax rate so that subtotal + tax == total.

      B) **Created with `tax_rate=0` due to a name mismatch** (e.g. pickup
         "Santo Domingo" not matching DB "Santo Domingo Downtown"). When
         `?force=true` is passed, also reprocess those bookings using a
         tolerant location lookup: exact → prefix → city → contains.

    Optimized:
      * Filter at DB level so already-complete bookings aren't loaded.
      * Projection limits each doc to a handful of fields.
      * Hard safety cap via ``?limit=`` query param (default 1000, max 10000).
      * Batched ``bulk_write`` updates instead of N round-trips.
    """
    user = await require_permission(request, "admins.manage")

    # Safety cap — prevents accidental multi-hour scans on large collections.
    try:
        limit = int(request.query_params.get("limit", 1000))
    except (TypeError, ValueError):
        limit = 1000
    limit = max(1, min(limit, 10000))
    force = (request.query_params.get("force", "").lower() in ("1", "true", "yes"))

    updated = 0
    no_total = 0
    no_match = 0

    # Preload all locations into in-memory maps so we can do tolerant lookups
    # without N+1 DB queries during the backfill loop.
    locs: list = []
    async for loc in db.locations.find(
        {},
        {"_id": 0, "name": 1, "city": 1, "country": 1, "tax_rate": 1},
    ).limit(500):
        locs.append({
            "name": (loc.get("name") or "").strip(),
            "city": (loc.get("city") or "").strip(),
            "country": (loc.get("country") or "").strip(),
            "tax_rate": float(loc.get("tax_rate") or 0.0),
        })

    def resolve_location(pickup_name: str):
        """Tolerant lookup: exact name → prefix → city → contains. Returns
        the matched location dict or None."""
        if not pickup_name:
            return None
        q = pickup_name.strip().lower()
        # 1) Exact
        for l in locs:
            if l["name"].lower() == q:
                return l
        # 2) Prefix — DB name starts with query
        for l in locs:
            if l["name"].lower().startswith(q):
                return l
        # 3) City exact
        for l in locs:
            if l["city"].lower() == q:
                return l
        # 4) Contains either direction
        for l in locs:
            ln = l["name"].lower()
            if q in ln or ln in q:
                return l
        return None

    # DB-level filter: bookings missing tax fields, plus optionally zero-tax bookings.
    if force:
        incomplete_filter = {
            "$or": [
                {"subtotal": {"$exists": False}},
                {"subtotal": None},
                {"tax_rate": {"$exists": False}},
                {"tax_rate": None},
                {"tax_amount": {"$exists": False}},
                {"tax_amount": None},
                {"tax_rate": 0},
                {"tax_rate": 0.0},
            ]
        }
    else:
        incomplete_filter = {
            "$or": [
                {"subtotal": {"$exists": False}},
                {"subtotal": None},
                {"tax_rate": {"$exists": False}},
                {"tax_rate": None},
                {"tax_amount": {"$exists": False}},
                {"tax_amount": None},
            ]
        }
    projection = {"_id": 1, "total_price": 1, "pickup_location": 1, "tax_rate": 1, "subtotal": 1}

    cursor = db.bookings.find(incomplete_filter, projection).limit(limit)

    ops: list = []
    BATCH = 500
    async for b in cursor:
        total = b.get("total_price")
        if total is None:
            no_total += 1
            continue
        total = float(total)

        pickup = b.get("pickup_location") or {}
        pickup_name = pickup.get("name", "") or ""
        loc = resolve_location(pickup_name)
        if loc is None:
            no_match += 1
            tax_rate = 0.0
            country = (pickup.get("country") or "").strip()
        else:
            tax_rate = loc["tax_rate"]
            country = loc["country"]

        # When `force=true`, the booking's current total may already INCLUDE
        # tax that we haven't reflected in tax_rate/tax_amount. So we derive
        # subtotal by stripping the (now-correct) tax rate from the total.
        divisor = 1.0 + (tax_rate / 100.0)
        subtotal = round(total / divisor, 2) if divisor > 0 else round(total, 2)
        tax_amount = round(total - subtotal, 2)

        # Guard against minor rounding causing subtotal+tax != total.
        if abs((subtotal + tax_amount) - total) > 0.02:
            subtotal = round(total, 2)
            tax_amount = 0.0
            tax_rate = 0.0

        update_doc = {
            "subtotal": subtotal,
            "tax_rate": tax_rate,
            "tax_amount": tax_amount,
        }
        # Also enrich the booking's pickup_location with country if missing,
        # so the receipt/email can render the right ITBIS/Tax label.
        if country and not pickup.get("country"):
            update_doc["pickup_location.country"] = country

        ops.append(UpdateOne(
            {"_id": b["_id"]},
            {"$set": update_doc},
        ))
        if len(ops) >= BATCH:
            res = await db.bookings.bulk_write(ops, ordered=False)
            updated += res.modified_count or 0
            ops = []

    if ops:
        res = await db.bookings.bulk_write(ops, ordered=False)
        updated += res.modified_count or 0

    # Count of fully-completed bookings (informational, single fast count).
    already_ok = await db.bookings.count_documents({
        "subtotal": {"$ne": None, "$exists": True},
        "tax_rate": {"$ne": None, "$exists": True},
        "tax_amount": {"$ne": None, "$exists": True},
    })

    return {
        "message": f"Backfilled tax on {updated} booking(s). {already_ok} already had full tax data, {no_total} skipped (no total_price). Limit: {limit}.",
        "updated": updated,
        "already_ok": already_ok,
        "skipped_no_total": no_total,
        "limit": limit,
    }


@api_router.get("/admin/bookings")
async def admin_list_bookings(request: Request, status: Optional[str] = None, q: Optional[str] = None):
    """List all bookings for admin with optional status filter and customer search."""
    user = await require_permission(request, "bookings.view")
    query = {}
    if status and status != "all":
        query["status"] = status
    if q:
        query["$or"] = [
            {"user_email": {"$regex": q, "$options": "i"}},
            {"user_name": {"$regex": q, "$options": "i"}},
            {"car_name": {"$regex": q, "$options": "i"}},
        ]
    bookings = await db.bookings.find(query).sort("created_at", -1).to_list(500)
    out = [serialize_booking(b) for b in bookings]
    uids = list({ObjectId(b["user_id"]) for b in out if ObjectId.is_valid(str(b.get("user_id") or ""))})
    with_photos = set()
    if uids:
        async for u in db.users.find({"_id": {"$in": uids}, "license_photos.front.path": {"$exists": True}, "license_photos.back.path": {"$exists": True}}, {"_id": 1}):
            with_photos.add(str(u["_id"]))
    for b in out:
        b["user_has_license_photos"] = str(b.get("user_id") or "") in with_photos
    return out


class BookingStatusUpdate(BaseModel):
    status: Optional[str] = None
    payment_status: Optional[str] = None
    # ---- New booking workflow fields (June 2025) ----
    # Captured at admin pickup confirmation:
    payment_method: Optional[str] = None  # "cash" | "card" (collected at pickup)
    odometer_in: Optional[int] = None      # km reading when customer picks up the car
    # Captured at admin drop-off confirmation:
    odometer_out: Optional[int] = None     # km reading when customer returns the car
    # Optional override for extra-mileage fee (admin can edit the auto-computed value).
    extra_mileage_fee: Optional[float] = None


@api_router.put("/admin/bookings/{booking_id}/status")
async def admin_update_booking_status(booking_id: str, body: BookingStatusUpdate, request: Request):
    """Admin changes a booking's status and/or payment_status.

    - status: pending / pending_payment / confirmed / active / completed / cancelled
    - payment_status: pending / paid / refunded / failed
    Used by the admin to confirm cash collection: set status=confirmed AND payment_status=paid.

    Permissions: pickup-related transitions (→active or →completed) accept either
    `pickups.confirm` OR `bookings.edit`. All other status changes require `bookings.edit`.
    Cancellations require `bookings.cancel`.
    """
    user = await require_admin(request)
    is_pickup_transition = body.status in {"active", "completed"} and body.payment_status is None
    is_cancel = body.status == "cancelled"

    if is_cancel:
        if not has_permission(user, "bookings.cancel"):
            raise HTTPException(status_code=403, detail="Missing permission: bookings.cancel")
    elif is_pickup_transition:
        if not (has_permission(user, "pickups.confirm") or has_permission(user, "bookings.edit")):
            raise HTTPException(status_code=403, detail="Missing permission: pickups.confirm or bookings.edit")
    else:
        if not has_permission(user, "bookings.edit"):
            raise HTTPException(status_code=403, detail="Missing permission: bookings.edit")

    update_data = {}
    if body.status is not None:
        valid_status = {"pending", "pending_payment", "confirmed", "active", "completed", "cancelled"}
        if body.status not in valid_status:
            raise HTTPException(status_code=400, detail=f"Invalid status. Must be one of: {', '.join(sorted(valid_status))}")
        update_data["status"] = body.status
    if body.payment_status is not None:
        valid_pay = {"pending", "paid", "refunded", "failed"}
        if body.payment_status not in valid_pay:
            raise HTTPException(status_code=400, detail=f"Invalid payment_status. Must be one of: {', '.join(sorted(valid_pay))}")
        update_data["payment_status"] = body.payment_status

    # ---- Capture booking workflow fields ----
    # Payment method (Cash/Card) is collected by the admin at pickup. Persist
    # only if the admin explicitly sent a value (overwrites the customer's
    # original "payment_method" intent).
    if body.payment_method is not None:
        pm = (body.payment_method or "").strip().lower()
        if pm not in {"cash", "card", "stripe"}:
            raise HTTPException(status_code=400, detail="payment_method must be 'cash' or 'card'")
        update_data["payment_method"] = pm
    if body.odometer_in is not None:
        try:
            update_data["odometer_in"] = max(0, int(body.odometer_in))
        except Exception:
            raise HTTPException(status_code=400, detail="odometer_in must be an integer (km)")
    if body.odometer_out is not None:
        try:
            update_data["odometer_out"] = max(0, int(body.odometer_out))
        except Exception:
            raise HTTPException(status_code=400, detail="odometer_out must be an integer (km)")
    if body.extra_mileage_fee is not None:
        try:
            update_data["extra_mileage_fee"] = round(max(0.0, float(body.extra_mileage_fee)), 2)
        except Exception:
            raise HTTPException(status_code=400, detail="extra_mileage_fee must be a number")

    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")

    # Fetch BEFORE doing the status update so we can detect transitions.
    booking_before = await db.bookings.find_one({"_id": ObjectId(booking_id)})
    old_status = (booking_before or {}).get("status") if booking_before else None

    res = await db.bookings.update_one({"_id": ObjectId(booking_id)}, {"$set": update_data})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Booking not found")
    booking = await db.bookings.find_one({"_id": ObjectId(booking_id)})

    # ---- Auto stock adjustment on status transitions ----
    # Transition INTO 'active' (admin confirms pickup) → -1 at pickup_location
    # Transition INTO 'completed' (admin confirms drop-off) → +1 at dropoff_location
    # Each transition is applied at most once per booking via the
    # `stock_adjustments` audit trail to avoid double counting.
    #
    # HARDENING (June 2025): The drop-off increment now runs whenever the
    # booking is currently in 'completed' status AND we previously decremented
    # at pickup but haven't yet incremented at drop-off — regardless of whether
    # *this* request caused the status change. This recovers stock for bookings
    # whose status was edited twice (e.g. active → completed → active → completed)
    # or marked completed by a different code path.
    try:
        car_id = (booking or {}).get("car_id")
        current_status = (booking or {}).get("status")
        if car_id:
            adjustments = (booking or {}).get("stock_adjustments") or {}
            # Pickup: still gated on actual transition INTO 'active' to avoid
            # double-decrementing inventory if a booking is bounced back & forth.
            new_status_for_stock = update_data.get("status")
            if (
                new_status_for_stock == "active"
                and new_status_for_stock != old_status
                and not adjustments.get("pickup_decremented")
            ):
                pickup_name = (((booking or {}).get("pickup_location") or {}).get("name") or "").strip()
                if pickup_name:
                    # Resolve the booking's stored location name to the actual
                    # key in the car's stock dict. Without this, name drift
                    # (admin rename, casing diff, extra whitespace) causes
                    # ``$inc`` to silently CREATE a new stock key at -1 while
                    # leaving the real slot untouched — which manifests as
                    # "stock doesn't decrement on pickup".
                    stock_key = await _resolve_stock_key(car_id, pickup_name) or pickup_name
                    await db.cars.update_one(
                        {"_id": ObjectId(car_id)},
                        {"$inc": {f"stock.{stock_key}": -1}},
                    )
                    await db.bookings.update_one(
                        {"_id": ObjectId(booking_id)},
                        {"$set": {
                            "stock_adjustments.pickup_decremented": True,
                            "stock_adjustments.pickup_at": datetime.now(timezone.utc),
                            "stock_adjustments.pickup_key": stock_key,
                        }},
                    )
            # Drop-off: idempotent. Triggers whenever the booking is in
            # 'completed' status, pickup was decremented, and dropoff hasn't
            # been credited yet. Safe across retries and re-edits.
            if (
                current_status == "completed"
                and adjustments.get("pickup_decremented")
                and not adjustments.get("dropoff_incremented")
            ):
                dropoff_name = (((booking or {}).get("dropoff_location") or {}).get("name") or "").strip()
                if dropoff_name:
                    stock_key = await _resolve_stock_key(car_id, dropoff_name) or dropoff_name
                    await db.cars.update_one(
                        {"_id": ObjectId(car_id)},
                        {"$inc": {f"stock.{stock_key}": 1}},
                    )
                    await db.bookings.update_one(
                        {"_id": ObjectId(booking_id)},
                        {"$set": {
                            "stock_adjustments.dropoff_incremented": True,
                            "stock_adjustments.dropoff_at": datetime.now(timezone.utc),
                            "stock_adjustments.dropoff_key": stock_key,
                        }},
                    )
            # Re-read to include the freshly-set stock_adjustments in the response payload
            booking = await db.bookings.find_one({"_id": ObjectId(booking_id)})
    except Exception as _e:
        logger.exception(f"Stock auto-adjust error for booking {booking_id}: {_e}")

    # ---- Extra-mileage auto-calculation on drop-off ----
    # When the admin confirms drop-off and provides odometer_out, compute the
    # overage charge using the PICKUP location's mileage policy:
    #   allowed_km = mileage_limit_per_day × rental_days
    #   overage_km = max(0, odometer_out - odometer_in - allowed_km)
    #   fee = overage_km × extra_mileage_charge
    # If unlimited mileage is enabled, fee is always 0. The admin can override
    # the computed value by sending an explicit extra_mileage_fee in the body.
    try:
        if (
            booking
            and booking.get("status") == "completed"
            and body.extra_mileage_fee is None
            and (body.odometer_out is not None or booking.get("odometer_out") is not None)
        ):
            odom_in_val = booking.get("odometer_in")
            odom_out_val = booking.get("odometer_out")
            if odom_in_val is not None and odom_out_val is not None and odom_out_val >= odom_in_val:
                pickup_name = (((booking or {}).get("pickup_location") or {}).get("name") or "").strip()
                if pickup_name:
                    import re as _re_em
                    loc_doc = await db.locations.find_one(
                        {"name": {"$regex": f"^{_re_em.escape(pickup_name)}$", "$options": "i"}},
                        {"_id": 0, "unlimited_mileage": 1, "mileage_limit_per_day": 1, "extra_mileage_charge": 1},
                    )
                    if loc_doc and not bool(loc_doc.get("unlimited_mileage", True)):
                        per_day_limit = int(loc_doc.get("mileage_limit_per_day") or 0)
                        charge_per_km = float(loc_doc.get("extra_mileage_charge") or 0.0)
                        rental_days = int(booking.get("days") or 1) or 1
                        allowed_km = max(0, per_day_limit * rental_days)
                        driven_km = max(0, int(odom_out_val) - int(odom_in_val))
                        overage_km = max(0, driven_km - allowed_km)
                        fee = round(overage_km * charge_per_km, 2)
                        await db.bookings.update_one(
                            {"_id": ObjectId(booking_id)},
                            {"$set": {
                                "extra_mileage_fee": fee,
                                "extra_mileage_km": overage_km,
                                "extra_mileage_rate": charge_per_km,
                                "mileage_allowed_km": allowed_km,
                                "mileage_driven_km": driven_km,
                            }},
                        )
                        booking = await db.bookings.find_one({"_id": ObjectId(booking_id)})
    except Exception as _e:
        logger.exception(f"Extra mileage calc error for booking {booking_id}: {_e}")

    booking_payload = serialize_booking(booking)  # serialize once; serialize_booking mutates the dict

    # Send push notification to the customer about the status change
    try:
        owner_id = booking_payload.get("user_id")
        car_label = booking_payload.get("car_name") or "your car"
        new_status = update_data.get("status")
        new_pay = update_data.get("payment_status")
        # Friendly messages
        title, body_msg = None, None
        if new_pay == "paid" and new_status == "confirmed":
            title = "Payment confirmed"
            body_msg = f"Cash received for {car_label}. Your booking is confirmed!"
        elif new_status == "confirmed":
            title = "Booking confirmed"
            body_msg = f"Your booking for {car_label} is confirmed."
        elif new_status == "active":
            title = "Rental active"
            body_msg = f"Your rental of {car_label} is now active. Drive safe!"
        elif new_status == "completed":
            title = "Rental completed"
            body_msg = f"Thanks for renting {car_label}. We hope you enjoyed it!"
        elif new_status == "cancelled":
            title = "Booking cancelled"
            body_msg = f"Your booking for {car_label} has been cancelled."
        elif new_pay == "paid":
            title = "Payment received"
            body_msg = f"Payment received for {car_label}."
        elif new_pay == "refunded":
            title = "Refund issued"
            body_msg = f"A refund was issued for your booking of {car_label}."

        if title and owner_id:
            await send_push_to_user(
                owner_id, title, body_msg,
                {"type": "booking_update", "booking_id": booking_id, "status": new_status, "payment_status": new_pay},
            )
    except Exception as _e:
        logger.warning(f"Status update push notify error: {_e}")

    # Email customer about status change
    try:
        event_map = {
            "confirmed": "payment_confirmed",
            "active": "status_active",
            "completed": "status_completed",
            "cancelled": "cancelled",
        }
        event_key = None
        if update_data.get("payment_status") == "paid":
            event_key = "payment_confirmed"
        elif update_data.get("status") in event_map:
            event_key = event_map[update_data["status"]]
        if event_key and booking_payload.get("user_email"):
            await send_booking_email(event_key, booking_payload, booking_payload.get("user_email"))
    except Exception as _e:
        logger.warning(f"Status update email error: {_e}")

    return booking_payload


@api_router.post("/admin/bookings/cancel-pending-pickups")
async def admin_cancel_pending_pickups(request: Request):
    """Bulk-cancel every booking that is still awaiting pickup.

    A booking is considered "awaiting pickup" when its status is one of:
      - pending
      - pending_payment
      - confirmed

    The operation:
      - Sets status='cancelled' for all matching bookings (keeps them in the DB for audit).
      - Records the cancellation timestamp on each.
      - Does NOT touch stock (no pickup ever happened so stock was never decremented).
      - Returns the count of bookings affected and a small sample list for confirmation.
    """
    user = await require_permission(request, "bookings.bulk_cancel")

    query = {"status": {"$in": ["pending", "pending_payment", "confirmed"]}}
    # Sample a few before the update so we can show the admin what was cleared.
    sample = []
    async for b in db.bookings.find(query).limit(10):
        sample.append({
            "id": str(b.get("_id")),
            "car_name": b.get("car_name") or "",
            "user_email": b.get("user_email") or "",
            "pickup_date": b.get("pickup_date").isoformat() if isinstance(b.get("pickup_date"), datetime) else b.get("pickup_date"),
            "status_before": b.get("status"),
        })

    now = datetime.now(timezone.utc)
    res = await db.bookings.update_many(
        query,
        {"$set": {
            "status": "cancelled",
            "cancelled_at": now,
            "cancelled_by": "admin_bulk",
            "cancelled_reason": "Bulk cleanup of pending pickups by admin",
        }},
    )
    logger.info(
        f"Admin {user.get('email')} bulk-cancelled {res.modified_count} pending-pickup bookings."
    )
    return {
        "cancelled_count": res.modified_count,
        "matched_count": res.matched_count,
        "sample": sample,
    }


@api_router.get("/bookings/{booking_id}/receipt.pdf")
async def get_booking_receipt(booking_id: str, request: Request):
    """Returns a PDF receipt for the booking. Accessible by the booking owner or an admin."""
    user = await get_authenticated_user(request)
    booking = await db.bookings.find_one({"_id": ObjectId(booking_id)})
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    user_id = str(user.get("_id") or user.get("id") or user.get("user_id"))
    if user.get("role") != "admin" and booking.get("user_id") != user_id:
        raise HTTPException(status_code=403, detail="Not authorized to view this receipt")

    # Auto-heal stale tax/country values before rendering so the PDF is
    # always correct, even if the booking was created when the pickup
    # location name didn't match the current locations collection.
    booking = await _auto_heal_booking_tax(booking)

    pdf_bytes = _generate_receipt_pdf(booking)
    from fastapi.responses import Response as FResponse
    return FResponse(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"inline; filename=dams-receipt-{booking_id[:8]}.pdf"},
    )


def _generate_receipt_pdf(booking: dict) -> bytes:
    """Generate a branded PDF receipt for a booking with full tax breakdown."""
    from io import BytesIO
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib import colors
    from reportlab.pdfgen import canvas as rl_canvas

    buf = BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=A4)
    W, H = A4
    RED = colors.HexColor("#ff3b30")
    DARK = colors.HexColor("#0a0a0a")
    MUTED = colors.HexColor("#6b7280")
    LINE = colors.HexColor("#e5e7eb")

    # Header
    c.setFillColor(DARK)
    c.rect(0, H - 28 * mm, W, 28 * mm, fill=1, stroke=0)
    # --- Draw the brand logo (PNG embedded into the PDF). ---
    # The logo image is loaded from disk; falls back gracefully to the old
    # text wordmark if the file is unreadable for any reason.
    try:
        from reportlab.lib.utils import ImageReader as _ImgReader
        if LOGO_PATH.exists():
            _logo = _ImgReader(str(LOGO_PATH))
            _lw, _lh = _logo.getSize()
            # Render at ~14mm tall (white-on-dark works on the dark header).
            _draw_h = 14 * mm
            _draw_w = (_lw / _lh) * _draw_h if _lh else 40 * mm
            # Cap width so it never overlaps the right-side "RECEIPT" block.
            _max_w = 60 * mm
            if _draw_w > _max_w:
                _draw_w = _max_w
                _draw_h = (_lh / _lw) * _draw_w if _lw else _draw_h
            c.drawImage(
                _logo,
                18 * mm,
                H - 22 * mm,
                width=_draw_w,
                height=_draw_h,
                mask='auto',
                preserveAspectRatio=True,
            )
        else:
            raise FileNotFoundError(str(LOGO_PATH))
    except Exception as _e:
        logger.warning(f"PDF logo render fell back to text: {_e}")
        c.setFillColor(colors.white)
        c.setFont("Helvetica-Bold", 26)
        c.drawString(18 * mm, H - 15 * mm, "DAMS")
        c.setFillColor(RED)
        c.setFont("Helvetica-Bold", 10)
        c.drawString(42 * mm, H - 15 * mm, "CAR  RENTAL")
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 14)
    c.drawRightString(W - 18 * mm, H - 15 * mm, "RECEIPT")
    c.setFont("Helvetica", 9)
    booking_id = str(booking.get("_id") or booking.get("id") or "")
    c.drawRightString(W - 18 * mm, H - 22 * mm, f"# {booking_id[-10:].upper()}")

    y = H - 40 * mm

    # Customer block
    c.setFillColor(DARK)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(18 * mm, y, "BILLED TO")
    c.setFont("Helvetica", 10)
    c.setFillColor(MUTED)
    y -= 6 * mm
    c.drawString(18 * mm, y, booking.get("user_name") or "Customer")
    y -= 5 * mm
    c.drawString(18 * mm, y, booking.get("user_email") or "")

    # Issue date (top right)
    created = booking.get("created_at")
    try:
        if isinstance(created, datetime):
            issue_date = created.strftime("%B %d, %Y")
        else:
            issue_date = str(created)[:10]
    except Exception:
        issue_date = ""
    c.setFillColor(DARK)
    c.setFont("Helvetica-Bold", 11)
    c.drawRightString(W - 18 * mm, H - 40 * mm, "ISSUE DATE")
    c.setFillColor(MUTED)
    c.setFont("Helvetica", 10)
    c.drawRightString(W - 18 * mm, H - 46 * mm, issue_date or "—")

    # Rental details
    y -= 14 * mm
    c.setFillColor(DARK)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(18 * mm, y, "RENTAL DETAILS")
    y -= 2 * mm
    c.setStrokeColor(LINE)
    c.line(18 * mm, y, W - 18 * mm, y)
    y -= 7 * mm

    def row(label, value):
        nonlocal y
        c.setFillColor(MUTED)
        c.setFont("Helvetica", 9)
        c.drawString(18 * mm, y, label.upper())
        c.setFillColor(DARK)
        c.setFont("Helvetica-Bold", 10)
        c.drawRightString(W - 18 * mm, y, str(value))
        y -= 6 * mm

    row("Vehicle", booking.get("car_name") or "—")
    pickup_date = (booking.get("pickup_date") or "")[:10]
    dropoff_date = (booking.get("dropoff_date") or "")[:10]
    row("Pickup Date", pickup_date or "—")
    row("Drop-off Date", dropoff_date or "—")
    row("Pickup Location", (booking.get("pickup_location") or {}).get("name") or "—")
    row("Drop-off Location", (booking.get("dropoff_location") or {}).get("name") or "—")
    row("Days", booking.get("days") or 0)
    row("Payment Method", (booking.get("payment_method") or "cash").upper())
    row("Status", (booking.get("status") or "").replace("_", " ").title())
    # Odometer readings (only if collected by admin at pickup/drop-off)
    if booking.get("odometer_in") is not None:
        row("Odometer (Pickup)", f"{booking.get('odometer_in'):,} km")
    if booking.get("odometer_out") is not None:
        row("Odometer (Drop-off)", f"{booking.get('odometer_out'):,} km")

    # Cost breakdown
    y -= 6 * mm
    c.setFillColor(DARK)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(18 * mm, y, "COST BREAKDOWN")
    y -= 2 * mm
    c.line(18 * mm, y, W - 18 * mm, y)
    y -= 7 * mm

    days = booking.get("days", 1) or 1
    subtotal = booking.get("subtotal", 0) or 0
    tax_rate = booking.get("tax_rate", 0) or 0
    tax_amount = booking.get("tax_amount", 0) or 0
    total = booking.get("total_price", 0) or 0
    # Effective daily rate = subtotal / days (handles any discounts/backfilled bookings)
    eff_rate = round(subtotal / days, 2) if days else 0

    row(f"Daily Rate × {days} day(s)", f"${eff_rate:,.2f} × {days}")
    row("Subtotal", f"${subtotal:,.2f}")
    # Extra mileage (only shown if a fee was applied on drop-off)
    extra_mileage_fee = float(booking.get("extra_mileage_fee") or 0)
    if extra_mileage_fee > 0:
        extra_km = booking.get("extra_mileage_km") or 0
        rate = booking.get("extra_mileage_rate") or 0
        row(f"Extra Mileage ({extra_km} km × ${rate:.2f})", f"${extra_mileage_fee:,.2f}")
    row(f"{_tax_label((booking.get('pickup_location') or {}).get('country'))} ({tax_rate}%)", f"${tax_amount:,.2f}")

    # Grand total (highlighted)
    y -= 4 * mm
    c.setFillColor(RED)
    c.rect(18 * mm, y - 4 * mm, W - 36 * mm, 12 * mm, fill=1, stroke=0)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 12)
    c.drawString(22 * mm, y + 1 * mm, "GRAND TOTAL")
    c.setFont("Helvetica-Bold", 14)
    c.drawRightString(W - 22 * mm, y + 0.5 * mm, f"${total:,.2f} USD")
    y -= 18 * mm

    # Refundable security deposit (separate line — NOT added to grand total)
    deposit_amt = float(booking.get("deposit") or 0)
    if deposit_amt > 0:
        c.setFillColor(colors.HexColor("#0a3d80"))
        c.rect(18 * mm, y - 2 * mm, W - 36 * mm, 10 * mm, fill=1, stroke=0)
        c.setFillColor(colors.white)
        c.setFont("Helvetica-Bold", 10)
        c.drawString(22 * mm, y + 1.5 * mm, "REFUNDABLE SECURITY DEPOSIT")
        c.setFont("Helvetica-Bold", 11)
        c.drawRightString(W - 22 * mm, y + 1.5 * mm, f"${deposit_amt:,.2f} USD")
        y -= 6 * mm
        c.setFillColor(MUTED)
        c.setFont("Helvetica-Oblique", 8)
        c.drawString(22 * mm, y - 2 * mm, "Collected at pickup. Refunded at drop-off if no damages or extras are owed.")
        y -= 10 * mm

    # Footer
    c.setFillColor(MUTED)
    c.setFont("Helvetica", 8)
    c.drawString(18 * mm, 18 * mm, "Thank you for choosing DAMS Car Rental. Drive safe!")
    c.drawString(18 * mm, 14 * mm, "For questions, contact support@damscarrental.com")
    c.setFont("Helvetica-Oblique", 7)
    c.drawRightString(W - 18 * mm, 14 * mm, "This is an electronically generated receipt.")

    c.showPage()
    c.save()
    return buf.getvalue()

# ==================== STRIPE PAYMENT ROUTES ====================

from emergentintegrations.payments.stripe.checkout import StripeCheckout, CheckoutSessionResponse, CheckoutSessionRequest, CheckoutStatusResponse

@api_router.post("/payments/checkout")
async def create_checkout(req: CheckoutRequest, request: Request):
    user = await get_authenticated_user(request)
    
    booking = await db.bookings.find_one({"_id": ObjectId(req.booking_id)})
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    
    amount = float(booking["total_price"])
    
    host_url = req.origin_url.rstrip("/")
    success_url = f"{host_url}/booking-success?session_id={{CHECKOUT_SESSION_ID}}"
    cancel_url = f"{host_url}/bookings"
    
    api_key = os.environ["STRIPE_API_KEY"]
    webhook_url = f"{str(request.base_url).rstrip('/')}/api/webhook/stripe"
    stripe_checkout = StripeCheckout(api_key=api_key, webhook_url=webhook_url)
    
    checkout_req = CheckoutSessionRequest(
        amount=amount,
        currency="usd",
        success_url=success_url,
        cancel_url=cancel_url,
        metadata={"booking_id": req.booking_id, "user_id": str(user.get("_id") or user.get("user_id")), "email": user.get("email", "")}
    )
    
    session: CheckoutSessionResponse = await stripe_checkout.create_checkout_session(checkout_req)
    
    # Create payment transaction
    await db.payment_transactions.insert_one({
        "session_id": session.session_id,
        "booking_id": req.booking_id,
        "user_id": str(user.get("_id") or user.get("user_id")),
        "email": user.get("email", ""),
        "amount": amount,
        "currency": "usd",
        "payment_status": "initiated",
        "created_at": datetime.now(timezone.utc)
    })
    
    return {"url": session.url, "session_id": session.session_id}

@api_router.get("/payments/status/{session_id}")
async def get_payment_status(session_id: str, request: Request):
    api_key = os.environ["STRIPE_API_KEY"]
    webhook_url = f"{str(request.base_url).rstrip('/')}/api/webhook/stripe"
    stripe_checkout = StripeCheckout(api_key=api_key, webhook_url=webhook_url)

    # Try emergentintegrations first; if its pydantic validator chokes on
    # Stripe's StripeObject-shaped `metadata`, fall back to a direct Stripe REST call.
    payment_status = None
    session_status = None
    amount_total = None
    currency = None
    try:
        status_obj: CheckoutStatusResponse = await stripe_checkout.get_checkout_status(session_id)
        payment_status = status_obj.payment_status
        session_status = status_obj.status
        amount_total = status_obj.amount_total
        currency = status_obj.currency
    except Exception as lib_err:
        logger.warning(f"emergentintegrations get_checkout_status failed ({lib_err}); falling back to direct Stripe API.")
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                r = await client.get(
                    f"https://api.stripe.com/v1/checkout/sessions/{session_id}",
                    auth=(api_key, ""),
                )
                r.raise_for_status()
                data = r.json()
                payment_status = data.get("payment_status")  # e.g. "paid", "unpaid", "no_payment_required"
                session_status = data.get("status")          # e.g. "complete", "open", "expired"
                amount_total = data.get("amount_total")
                currency = data.get("currency")
        except Exception as api_err:
            logger.error(f"Direct Stripe API fallback also failed: {api_err}")
            raise HTTPException(status_code=502, detail="Could not retrieve payment status from Stripe.")

    # Update transaction
    tx = await db.payment_transactions.find_one({"session_id": session_id})
    if tx:
        new_status = "paid" if payment_status == "paid" else (payment_status or "unknown")
        await db.payment_transactions.update_one(
            {"session_id": session_id},
            {"$set": {"payment_status": new_status, "updated_at": datetime.now(timezone.utc)}}
        )

        if new_status == "paid":
            # Only update booking once
            booking = await db.bookings.find_one({"_id": ObjectId(tx["booking_id"])})
            if booking and booking.get("payment_status") != "paid":
                await db.bookings.update_one(
                    {"_id": ObjectId(tx["booking_id"])},
                    {"$set": {"payment_status": "paid", "status": "confirmed"}}
                )
                # Notify customer (best-effort — copied from webhook handler)
                try:
                    refreshed = await db.bookings.find_one({"_id": ObjectId(tx["booking_id"])})
                    if refreshed:
                        booking_payload = serialize_booking(refreshed)
                        if booking_payload.get("user_email"):
                            await send_booking_email("payment_confirmed", booking_payload, booking_payload.get("user_email"))
                except Exception as _e:
                    logger.warning(f"post-payment email notify error: {_e}")

    return {
        "status": session_status,
        "payment_status": payment_status,
        "amount_total": amount_total,
        "currency": currency,
    }

@api_router.post("/webhook/stripe")
async def stripe_webhook(request: Request):
    body = await request.body()
    signature = request.headers.get("Stripe-Signature", "")
    api_key = os.environ["STRIPE_API_KEY"]
    webhook_url = f"{str(request.base_url).rstrip('/')}/api/webhook/stripe"
    stripe_checkout = StripeCheckout(api_key=api_key, webhook_url=webhook_url)
    
    try:
        event = await stripe_checkout.handle_webhook(body, signature)
        logger.info(f"Stripe webhook: {event.event_type}, session: {event.session_id}")
        
        if event.payment_status == "paid":
            tx = await db.payment_transactions.find_one({"session_id": event.session_id})
            if tx and tx.get("payment_status") != "paid":
                await db.payment_transactions.update_one(
                    {"session_id": event.session_id},
                    {"$set": {"payment_status": "paid", "updated_at": datetime.now(timezone.utc)}}
                )
                await db.bookings.update_one(
                    {"_id": ObjectId(tx["booking_id"])},
                    {"$set": {"payment_status": "paid", "status": "confirmed"}}
                )
                # Notify the customer that the card payment succeeded
                try:
                    booking = await db.bookings.find_one({"_id": ObjectId(tx["booking_id"])})
                    if booking:
                        booking_payload = serialize_booking(booking)
                        car_label = booking_payload.get("car_name") or "your car"
                        await send_push_to_user(
                            booking_payload.get("user_id", ""),
                            "Payment received",
                            f"Card payment confirmed for {car_label}. Your booking is confirmed!",
                            {"type": "booking_update", "booking_id": str(tx["booking_id"]), "status": "confirmed", "payment_status": "paid"},
                        )
                        # Email customer
                        if booking_payload.get("user_email"):
                            await send_booking_email("payment_confirmed", booking_payload, booking_payload.get("user_email"))
                except Exception as _e:
                    logger.warning(f"Stripe webhook push/email notify error: {_e}")
        return {"status": "ok"}
    except Exception as e:
        logger.error(f"Webhook error: {e}")
        return {"status": "error"}

# ==================== ADMIN ROUTES ====================

@api_router.get("/admin/stats")
async def get_admin_stats(request: Request):
    user = await require_permission(request, "dashboard.view")
    
    total_cars = await db.cars.count_documents({})
    total_bookings = await db.bookings.count_documents({})
    # "Registered customers" should ONLY count end-customers — not admins/staff.
    # Falls back to all users for legacy installs where role is missing.
    total_users = await db.users.count_documents({"$or": [{"role": "user"}, {"role": {"$exists": False}}]})
    # Deduplicate booking customers by lowercase email so casing/whitespace
    # variants don't inflate the count.
    booking_emails = await db.bookings.distinct("user_email")
    unique_emails = {(e or "").strip().lower() for e in booking_emails if e}
    unique_emails.discard("")
    unique_booking_customers = len(unique_emails)
    active_bookings = await db.bookings.count_documents({"status": "confirmed"})
    total_locations = await db.locations.count_documents({})
    
    return {
        "total_cars": total_cars,
        "total_bookings": total_bookings,
        "total_users": total_users,
        "unique_booking_customers": unique_booking_customers,
        "active_bookings": active_bookings,
        "total_locations": total_locations
    }


class AdminBroadcastRequest(BaseModel):
    title: str
    body: str
    target: str = "all"  # "all" | "customers" | "admins" | "user:<user_id>"


@api_router.post("/admin/notifications/send")
async def admin_send_notification(req: AdminBroadcastRequest, request: Request):
    """Send a push notification to a chosen audience from the admin panel.

    target options:
      - "all"        → every user with at least one push token
      - "customers"  → all non-admin users with push tokens
      - "admins"     → admin users with push tokens
      - "user:<id>"  → a single specific user
    """
    admin = await require_permission(request, "notifications.send")

    title = (req.title or "").strip()
    body = (req.body or "").strip()
    if not title or not body:
        raise HTTPException(status_code=400, detail="Title and body are required")
    if len(title) > 100:
        raise HTTPException(status_code=400, detail="Title must be ≤ 100 chars")
    if len(body) > 500:
        raise HTTPException(status_code=400, detail="Body must be ≤ 500 chars")

    target = (req.target or "all").strip()
    query: Dict = {}
    if target == "all":
        query = {"push_tokens": {"$exists": True, "$ne": []}}
    elif target == "customers":
        query = {"push_tokens": {"$exists": True, "$ne": []}, "role": {"$ne": "admin"}}
    elif target == "admins":
        query = {"push_tokens": {"$exists": True, "$ne": []}, "role": "admin"}
    elif target.startswith("user:"):
        uid = target.split(":", 1)[1].strip()
        if not ObjectId.is_valid(uid):
            raise HTTPException(status_code=400, detail="Invalid user id")
        query = {"_id": ObjectId(uid)}
    else:
        raise HTTPException(status_code=400, detail="Invalid target. Use 'all' | 'customers' | 'admins' | 'user:<id>'")

    users = await db.users.find(query, {"push_tokens": 1}).to_list(2000)
    all_tokens: List[str] = []
    for u in users:
        all_tokens.extend(u.get("push_tokens") or [])
    # Dedupe
    all_tokens = list({t for t in all_tokens if isinstance(t, str)})
    if not all_tokens:
        return {"sent": 0, "total_recipients": len(users), "reason": "no_tokens_in_audience"}

    result = await send_expo_push(all_tokens, title, body, {"type": "admin_broadcast"})
    return {
        "sent": int(result.get("sent") or 0),
        "requested": int(result.get("requested") or len(all_tokens)),
        "total_recipients": len(users),
        "tokens_count": len(all_tokens),
        "errors": result.get("errors") or [],
        "invalid_tokens_removed": int(result.get("invalid_tokens_removed") or 0),
        "raw_status": result.get("raw_status"),
        "error": result.get("error"),
    }


@api_router.get("/admin/notifications/audience-stats")
async def admin_audience_stats(request: Request):
    """Return how many users have push tokens, segmented by role.
    Useful so the admin sees how many devices a broadcast will reach.
    """
    admin = await require_permission(request, "notifications.send")
    base = {"push_tokens": {"$exists": True, "$ne": []}}
    total = await db.users.count_documents(base)
    customers = await db.users.count_documents({**base, "role": {"$ne": "admin"}})
    admins = await db.users.count_documents({**base, "role": "admin"})
    total_users = await db.users.count_documents({})
    return {
        "total_users": total_users,
        "users_with_push": total,
        "customers_with_push": customers,
        "admins_with_push": admins,
    }


class TestEmailRequest(BaseModel):
    to: str


@api_router.post("/admin/email/test")
async def admin_test_email(req: TestEmailRequest, request: Request):
    """Send a test email to verify SMTP credentials are working. Admin-only."""
    admin = await require_permission(request, "settings.manage")
    if not req.to or "@" not in req.to:
        raise HTTPException(status_code=400, detail="Invalid recipient email")
    html = _email_template(
        "SMTP test email",
        "If you received this, your SMTP credentials are working correctly. 🎉",
        "<p style='color:#666;font-size:13px'>Sent from the DAMS Rent a Car admin panel.</p>",
    )
    result = await send_email(req.to, "DAMS Rent a Car — SMTP test", html)
    return result


# ==================== RENTAL TERMS SETTINGS ====================
DEFAULT_RENTAL_TERMS = """DEFINITIONS. "Agreement" means all terms and conditions found on both sides of this form, any addenda or any additional materials we provide at the time of rental. "You" or "your" means the person identified as the renter on Page 1, any person signing this agreement, any authorized Driver and any person or organization to whom charges are billed by us on the renter's direction. All persons referred to as "you" or "your" are jointly and severally bound by this agreement. "We," "our" or "us" means the Rental Agent identified on Page 1. "Authorized Driver" means you, any additional driver approved by us and listed by us on this agreement, and any other driver authorized by the law of the state where the vehicle is rented provided that person has a valid driver's license and, unless the law of this state requires otherwise, is at least twenty-one (25) years of age. "Vehicle" means the automobile identified in this agreement and any substitute and all its tires, tools, accessories, keys, equipment, keys, and vehicle documents. "Physical damage" means all damage to, or loss of, the Vehicle caused by collision or upset; it does not include damage to, or loss of the Vehicle due to theft, vandalism, act of nature, riot or civil disturbance, hail, flood, or fire. "Loss of use" means the amount calculated by multiplying the number of days/weeks/months from the date of damages to the Vehicle until it is repaired times the corresponding periodic rental rate, unless otherwise provided by law.

RENTAL. This agreement is a contract for the rental of the Vehicle. WE MAKE NO WARRANTIES, EXPRESS, IMPLIED OR APPARENT REGARDING THE VEHICLE, INCLUDING ANY WARRANTY OF MERCHANTABILITY OR THAT THE VEHICLE IS FIT FOR A PARTICULAR PURPOSE. We may repossess the Vehicle at your expense without notice to you, if the Vehicle is abandoned or used in violation of law or this agreement. You waive all recourse against us for any criminal reports or prosecutions that we take against you that arise out of your breach of this agreement.

CONDITION AND RETURN OF VEHICLE. You must return the Vehicle to our rental office or other location we specify on the date and time specified in this agreement and in the same condition that you received it, except for ordinary wear. Service to the Vehicle or replacement of parts or accessories during the rental must have our prior approval. You will check and maintain all fluid levels including the brake fluid level in the master cylinder.

RESPONSIBILITY FOR DAMAGE OR LOSS; REPORTING TO POLICE. You are responsible for all damage to or loss of the Vehicle, loss of use of the Vehicle while it is being repaired, diminution of the Vehicle's value caused by damage to it or repair of it, missing equipment, and all administrative costs we incur due to damage to, or loss of, the Vehicle regardless of whether or not you are at fault, unless this responsibility is otherwise limited by law. You must report all accidents or incidents of theft and vandalism to the police as soon as you discover them. You must report all accidents involving the vehicle to us immediately.

LIABILITY INSURANCE. You are responsible for all damages or losses you cause to others. You agree to provide auto liability insurance covering you, us, and the Vehicle. If you have auto liability insurance, we provide no liability insurance. Where state law requires us to provide auto liability insurance, or if you have no liability insurance, we provide auto liability insurance, excess to any insurance you may have, under a policy of insurance (the "Policy"). The Policy provides bodily injury and property damage liability coverage with limits no higher than minimum levels prescribed by the vehicular financial responsibility laws of the state where the damage or loss occurs. The Policy provides uninsured/underinsured motorist coverage only in states where such coverage is mandated by law. Coverage applies only in the Unites States. Coverage is void if you violate the terms of this Agreement or if you fail to cooperate in any loss investigation conducted by us or our insurer. You and we reject PIP, no fault, and uninsured or underinsured motorist coverage. Giving the vehicle to an unauthorized driver terminates our liability insurance coverage, if any. You will indemnify, defend, and hold us harmless from all liability, costs and attorney fees arising out of use of the Vehicle that are in excess of, or excluded from, the protection provided you, if any, under the policy.

CHARGES. You will pay us on demand for all charges due under this Agreement that are allowed by law, including, but not limited to: (a) time and usage for the period during which you keep the Vehicle; (b) charges for optional services, if you elect to purchase any; (c) applicable sales use and other taxes; (d) loss of, or damage to the Vehicle, which is included in the cost of repair of the retail value of the Vehicle based on valuation methods accepted by the auto insurance industry on the date of the loss if the Vehicle is not repairable, plus loss of use, diminution of the Vehicle's value caused by damage to it or repair to it, and our administrative fees incurred for processing the claim; (e) all fines, penalties, forfeitures, court costs, towing charges and other expenses involving the Vehicle assessed against us or the Vehicle during your rental, unless these expenses are our fault; (f) all expenses we incur in locating and recovering the Vehicle if you fail to return it or we elect to repossess the Vehicle under the terms of this Agreement; (g) all costs, including pre and post judgment attorney fees, we incur collecting payment from you or otherwise enforcing our rights under this agreement; (h) a 2% late payment fee or the highest amount allowed by law, if lower, on all amounts past due; (i) One and one half percent per month interest, or the maximum amount allowed by the laws of the state where the Vehicle is rented, for monies due but not paid upon return of the Vehicle; (j) Fifty dollars ($50.00) plus $5.00 per mile between the renting location and place where the vehicle is returned or abandoned, plus any additional recovery expenses we incur, and (k) Twenty Five dollars ($25.00) or the maximum amount permitted by law, whichever is greater if you pay us with a check backed by insufficient funds.

DEPOSIT. We may use your deposit to pay any amounts owed to us under this agreement.

BREACH OF AGREEMENT. If you breach this agreement, you will be liable for all damage to, or loss of, the Vehicle caused by your breach, unless otherwise provided by law.

MODIFICATIONS. No term of this agreement can be waived or modified except by a writing that we have signed. If you wish to extend the rental period, you must return the Vehicle to our rental office for inspection and written amendment by us of the due in date or time.

MISCELLANEOUS. No waiver by us of any breach of this Agreement will constitute a waiver of any additional breach or waiver of the performance of your obligations under this agreement. Unless prohibited by law, you release us from any liability for consequential special or punitive damages in connection with this rental or the reservation of a vehicle. If any provision of this Agreement is deemed void or unenforceable, the remaining provisions are valid and enforceable. This agreement constitutes the entire Agreement between you and us. All prior representations and agreements between you and us are merged into this agreement.

RENTAL AGREEMENT VIOLATIONS. You agree to properly operate this vehicle. If any of the following acts are committed, any coverage provided to you will be voided: (a) Operation of the Vehicle by an unauthorized driver; (b) Violation of any provision of this Agreement while operating the Vehicle; (c) Driving while intoxicated or under the influence of drugs, alcohol or other substances which would impair driving ability; (d) Reckless driving of the Vehicle to include, among other things, off regularly maintained roadways, to carry hazardous or explosive substances, to carry hazardous waste of any kind, to transport weight in excess of the vehicle's maximum payload capacity, where insufficient clearance or height or width exists, improper loading; (e) Transporting more passengers than number of seat belts or transporting passengers outside of the passenger compartment; (f) Using the Vehicle to participate or act or assist in any activity that violates any law, rule, or regulation; (g) Using vehicle to carry persons or property for hire; (h) Using Vehicle to engage in an organized or any other speed contest; (i) Using Vehicle to tow or push any other vehicle, trailer or other object; (j) Operation of Vehicle by person who has used false or misleading information to obtain the Vehicle; (k) Operating the Vehicle outside the continental United States and Canada; (l) Leave the Vehicle and fail to remove the keys or close and lock all doors, windows, and the trunk and the vehicle is stolen."""


class RentalTermsUpdate(BaseModel):
    terms: str


@api_router.get("/settings/rental-terms")
async def get_rental_terms():
    """Public: return the current rental terms text customers must accept."""
    doc = await db.settings.find_one({"key": "rental_terms"})
    text = (doc or {}).get("value") or DEFAULT_RENTAL_TERMS
    return {"terms": text}


@api_router.put("/admin/settings/rental-terms")
async def update_rental_terms(body: RentalTermsUpdate, request: Request):
    """Admin: update the rental terms text. Stored in settings collection (singleton)."""
    user = await require_permission(request, "settings.manage")
    text = (body.terms or "").strip()
    if not text or len(text) < 10:
        raise HTTPException(status_code=400, detail="Terms text is too short")
    if len(text) > 50000:
        raise HTTPException(status_code=400, detail="Terms text is too long (max 50,000 chars)")
    await db.settings.update_one(
        {"key": "rental_terms"},
        {"$set": {"key": "rental_terms", "value": text, "updated_at": datetime.now(timezone.utc)}},
        upsert=True,
    )
    return {"ok": True, "length": len(text)}


# ==================== PRIVACY POLICY (admin-editable settings) ====================
class PrivacyPolicyUpdate(BaseModel):
    text: str

def _load_default_privacy() -> str:
    """Load the bundled fallback privacy text from disk."""
    try:
        path = _Path(__file__).parent / "legal" / "privacy.txt"
        return path.read_text(encoding="utf-8")
    except Exception as e:
        logger.exception(f"Could not load default privacy.txt: {e}")
        return "Privacy policy is being updated. Please contact info@damsrentacar.com."


@api_router.get("/settings/privacy-policy")
async def get_privacy_policy():
    """Public: return the current privacy policy text. Falls back to bundled default if admin hasn't customised it."""
    doc = await db.settings.find_one({"key": "privacy_policy"})
    text = (doc or {}).get("value") or _load_default_privacy()
    return {"text": text, "updated_at": (doc or {}).get("updated_at")}


@api_router.put("/admin/settings/privacy-policy")
async def update_privacy_policy(body: PrivacyPolicyUpdate, request: Request):
    """Admin: update the privacy policy text. Stored in settings collection (singleton)."""
    user = await require_permission(request, "settings.manage")
    text = (body.text or "").strip()
    if not text or len(text) < 10:
        raise HTTPException(status_code=400, detail="Privacy policy text is too short (min 10 chars)")
    if len(text) > 100000:
        raise HTTPException(status_code=400, detail="Privacy policy text is too long (max 100,000 chars)")
    await db.settings.update_one(
        {"key": "privacy_policy"},
        {"$set": {"key": "privacy_policy", "value": text, "updated_at": datetime.now(timezone.utc)}},
        upsert=True,
    )
    return {"ok": True, "length": len(text)}





@api_router.get("/admin/analytics")
async def get_admin_analytics(request: Request):
    """Aggregated fleet analytics for the admin dashboard.

    Returns:
      - kpis: total_revenue (paid), revenue_this_month, total_bookings, paid_bookings,
              active_bookings, avg_revenue_per_booking
      - monthly_revenue: last 6 months [{month, revenue, count}]
      - top_cars: top 10 most-booked cars [{car_id, car_name, count, revenue}]
      - top_locations: top pickup locations [{name, count}]
      - status_breakdown: {status: count}
      - payment_breakdown: {payment_status: count}
    """
    user = await require_permission(request, "reports.view")

    now = datetime.now(timezone.utc)
    # First day of the current month (UTC)
    month_start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    # 6 months ago (start of that month)
    six_start_year = now.year
    six_start_month = now.month - 5
    while six_start_month <= 0:
        six_start_month += 12
        six_start_year -= 1
    six_months_ago = datetime(six_start_year, six_start_month, 1, tzinfo=timezone.utc)

    # ---- KPIs ----
    total_bookings = await db.bookings.count_documents({})
    paid_bookings = await db.bookings.count_documents({"payment_status": "paid"})
    active_bookings = await db.bookings.count_documents(
        {"status": {"$in": ["confirmed", "active"]}}
    )

    # Total collected revenue (sum total_price across paid bookings)
    paid_revenue_pipeline = [
        {"$match": {"payment_status": "paid"}},
        {"$group": {"_id": None, "total": {"$sum": "$total_price"}}},
    ]
    paid_rev_doc = await db.bookings.aggregate(paid_revenue_pipeline).to_list(1)
    total_revenue = float(paid_rev_doc[0]["total"]) if paid_rev_doc else 0.0

    # Revenue this month (paid only, by created_at)
    month_pipeline = [
        {"$match": {"payment_status": "paid", "created_at": {"$gte": month_start}}},
        {"$group": {"_id": None, "total": {"$sum": "$total_price"}}},
    ]
    month_doc = await db.bookings.aggregate(month_pipeline).to_list(1)
    revenue_this_month = float(month_doc[0]["total"]) if month_doc else 0.0

    avg_rev = (total_revenue / paid_bookings) if paid_bookings > 0 else 0.0

    # ---- Monthly revenue (last 6 months, including current) ----
    monthly_pipeline = [
        {"$match": {"created_at": {"$gte": six_months_ago}}},
        {
            "$group": {
                "_id": {"y": {"$year": "$created_at"}, "m": {"$month": "$created_at"}},
                "revenue": {
                    "$sum": {
                        "$cond": [
                            {"$eq": ["$payment_status", "paid"]},
                            "$total_price",
                            0,
                        ]
                    }
                },
                "count": {"$sum": 1},
            }
        },
        {"$sort": {"_id.y": 1, "_id.m": 1}},
    ]
    monthly_raw = await db.bookings.aggregate(monthly_pipeline).to_list(50)
    monthly_map = {(r["_id"]["y"], r["_id"]["m"]): r for r in monthly_raw}
    # Build a 6-slot array even when months have no data
    monthly_revenue = []
    y, m = six_start_year, six_start_month
    for _ in range(6):
        bucket = monthly_map.get((y, m))
        monthly_revenue.append({
            "month": f"{y:04d}-{m:02d}",
            "revenue": float(bucket["revenue"]) if bucket else 0.0,
            "count": int(bucket["count"]) if bucket else 0,
        })
        m += 1
        if m > 12:
            m = 1
            y += 1

    # ---- Top 10 most-booked cars ----
    cars_pipeline = [
        {
            "$group": {
                "_id": {"car_id": "$car_id", "car_name": "$car_name"},
                "count": {"$sum": 1},
                "revenue": {
                    "$sum": {
                        "$cond": [
                            {"$eq": ["$payment_status", "paid"]},
                            "$total_price",
                            0,
                        ]
                    }
                },
            }
        },
        {"$sort": {"count": -1}},
        {"$limit": 10},
    ]
    cars_raw = await db.bookings.aggregate(cars_pipeline).to_list(10)
    top_cars = [
        {
            "car_id": r["_id"].get("car_id", ""),
            "car_name": r["_id"].get("car_name") or "Unknown",
            "count": int(r["count"]),
            "revenue": float(r["revenue"] or 0),
        }
        for r in cars_raw
    ]

    # ---- Top pickup locations ----
    loc_pipeline = [
        {
            "$group": {
                "_id": "$pickup_location.name",
                "count": {"$sum": 1},
            }
        },
        {"$match": {"_id": {"$ne": None}}},
        {"$sort": {"count": -1}},
        {"$limit": 10},
    ]
    loc_raw = await db.bookings.aggregate(loc_pipeline).to_list(10)
    top_locations = [
        {"name": r["_id"] or "Unknown", "count": int(r["count"])} for r in loc_raw
    ]

    # ---- Status + payment breakdowns ----
    status_pipeline = [
        {"$group": {"_id": "$status", "count": {"$sum": 1}}},
    ]
    status_raw = await db.bookings.aggregate(status_pipeline).to_list(20)
    status_breakdown = {
        (r["_id"] or "unknown"): int(r["count"]) for r in status_raw
    }

    payment_pipeline = [
        {"$group": {"_id": "$payment_status", "count": {"$sum": 1}}},
    ]
    payment_raw = await db.bookings.aggregate(payment_pipeline).to_list(20)
    payment_breakdown = {
        (r["_id"] or "unknown"): int(r["count"]) for r in payment_raw
    }

    return {
        "kpis": {
            "total_revenue": round(total_revenue, 2),
            "revenue_this_month": round(revenue_this_month, 2),
            "total_bookings": total_bookings,
            "paid_bookings": paid_bookings,
            "active_bookings": active_bookings,
            "avg_revenue_per_booking": round(avg_rev, 2),
        },
        "monthly_revenue": monthly_revenue,
        "top_cars": top_cars,
        "top_locations": top_locations,
        "status_breakdown": status_breakdown,
        "payment_breakdown": payment_breakdown,
    }

# ==================== LOCATION ROUTES ====================

def serialize_location(loc):
    loc["id"] = str(loc["_id"])
    del loc["_id"]
    # Tax RATE comes from each location's own tax_rate field (admin-editable,
    # so e.g. different US states can have different rates).
    # Tax LABEL still comes from the country (DR → ITBIS, else → Tax).
    ct = country_tax((loc.get("country") or "").strip())
    loc["tax_rate"] = float(loc.get("tax_rate") or 0.0)
    loc["tax_label"] = ct["label"]
    return loc

@api_router.get("/locations")
async def get_locations(city: Optional[str] = None, type: Optional[str] = None, include_inactive: bool = False):
    """List locations.
    By default only ACTIVE locations are returned (used by mobile app).
    Pass include_inactive=true to also receive deactivated ones (admin view).
    """
    query = {}
    if not include_inactive:
        # active != False captures legacy docs missing the field (default = True)
        query["active"] = {"$ne": False}
    if city:
        query["city"] = {"$regex": city, "$options": "i"}
    if type and type != "both":
        query["$or"] = [{"type": type}, {"type": "both"}]
    locations = await db.locations.find(query).to_list(100)
    return [serialize_location(l) for l in locations]

@api_router.get("/locations/cities/list")
async def get_location_cities():
    # Active-only for customer-facing city pickers.
    cities = await db.locations.distinct("city", {"active": {"$ne": False}})
    return cities

@api_router.get("/locations/tax-by-name")
async def get_tax_by_location_name(name: str):
    """Get tax rate AND minimum booking days for a location.

    Lookup strategy (each step is case-insensitive):
      1) Exact name match
      2) Substring match (DB name contains query OR query contains DB name)
      3) City match (treat the query as a city)
    Falls back to {tax_rate: 0, min_booking_days: 1} if nothing matches.
    """
    import re as _re
    q = (name or "").strip()
    if not q:
        return {"tax_rate": 0.0, "name": q, "city": "", "min_booking_days": 1, "insurance_included": False, "refuel_amount": 0.0, "unlimited_mileage": True, "mileage_limit_per_day": 0, "extra_mileage_charge": 0.0}

    proj = {"_id": 0, "tax_rate": 1, "name": 1, "city": 1, "country": 1, "min_booking_days": 1, "insurance_included": 1, "refuel_amount": 1, "unlimited_mileage": 1, "mileage_limit_per_day": 1, "extra_mileage_charge": 1}
    safe_q = _re.escape(q)

    # 1) Exact (case-insensitive)
    loc = await db.locations.find_one(
        {"name": {"$regex": f"^{safe_q}$", "$options": "i"}}, proj
    )
    # 2) Substring (DB.name contains q)
    if not loc:
        loc = await db.locations.find_one(
            {"name": {"$regex": safe_q, "$options": "i"}}, proj
        )
    # 3) Reverse substring (q contains DB.name) - fetch all and check in Python
    if not loc:
        all_locs = await db.locations.find({}, proj).to_list(500)
        q_lower = q.lower()
        for l in all_locs:
            ln = (l.get("name") or "").strip()
            if ln and ln.lower() in q_lower:
                loc = l
                break
    # 4) City match (case-insensitive exact)
    if not loc:
        loc = await db.locations.find_one(
            {"city": {"$regex": f"^{safe_q}$", "$options": "i"}}, proj
        )
    # 5) City substring (DB.city contains q OR q contains DB.city)
    if not loc:
        loc = await db.locations.find_one(
            {"city": {"$regex": safe_q, "$options": "i"}}, proj
        )

    if loc:
        # Tax RATE from the location's own tax_rate field (admin-editable).
        # Tax LABEL still derived from country (DR → ITBIS, else → Tax).
        country = (loc.get("country") or "").strip()
        ct = country_tax(country)
        return {
            "tax_rate": float(loc.get("tax_rate") or 0.0),
            "tax_label": ct["label"],
            "name": loc.get("name", ""),
            "city": loc.get("city", ""),
            "country": country,
            "min_booking_days": int(loc.get("min_booking_days") or 1),
            "insurance_included": bool(loc.get("insurance_included") or False),
            "refuel_amount": float(loc.get("refuel_amount") or 0.0),
            "unlimited_mileage": bool(loc.get("unlimited_mileage", True)),
            "mileage_limit_per_day": int(loc.get("mileage_limit_per_day") or 0),
            "extra_mileage_charge": float(loc.get("extra_mileage_charge") or 0.0),
        }
    # Unknown location → 0% Tax fallback (same as DEFAULT_COUNTRY_TAX)
    return {
        "tax_rate": float(DEFAULT_COUNTRY_TAX["rate"]),
        "tax_label": DEFAULT_COUNTRY_TAX["label"],
        "name": q,
        "city": "",
        "country": "",
        "min_booking_days": 1,
        "insurance_included": False,
        "refuel_amount": 0.0,
        "unlimited_mileage": True,
        "mileage_limit_per_day": 0,
        "extra_mileage_charge": 0.0,
    }

@api_router.get("/locations/{location_id}")
async def get_location(location_id: str):
    loc = await db.locations.find_one({"_id": ObjectId(location_id)})
    if not loc:
        raise HTTPException(status_code=404, detail="Location not found")
    return serialize_location(loc)

@api_router.post("/locations")
async def create_location(loc: LocationCreate, request: Request):
    user = await require_permission(request, "locations.edit")
    loc_dict = loc.dict()
    loc_dict["created_at"] = datetime.now(timezone.utc)
    result = await db.locations.insert_one(loc_dict)
    loc_dict["id"] = str(result.inserted_id)
    del loc_dict["_id"]
    return loc_dict

async def _cascade_location_change(old_loc: dict, new_loc: dict) -> dict:
    """When an admin renames or re-countries a location, every car &
    booking that referenced the OLD name must be updated, otherwise the
    backend tolerant lookup for tax/min-days/etc. will silently return
    `tax_rate=0` and the customer sees no tax on the confirmation page.

    Cascades:
      * cars.pickup_locations[].name + country        (multi-loc array)
      * cars.dropoff_locations[].name + country       (multi-loc array)
      * cars.pickup_location.name + country           (deprecated singular)
      * cars.dropoff_location.name + country          (deprecated singular)
      * bookings.pickup_location.name + country
      * bookings.dropoff_location.name + country

    Returns a dict with per-collection modified counts (for logging / response).
    """
    import re as _re
    old_name = (old_loc.get("name") or "").strip()
    new_name = (new_loc.get("name") or "").strip()
    old_country = (old_loc.get("country") or "").strip()
    new_country = (new_loc.get("country") or "").strip()

    if not old_name:
        return {}

    name_changed = bool(new_name) and new_name.lower() != old_name.lower()
    country_changed = new_country.lower() != old_country.lower()

    if not name_changed and not country_changed:
        return {}

    # After any rename, the "current" name in downstream docs is new_name
    # (if changed) — otherwise it remains old_name. We use this for the
    # country-only cascade filter.
    current_name = new_name if name_changed else old_name

    old_name_re = {"$regex": f"^{_re.escape(old_name)}$", "$options": "i"}
    current_name_re = {"$regex": f"^{_re.escape(current_name)}$", "$options": "i"}

    counts: dict = {}

    # ---- 1. cars.pickup_locations[] (array) ----
    if name_changed:
        # Rename first so subsequent country cascade can target by new name.
        r = await db.cars.update_many(
            {"pickup_locations.name": old_name_re},
            {"$set": {"pickup_locations.$[el].name": new_name}},
            array_filters=[{"el.name": old_name_re}],
        )
        if r.modified_count:
            counts["cars.pickup_locations.name"] = r.modified_count
    if country_changed:
        r = await db.cars.update_many(
            {"pickup_locations.name": current_name_re},
            {"$set": {"pickup_locations.$[el].country": new_country}},
            array_filters=[{"el.name": current_name_re}],
        )
        if r.modified_count:
            counts["cars.pickup_locations.country"] = r.modified_count

    # ---- 2. cars.dropoff_locations[] (array) ----
    if name_changed:
        r = await db.cars.update_many(
            {"dropoff_locations.name": old_name_re},
            {"$set": {"dropoff_locations.$[el].name": new_name}},
            array_filters=[{"el.name": old_name_re}],
        )
        if r.modified_count:
            counts["cars.dropoff_locations.name"] = r.modified_count
    if country_changed:
        r = await db.cars.update_many(
            {"dropoff_locations.name": current_name_re},
            {"$set": {"dropoff_locations.$[el].country": new_country}},
            array_filters=[{"el.name": current_name_re}],
        )
        if r.modified_count:
            counts["cars.dropoff_locations.country"] = r.modified_count

    # ---- 3. cars.pickup_location (deprecated singular mirror) ----
    if name_changed:
        r = await db.cars.update_many(
            {"pickup_location.name": old_name_re},
            {"$set": {"pickup_location.name": new_name}},
        )
        if r.modified_count:
            counts["cars.pickup_location.name"] = r.modified_count
    if country_changed:
        r = await db.cars.update_many(
            {"pickup_location.name": current_name_re},
            {"$set": {"pickup_location.country": new_country}},
        )
        if r.modified_count:
            counts["cars.pickup_location.country"] = r.modified_count

    # ---- 4. cars.dropoff_location (deprecated singular) ----
    if name_changed:
        r = await db.cars.update_many(
            {"dropoff_location.name": old_name_re},
            {"$set": {"dropoff_location.name": new_name}},
        )
        if r.modified_count:
            counts["cars.dropoff_location.name"] = r.modified_count
    if country_changed:
        r = await db.cars.update_many(
            {"dropoff_location.name": current_name_re},
            {"$set": {"dropoff_location.country": new_country}},
        )
        if r.modified_count:
            counts["cars.dropoff_location.country"] = r.modified_count

    # ---- 5. bookings.pickup_location ----
    if name_changed:
        r = await db.bookings.update_many(
            {"pickup_location.name": old_name_re},
            {"$set": {"pickup_location.name": new_name}},
        )
        if r.modified_count:
            counts["bookings.pickup_location.name"] = r.modified_count
    if country_changed:
        r = await db.bookings.update_many(
            {"pickup_location.name": current_name_re},
            {"$set": {"pickup_location.country": new_country}},
        )
        if r.modified_count:
            counts["bookings.pickup_location.country"] = r.modified_count

    # ---- 6. bookings.dropoff_location ----
    if name_changed:
        r = await db.bookings.update_many(
            {"dropoff_location.name": old_name_re},
            {"$set": {"dropoff_location.name": new_name}},
        )
        if r.modified_count:
            counts["bookings.dropoff_location.name"] = r.modified_count
    if country_changed:
        r = await db.bookings.update_many(
            {"dropoff_location.name": current_name_re},
            {"$set": {"dropoff_location.country": new_country}},
        )
        if r.modified_count:
            counts["bookings.dropoff_location.country"] = r.modified_count

    # ---- 7. cars.stock keyed by location NAME ----
    # `cars.stock` is a dict {<location_name>: <int>}. On rename, the OLD
    # key must be renamed to the NEW key so the booking flow's
    # `car_stock_at(car, new_name)` lookup returns the right unit count
    # (otherwise the very next POST /bookings throws "out of stock at
    # '<NewName>'" because the dict still has {<OldName>: N}).
    #
    # We use case-insensitive matching by scanning each affected car
    # (small set — only cars that had the old name in pickup_locations
    # or dropoff_locations) and rewriting the stock dict in-place. We
    # have to do this in Python because MongoDB doesn't support dynamic
    # field-rename via updateMany when the source key isn't known
    # case-insensitively in advance.
    if name_changed:
        stock_renamed = 0
        async for car in db.cars.find(
            {
                "$or": [
                    {"pickup_locations.name": {"$regex": f"^{_re.escape(new_name)}$", "$options": "i"}},
                    {"dropoff_locations.name": {"$regex": f"^{_re.escape(new_name)}$", "$options": "i"}},
                    {"pickup_location.name": {"$regex": f"^{_re.escape(new_name)}$", "$options": "i"}},
                    {"dropoff_location.name": {"$regex": f"^{_re.escape(new_name)}$", "$options": "i"}},
                ]
            },
            {"_id": 1, "stock": 1},
        ):
            stock_map = car.get("stock") or {}
            if not isinstance(stock_map, dict) or not stock_map:
                continue
            # Find any key matching the OLD name case-insensitively
            old_key = None
            for k in stock_map.keys():
                if (k or "").strip().lower() == old_name.lower():
                    old_key = k
                    break
            if not old_key:
                continue
            # If the NEW key already exists (e.g. case-only rename, or
            # both old and new keys somehow coexist), merge them by
            # summing the counts; otherwise just move the value.
            old_val = int(stock_map.get(old_key) or 0)
            new_val_existing = int(stock_map.get(new_name) or 0) if new_name in stock_map else 0
            merged = old_val + new_val_existing
            updates: dict = {"$unset": {f"stock.{old_key}": ""}, "$set": {f"stock.{new_name}": merged}}
            try:
                await db.cars.update_one({"_id": car["_id"]}, updates)
                stock_renamed += 1
            except Exception as _e:
                logger.warning(f"stock rename failed for car {car.get('_id')}: {_e}")
        if stock_renamed:
            counts["cars.stock"] = stock_renamed

    if counts:
        bits = " | ".join(f"{k}={v}" for k, v in counts.items())
        logger.info(
            f"location rename cascade {old_name!r} (country={old_country!r}) → "
            f"{new_name!r} (country={new_country!r}): {bits}"
        )
    return counts


@api_router.put("/locations/{location_id}")
async def update_location(location_id: str, loc: LocationUpdate, request: Request):
    user = await require_permission(request, "locations.edit")
    update_data = {k: v for k, v in loc.dict().items() if v is not None}
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")

    # Capture the OLD doc BEFORE the $set so we can cascade name / country
    # changes to every car & booking that references this location.
    old_loc = await db.locations.find_one({"_id": ObjectId(location_id)})
    if not old_loc:
        raise HTTPException(status_code=404, detail="Location not found")

    result = await db.locations.update_one({"_id": ObjectId(location_id)}, {"$set": update_data})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Location not found")
    updated = await db.locations.find_one({"_id": ObjectId(location_id)})

    # Cascade — failures are non-fatal so the rename still saves even if
    # one of the bulk updates fails. We log the counts for observability.
    cascade_counts: dict = {}
    try:
        cascade_counts = await _cascade_location_change(old_loc, updated)
    except Exception as _e:
        logger.warning(f"location rename cascade failed for {location_id}: {_e}")

    out = serialize_location(updated)
    if cascade_counts:
        out["_cascade"] = cascade_counts
    return out

@api_router.delete("/locations/{location_id}")
async def delete_location(location_id: str, request: Request):
    """Delete a location and CASCADE-CLEAN every reference to it across the
    database so the deleted location can no longer appear in customer
    listings or the maps UI.

    Cleanup performed:
      • cars.pickup_locations[]   → remove any entry with this name
      • cars.dropoff_locations[]  → remove any entry with this name
      • cars.pickup_location      → clear if it pointed to this (deprecated singular)
      • cars.dropoff_location     → clear if it pointed to this (deprecated singular)
      • cars.stock[<name>]        → unset the stock dict key

    Bookings are deliberately UNTOUCHED — they store a snapshot of the
    location at booking time which must survive deletion for financial /
    historical integrity (the booking map still navigates to the original
    coordinates of where the customer actually was supposed to pick up).

    Returns a small cleanup report so the admin UI can show what happened.
    """
    user = await require_permission(request, "locations.edit")

    # 1. Find the location first so we know its name for the cascade.
    try:
        oid = ObjectId(location_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid location id")
    loc = await db.locations.find_one({"_id": oid})
    if not loc:
        raise HTTPException(status_code=404, detail="Location not found")

    name = (loc.get("name") or "").strip()

    # 2. Cascade-clean cars in parallel collections.
    cascade = {"cars_pickup_locations_removed": 0, "cars_dropoff_locations_removed": 0,
               "cars_singular_pickup_cleared": 0, "cars_singular_dropoff_cleared": 0,
               "cars_stock_key_removed": 0}
    if name:
        # Remove from pickup_locations[] arrays (matches by name).
        r = await db.cars.update_many(
            {"pickup_locations.name": name},
            {"$pull": {"pickup_locations": {"name": name}}},
        )
        cascade["cars_pickup_locations_removed"] = r.modified_count
        # Remove from dropoff_locations[] arrays.
        r = await db.cars.update_many(
            {"dropoff_locations.name": name},
            {"$pull": {"dropoff_locations": {"name": name}}},
        )
        cascade["cars_dropoff_locations_removed"] = r.modified_count
        # Clear deprecated singular fields if they referenced the deleted location.
        r = await db.cars.update_many(
            {"pickup_location.name": name},
            {"$unset": {"pickup_location": ""}},
        )
        cascade["cars_singular_pickup_cleared"] = r.modified_count
        r = await db.cars.update_many(
            {"dropoff_location.name": name},
            {"$unset": {"dropoff_location": ""}},
        )
        cascade["cars_singular_dropoff_cleared"] = r.modified_count
        # Remove this location's stock key from the per-location stock dict.
        # MongoDB requires `$unset` with the exact path; we use a dynamic
        # field name so cars with `stock.<name>` are cleaned in one go.
        r = await db.cars.update_many(
            {f"stock.{name}": {"$exists": True}},
            {"$unset": {f"stock.{name}": ""}},
        )
        cascade["cars_stock_key_removed"] = r.modified_count

    # 3. Finally remove the location itself.
    result = await db.locations.delete_one({"_id": oid})
    if result.deleted_count == 0:
        # Race condition (already deleted in another request).
        raise HTTPException(status_code=404, detail="Location not found")

    logger.info(
        "Location deleted name=%s cascade=%s actor=%s",
        name, cascade, user.get("email"),
    )
    return {"message": "Location deleted", "name": name, "cascade": cascade}


@api_router.post("/admin/locations/repair-references")
async def repair_location_references(request: Request):
    """Scan every car and booking for `pickup_location` / `dropoff_location`
    name references that don't match a current location, attempt a tolerant
    re-match (prefix → city → contains), and if the match is unambiguous,
    update the stored name + country in-place.

    Use this once after an admin has renamed a location WITHOUT the cascade
    (e.g. data created before this endpoint shipped, or manual DB edits).

    Returns a JSON report:
      {
        "orphans_found": int,
        "repaired": int,
        "still_orphaned": [...],
        "details": [...]
      }
    """
    user = await require_permission(request, "locations.edit")

    # Snapshot all current locations
    cur_locs = []
    async for l in db.locations.find({}, {"_id": 0, "name": 1, "city": 1, "country": 1}):
        cur_locs.append(l)
    name_set = {(l.get("name") or "").strip().lower() for l in cur_locs if l.get("name")}

    repaired = 0
    orphans_found = 0
    still_orphaned: list = []
    details: list = []

    async def _try_fix_doc(coll, doc_id, field_path: str, current_name: str):
        nonlocal repaired, orphans_found, still_orphaned, details
        if not current_name:
            return
        if current_name.strip().lower() in name_set:
            return  # already matches a known location
        orphans_found += 1
        loc = await _resolve_location_tolerant(current_name)
        if not loc:
            still_orphaned.append({"collection": coll.name, "id": str(doc_id), "field": field_path, "name": current_name})
            return
        set_payload = {
            f"{field_path}.name": loc.get("name"),
        }
        if loc.get("country"):
            set_payload[f"{field_path}.country"] = loc.get("country")
        await coll.update_one({"_id": doc_id}, {"$set": set_payload})
        repaired += 1
        details.append({
            "collection": coll.name,
            "id": str(doc_id),
            "field": field_path,
            "from": current_name,
            "to": loc.get("name"),
        })

    async def _try_fix_array(coll, doc_id, array_field: str, idx: int, current_name: str):
        nonlocal repaired, orphans_found, still_orphaned, details
        if not current_name:
            return
        if current_name.strip().lower() in name_set:
            return
        orphans_found += 1
        loc = await _resolve_location_tolerant(current_name)
        if not loc:
            still_orphaned.append({"collection": coll.name, "id": str(doc_id), "field": f"{array_field}[{idx}]", "name": current_name})
            return
        set_payload = {f"{array_field}.{idx}.name": loc.get("name")}
        if loc.get("country"):
            set_payload[f"{array_field}.{idx}.country"] = loc.get("country")
        await coll.update_one({"_id": doc_id}, {"$set": set_payload})
        repaired += 1
        details.append({
            "collection": coll.name,
            "id": str(doc_id),
            "field": f"{array_field}[{idx}]",
            "from": current_name,
            "to": loc.get("name"),
        })

    # ---- CARS ----
    async for c in db.cars.find({}, {
        "pickup_location": 1, "dropoff_location": 1,
        "pickup_locations": 1, "dropoff_locations": 1, "stock": 1,
    }):
        cid = c.get("_id")
        if isinstance(c.get("pickup_location"), dict):
            await _try_fix_doc(db.cars, cid, "pickup_location", (c["pickup_location"].get("name") or "").strip())
        if isinstance(c.get("dropoff_location"), dict):
            await _try_fix_doc(db.cars, cid, "dropoff_location", (c["dropoff_location"].get("name") or "").strip())
        for i, pl in enumerate(c.get("pickup_locations") or []):
            if isinstance(pl, dict):
                await _try_fix_array(db.cars, cid, "pickup_locations", i, (pl.get("name") or "").strip())
        for i, pl in enumerate(c.get("dropoff_locations") or []):
            if isinstance(pl, dict):
                await _try_fix_array(db.cars, cid, "dropoff_locations", i, (pl.get("name") or "").strip())

        # Repair stock keys (dict keyed by location name). Iterate keys and
        # for each one that's an orphan, try to tolerant-match to a real
        # location and rename the key in-place (merging counts if needed).
        stock_map = c.get("stock") or {}
        if isinstance(stock_map, dict):
            for k in list(stock_map.keys()):
                kname = (k or "").strip()
                if not kname:
                    continue
                if kname.lower() in name_set:
                    continue
                orphans_found += 1
                loc = await _resolve_location_tolerant(kname)
                if not loc:
                    still_orphaned.append({"collection": "cars", "id": str(cid), "field": f"stock.{k}", "name": kname})
                    continue
                new_key = loc.get("name") or kname
                if new_key == k:
                    continue
                old_val = int(stock_map.get(k) or 0)
                existing = int(stock_map.get(new_key) or 0)
                merged = old_val + existing
                try:
                    await db.cars.update_one(
                        {"_id": cid},
                        {"$unset": {f"stock.{k}": ""}, "$set": {f"stock.{new_key}": merged}},
                    )
                    repaired += 1
                    details.append({
                        "collection": "cars",
                        "id": str(cid),
                        "field": f"stock.{k}",
                        "from": kname,
                        "to": new_key,
                    })
                except Exception as _e:
                    logger.warning(f"stock key repair failed for car {cid}: {_e}")

    # ---- BOOKINGS ----
    async for b in db.bookings.find({}, {"pickup_location": 1, "dropoff_location": 1}):
        bid = b.get("_id")
        if isinstance(b.get("pickup_location"), dict):
            await _try_fix_doc(db.bookings, bid, "pickup_location", (b["pickup_location"].get("name") or "").strip())
        if isinstance(b.get("dropoff_location"), dict):
            await _try_fix_doc(db.bookings, bid, "dropoff_location", (b["dropoff_location"].get("name") or "").strip())

    logger.info(
        f"location reference repair: orphans_found={orphans_found} repaired={repaired} "
        f"still_orphaned={len(still_orphaned)}"
    )

    return {
        "orphans_found": orphans_found,
        "repaired": repaired,
        "still_orphaned": still_orphaned,
        "details": details,
    }


@api_router.post("/admin/locations/purge-orphans")
async def purge_orphan_location_references(request: Request, dry_run: bool = False):
    """Remove every reference in `cars` to a location name that does NOT
    exist in the current `locations` collection (i.e. the location was
    deleted at some point, leaving stale references in the car documents).

    This is the user-facing equivalent of "delete these stale location
    chips from every vehicle in production".

    Cleans:
      • cars.pickup_locations[]   → $pull entries whose name is orphaned
      • cars.dropoff_locations[]  → $pull entries whose name is orphaned
      • cars.pickup_location      → $unset if its name is orphaned (singular legacy)
      • cars.dropoff_location     → $unset if its name is orphaned (singular legacy)
      • cars.stock                → $unset stock.<orphan_name>

    Bookings are deliberately UNTOUCHED — they are historical snapshots and
    must preserve the original booked-location for receipts / audit.

    Pass `?dry_run=true` to preview without writing.

    Returns:
      {
        ok, dry_run,
        active_locations: [...current names...],
        orphans: [...the orphan names that were/will-be removed...],
        modified: {pickup_arrays, dropoff_arrays, singular_pickup, singular_dropoff, stock_keys},
        cars_affected: int
      }
    """
    user = await require_permission(request, "locations.edit")

    # 1. Snapshot the canonical set of active location names.
    active_names: set[str] = set()
    async for l in db.locations.find({}, {"_id": 0, "name": 1}):
        n = (l.get("name") or "").strip()
        if n:
            active_names.add(n)

    # 2. Scan cars and collect every distinct orphan location name.
    orphan_names: set[str] = set()
    cars_affected: set[str] = set()
    async for c in db.cars.find({}, {"_id": 1, "pickup_locations.name": 1, "dropoff_locations.name": 1,
                                       "pickup_location.name": 1, "dropoff_location.name": 1, "stock": 1}):
        any_orphan = False
        for entry in (c.get("pickup_locations") or []):
            n = (entry.get("name") or "").strip()
            if n and n not in active_names:
                orphan_names.add(n); any_orphan = True
        for entry in (c.get("dropoff_locations") or []):
            n = (entry.get("name") or "").strip()
            if n and n not in active_names:
                orphan_names.add(n); any_orphan = True
        sp = ((c.get("pickup_location") or {}).get("name") or "").strip()
        if sp and sp not in active_names:
            orphan_names.add(sp); any_orphan = True
        sd = ((c.get("dropoff_location") or {}).get("name") or "").strip()
        if sd and sd not in active_names:
            orphan_names.add(sd); any_orphan = True
        for k in (c.get("stock") or {}).keys():
            if k and k not in active_names:
                orphan_names.add(k); any_orphan = True
        if any_orphan:
            cars_affected.add(str(c["_id"]))

    modified = {"pickup_arrays": 0, "dropoff_arrays": 0,
                "singular_pickup": 0, "singular_dropoff": 0, "stock_keys": 0}

    # 3. If just previewing, return without writing anything.
    if dry_run or not orphan_names:
        logger.info("Purge orphans (dry_run=%s) active=%d orphans=%s cars=%d",
                    dry_run, len(active_names), sorted(orphan_names), len(cars_affected))
        return {
            "ok": True, "dry_run": True if dry_run else (len(orphan_names) == 0),
            "active_locations": sorted(active_names),
            "orphans": sorted(orphan_names),
            "modified": modified,
            "cars_affected": len(cars_affected),
        }

    # 4. Perform the cleanup. We iterate orphan names so we can use the
    #    field-specific update path (Mongo $unset needs the exact path).
    for orphan in orphan_names:
        # $pull from arrays
        r = await db.cars.update_many(
            {"pickup_locations.name": orphan},
            {"$pull": {"pickup_locations": {"name": orphan}}},
        )
        modified["pickup_arrays"] += r.modified_count
        r = await db.cars.update_many(
            {"dropoff_locations.name": orphan},
            {"$pull": {"dropoff_locations": {"name": orphan}}},
        )
        modified["dropoff_arrays"] += r.modified_count
        # $unset singular legacy fields
        r = await db.cars.update_many(
            {"pickup_location.name": orphan},
            {"$unset": {"pickup_location": ""}},
        )
        modified["singular_pickup"] += r.modified_count
        r = await db.cars.update_many(
            {"dropoff_location.name": orphan},
            {"$unset": {"dropoff_location": ""}},
        )
        modified["singular_dropoff"] += r.modified_count
        # $unset stock key
        r = await db.cars.update_many(
            {f"stock.{orphan}": {"$exists": True}},
            {"$unset": {f"stock.{orphan}": ""}},
        )
        modified["stock_keys"] += r.modified_count

    logger.info(
        "Purge orphans actor=%s active=%d orphans=%s cars=%d modified=%s",
        user.get("email"), len(active_names), sorted(orphan_names), len(cars_affected), modified,
    )
    return {
        "ok": True, "dry_run": False,
        "active_locations": sorted(active_names),
        "orphans": sorted(orphan_names),
        "modified": modified,
        "cars_affected": len(cars_affected),
    }


# Browse cars by location
@api_router.get("/cars/by-location/{location_id}")
async def get_cars_by_location(location_id: str):
    loc = await db.locations.find_one({"_id": ObjectId(location_id)})
    if not loc:
        raise HTTPException(status_code=404, detail="Location not found")
    loc_name = loc.get("name", "")
    cars = await db.cars.find({
        "available": True,
        "$or": [
            {"pickup_location.name": loc_name},
            {"dropoff_location.name": loc_name},
            {"pickup_location.location_id": location_id},
            {"dropoff_location.location_id": location_id},
        ]
    }).to_list(100)
    return [serialize_car(c) for c in cars]

# ==================== IMAGE UPLOAD ====================

import base64

UPLOAD_DIR = _Path(__file__).parent / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)

class ImageUpload(BaseModel):
    image_data: str  # base64 encoded image
    filename: Optional[str] = None

@api_router.post("/upload/image")
async def upload_image(data: ImageUpload, request: Request):
    user = await get_authenticated_user(request)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    
    try:
        # Handle data URL format (data:image/jpeg;base64,...)
        image_str = data.image_data
        if "," in image_str:
            image_str = image_str.split(",", 1)[1]
        
        # Validate base64
        image_bytes = base64.b64decode(image_str)
        
        # Determine mime type from filename extension
        ext = "jpeg"
        if data.filename:
            raw_ext = data.filename.rsplit(".", 1)[-1].lower() if "." in data.filename else "jpg"
            if raw_ext in ["jpg", "jpeg", "png", "webp", "gif"]:
                ext = "jpeg" if raw_ext == "jpg" else raw_ext
        
        # Enforce a reasonable size cap (3MB) to keep DB lean
        if len(image_bytes) > 3 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Image too large (max 3MB after compression). Please use a smaller photo.")
        
        # Return as a data URL embedded directly - stored in MongoDB so it survives deploys
        # and works across preview/production environments seamlessly
        data_url = f"data:image/{ext};base64,{image_str}"
        
        # Also persist to disk as a backup (best-effort, non-fatal if it fails)
        fname = f"{uuid.uuid4().hex[:12]}.{ext if ext != 'jpeg' else 'jpg'}"
        try:
            filepath = UPLOAD_DIR / fname
            filepath.write_bytes(image_bytes)
        except Exception as fe:
            logger.warning(f"Disk backup failed (ok, data URL is primary): {fe}")
        
        return {"url": data_url, "filename": fname}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Image upload error: {e}")
        raise HTTPException(status_code=400, detail=f"Upload failed: {str(e)}")

# ==================== REVIEW ROUTES ====================

def serialize_review(rev):
    rev["id"] = str(rev["_id"])
    del rev["_id"]
    return rev

@api_router.get("/reviews/{car_id}")
async def get_car_reviews(car_id: str):
    reviews = await db.reviews.find({"car_id": car_id}).sort("created_at", -1).to_list(50)
    return [serialize_review(r) for r in reviews]

@api_router.post("/reviews")
async def create_review(review: ReviewCreate, request: Request):
    user = await get_authenticated_user(request)
    user_id = str(user.get("_id") or user.get("id") or user.get("user_id"))

    if review.rating < 1 or review.rating > 5:
        raise HTTPException(status_code=400, detail="Rating must be between 1 and 5")

    # Check car exists
    car = await db.cars.find_one({"_id": ObjectId(review.car_id)})
    if not car:
        raise HTTPException(status_code=404, detail="Car not found")

    # Check if user already reviewed this car
    existing = await db.reviews.find_one({"car_id": review.car_id, "user_id": user_id})
    if existing:
        # Update existing review
        await db.reviews.update_one(
            {"_id": existing["_id"]},
            {"$set": {"rating": review.rating, "comment": review.comment, "updated_at": datetime.now(timezone.utc)}}
        )
        updated = await db.reviews.find_one({"_id": existing["_id"]})
        return serialize_review(updated)

    review_doc = {
        "car_id": review.car_id,
        "user_id": user_id,
        "user_name": user.get("name", "Anonymous"),
        "user_email": user.get("email", ""),
        "rating": review.rating,
        "comment": review.comment,
        "created_at": datetime.now(timezone.utc)
    }
    result = await db.reviews.insert_one(review_doc)
    review_doc["id"] = str(result.inserted_id)
    del review_doc["_id"]
    return review_doc

@api_router.delete("/reviews/{review_id}")
async def delete_review(review_id: str, request: Request):
    user = await get_authenticated_user(request)
    review = await db.reviews.find_one({"_id": ObjectId(review_id)})
    if not review:
        raise HTTPException(status_code=404, detail="Review not found")
    user_id = str(user.get("_id") or user.get("id") or user.get("user_id"))
    if review["user_id"] != user_id and user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Not authorized")
    await db.reviews.delete_one({"_id": ObjectId(review_id)})
    return {"message": "Review deleted"}

# ==================== DATA MIGRATION ====================

def _image_url_to_data_url(image_url: str) -> str:
    """Convert a file-based image URL (/api/uploads/xxx.jpg) to a base64 data URL
    by reading the file from disk. Returns the original URL if conversion fails
    or if the URL is already a data URL / external URL we cannot fetch.
    """
    if not image_url or image_url.startswith("data:"):
        return image_url
    # Extract filename from any URL that ends with /api/uploads/<filename>
    try:
        if "/api/uploads/" in image_url:
            fname = image_url.rsplit("/api/uploads/", 1)[1].split("?")[0].split("#")[0]
            fpath = UPLOAD_DIR / fname
            if fpath.exists() and fpath.is_file():
                ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else "jpeg"
                if ext == "jpg":
                    ext = "jpeg"
                data = fpath.read_bytes()
                b64 = base64.b64encode(data).decode("ascii")
                return f"data:image/{ext};base64,{b64}"
    except Exception as e:
        logger.warning(f"Could not convert image to data URL: {e}")
    return image_url


@api_router.get("/admin/export")
async def export_data(request: Request):
    """Export all cars and locations for migration to another environment.
    Car images stored as file URLs are embedded as base64 data URLs so they
    travel with the export and don't break on the destination environment.
    """
    user = await require_permission(request, "reports.export")
    
    cars = await db.cars.find({}, {"_id": 0, "created_at": 0}).to_list(500)
    locations_data = await db.locations.find({}, {"_id": 0, "created_at": 0}).to_list(500)
    
    # Embed file-based images as data URLs so they survive migration
    for car in cars:
        if car.get("image_url"):
            car["image_url"] = _image_url_to_data_url(car["image_url"])
    
    return {"cars": cars, "locations": locations_data, "count": {"cars": len(cars), "locations": len(locations_data)}}


@api_router.post("/admin/migrate-images")
async def migrate_images(request: Request):
    """Convert all cars whose image_url points to a local file
    (/api/uploads/xxx.jpg) into embedded base64 data URLs stored in MongoDB.
    This makes images deploy-safe and portable across environments.
    """
    user = await require_permission(request, "admins.manage")
    
    converted = 0
    failed = 0
    already_ok = 0
    cars = await db.cars.find({}).to_list(500)
    for car in cars:
        url = car.get("image_url") or ""
        if not url or url.startswith("data:"):
            already_ok += 1
            continue
        if "/api/uploads/" not in url:
            # External URL (e.g. unsplash) – leave as-is, it's already portable
            already_ok += 1
            continue
        new_url = _image_url_to_data_url(url)
        if new_url.startswith("data:"):
            car_id = car.get("id") or car.get("_id")
            if car_id is not None:
                await db.cars.update_one({"_id": car["_id"]}, {"$set": {"image_url": new_url}})
                converted += 1
            else:
                failed += 1
        else:
            failed += 1
    return {
        "message": f"Converted {converted} car image(s) to embedded base64. {already_ok} already portable, {failed} could not be read from disk.",
        "converted": converted,
        "already_portable": already_ok,
        "failed": failed,
    }

@api_router.post("/admin/import")
async def import_data(request: Request):
    """Import cars and locations from another environment. Replaces existing data."""
    user = await require_permission(request, "admins.manage")
    
    body = await request.json()
    imported_cars = 0
    imported_locs = 0
    
    # Import locations first (cars reference them)
    if "locations" in body and body["locations"]:
        for loc in body["locations"]:
            existing = await db.locations.find_one({"name": loc.get("name"), "city": loc.get("city")})
            if not existing:
                loc["created_at"] = datetime.now(timezone.utc)
                await db.locations.insert_one(loc)
                imported_locs += 1
    
    # Import cars
    if "cars" in body and body["cars"]:
        for car in body["cars"]:
            existing = await db.cars.find_one({"name": car.get("name"), "brand": car.get("brand")})
            if not existing:
                car["created_at"] = datetime.now(timezone.utc)
                await db.cars.insert_one(car)
                imported_cars += 1
    
    return {"message": f"Imported {imported_cars} cars and {imported_locs} locations", "imported_cars": imported_cars, "imported_locations": imported_locs}


# ==================== DB BACKUP & RESTORE ====================
# Full database backup/restore — exports/imports EVERY collection.
# Available formats: JSON (single file) or ZIP (one .json per collection).
# Permission gate: super-admin role only (writes everywhere → destructive).

# Collections to include in the backup. Excludes payment_transactions for PCI safety.
BACKUP_COLLECTIONS = [
    "users",
    "cars",
    "locations",
    "bookings",
    "promo_codes",
    "reviews",
    "audit_log",
    "settings",
]

def _json_default(o):
    """JSON serializer that handles MongoDB-specific types."""
    from bson import ObjectId as _OID
    if isinstance(o, _OID):
        return {"$oid": str(o)}
    if isinstance(o, datetime):
        return {"$date": o.isoformat()}
    if isinstance(o, bytes):
        try:
            return o.decode("utf-8")
        except Exception:
            import base64 as _b64
            return {"$binary": _b64.b64encode(o).decode("ascii")}
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


def _json_object_hook(d):
    """Reverse the encoding done by _json_default."""
    from bson import ObjectId as _OID
    if isinstance(d, dict):
        if set(d.keys()) == {"$oid"}:
            try:
                return _OID(d["$oid"])
            except Exception:
                return d["$oid"]
        if set(d.keys()) == {"$date"}:
            try:
                return datetime.fromisoformat(d["$date"])
            except Exception:
                return d["$date"]
    return d


async def _collect_backup_data() -> dict:
    """Return {collection_name: [docs]} for every collection in BACKUP_COLLECTIONS."""
    data = {}
    for col in BACKUP_COLLECTIONS:
        try:
            docs = await db[col].find({}).to_list(length=None)
            data[col] = docs
        except Exception as e:
            logger.warning(f"Backup: failed to read collection '{col}': {e}")
            data[col] = []
    return data


@api_router.get("/admin/db-backup")
async def db_backup(request: Request, format: str = "json"):
    """Export the entire database as JSON or ZIP.
    Query params:
      - format=json (default) → single .json file
      - format=zip            → .zip with one .json per collection
    """
    user = await require_permission(request, "admins.manage")

    data = await _collect_backup_data()
    counts = {k: len(v) for k, v in data.items()}
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    fmt = (format or "json").lower().strip()

    await log_admin_action(
        user, "db.backup", target="",
        meta={"format": fmt, "counts": counts}, request=request,
    )

    if fmt == "zip":
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            # One JSON file per collection
            for col, docs in data.items():
                zf.writestr(f"{col}.json", json.dumps(docs, default=_json_default, ensure_ascii=False, indent=2))
            # Manifest
            manifest = {
                "type": "dams_car_rental_db_backup",
                "version": 1,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "collections": BACKUP_COLLECTIONS,
                "counts": counts,
            }
            zf.writestr("manifest.json", json.dumps(manifest, indent=2))
        buf.seek(0)
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="dams-db-backup-{ts}.zip"'},
        )

    # Default: JSON
    payload = {
        "type": "dams_car_rental_db_backup",
        "version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "counts": counts,
        "data": data,
    }
    return StreamingResponse(
        iter([json.dumps(payload, default=_json_default, ensure_ascii=False, indent=2).encode("utf-8")]),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="dams-db-backup-{ts}.json"'},
    )


@api_router.post("/admin/db-restore")
async def db_restore(request: Request, file: UploadFile = File(...), wipe_first: bool = Form(False)):
    """Restore the database from a backup file (.json or .zip from /admin/db-backup).
    Form params:
      - file        : the backup file (multipart upload)
      - wipe_first  : if true, each collection is DROPPED before inserting (true replace).
                      if false, documents are upserted by _id (safer; merges with existing data).
    """
    user = await require_permission(request, "admins.manage")

    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty file uploaded.")

    # ---- Detect format ----
    collections_payload: dict = {}
    name = (file.filename or "").lower()
    is_zip = name.endswith(".zip") or raw[:2] == b"PK"

    try:
        if is_zip:
            import io
            import zipfile
            with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
                for member in zf.namelist():
                    if not member.endswith(".json") or member == "manifest.json":
                        continue
                    col_name = member.rsplit("/", 1)[-1][:-5]  # strip .json
                    if col_name not in BACKUP_COLLECTIONS:
                        continue
                    with zf.open(member) as fh:
                        docs = json.loads(fh.read().decode("utf-8"), object_hook=_json_object_hook)
                        if isinstance(docs, list):
                            collections_payload[col_name] = docs
        else:
            parsed = json.loads(raw.decode("utf-8"), object_hook=_json_object_hook)
            # Accept either {data: {col: [docs]}} (our format) OR a flat {col: [docs]} dict
            if isinstance(parsed, dict) and "data" in parsed and isinstance(parsed["data"], dict):
                src = parsed["data"]
            elif isinstance(parsed, dict):
                src = parsed
            else:
                raise ValueError("Unrecognized JSON shape")
            for col, docs in src.items():
                if col in BACKUP_COLLECTIONS and isinstance(docs, list):
                    collections_payload[col] = docs
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Could not parse backup file: {e}")

    if not collections_payload:
        raise HTTPException(status_code=400, detail="No restorable collections found in the backup file.")

    # ---- Apply the restore ----
    summary = {}
    for col_name, docs in collections_payload.items():
        try:
            inserted = 0
            updated = 0
            if wipe_first:
                await db[col_name].delete_many({})
                if docs:
                    # Bulk insert. Mongo's insert_many is fine since we're starting clean.
                    await db[col_name].insert_many(docs)
                    inserted = len(docs)
            else:
                # Upsert by _id. If no _id, just insert.
                from bson import ObjectId as _OID
                from pymongo import UpdateOne, InsertOne
                ops = []
                for d in docs:
                    _id = d.get("_id")
                    if _id is not None:
                        ops.append(UpdateOne({"_id": _id}, {"$set": d}, upsert=True))
                    else:
                        ops.append(InsertOne(d))
                if ops:
                    res = await db[col_name].bulk_write(ops, ordered=False)
                    inserted = (res.inserted_count or 0) + (res.upserted_count or 0)
                    updated = res.modified_count or 0
            summary[col_name] = {"inserted": inserted, "updated": updated, "total": len(docs)}
        except Exception as e:
            logger.exception(f"Restore failed for collection '{col_name}': {e}")
            summary[col_name] = {"error": str(e), "total": len(docs)}

    await log_admin_action(
        user, "db.restore", target="",
        meta={"wipe_first": wipe_first, "summary": summary, "source_file": file.filename or ""},
        request=request,
    )
    return {"message": "Restore completed.", "wipe_first": wipe_first, "summary": summary}


# ==================== SEED DATA ====================

SEED_LOCATIONS = [
    {
        "name": "Punta Cana Airport",
        "address": "Carretera Coral, Punta Cana 23000",
        "city": "Punta Cana",
        "country": "Dominican Republic",
        "lat": 18.5670,
        "lng": -68.3634,
        "type": "both",
        "tax_rate": 18.0
    },
    {
        "name": "Bavaro Beach Hub",
        "address": "Av. Alemania, Bavaro, Punta Cana 23301",
        "city": "Punta Cana",
        "country": "Dominican Republic",
        "lat": 18.6871,
        "lng": -68.4484,
        "type": "both",
        "tax_rate": 18.0
    },
    {
        "name": "Santo Domingo Downtown",
        "address": "Calle El Conde 103, Zona Colonial, Santo Domingo 10210",
        "city": "Santo Domingo",
        "country": "Dominican Republic",
        "lat": 18.4722,
        "lng": -69.8830,
        "type": "both",
        "tax_rate": 18.0
    },
    {
        "name": "Las Americas Airport SDQ",
        "address": "Autopista Las Americas Km 22, Santo Domingo Este",
        "city": "Santo Domingo",
        "country": "Dominican Republic",
        "lat": 18.4297,
        "lng": -69.6689,
        "type": "both",
        "tax_rate": 18.0
    },
    {
        "name": "Miami International Airport",
        "address": "2100 NW 42nd Ave, Miami, FL 33126",
        "city": "Miami",
        "country": "USA",
        "lat": 25.7959,
        "lng": -80.2870,
        "type": "both",
        "tax_rate": 7.0
    },
    {
        "name": "Miami Beach Rental Center",
        "address": "1200 Collins Ave, Miami Beach, FL 33139",
        "city": "Miami",
        "country": "USA",
        "lat": 25.7826,
        "lng": -80.1341,
        "type": "both",
        "tax_rate": 7.0
    },
    {
        "name": "JFK Airport New York",
        "address": "Queens, NY 11430",
        "city": "New York",
        "country": "USA",
        "lat": 40.6413,
        "lng": -73.7781,
        "type": "both",
        "tax_rate": 8.875
    },
    {
        "name": "Manhattan Midtown Hub",
        "address": "420 W 42nd St, New York, NY 10036",
        "city": "New York",
        "country": "USA",
        "lat": 40.7580,
        "lng": -73.9941,
        "type": "both",
        "tax_rate": 8.875
    }
]

SEED_CARS = [
    {
        "name": "Tesla Model 3",
        "brand": "Tesla",
        "model": "Model 3",
        "year": 2024,
        "category": "Electric",
        "price_per_day": 89.00,
        "seats": 5,
        "transmission": "Automatic",
        "fuel_type": "Electric",
        "description": "Premium electric sedan with autopilot. 358 miles of range.",
        "image_url": "https://images.unsplash.com/photo-1560958089-b8a1929cea89?w=800",
        "pickup_location": {"name": "Punta Cana Airport", "lat": 18.5670, "lng": -68.3634, "address": "Carretera Coral, Punta Cana 23000"},
        "dropoff_location": {"name": "Bavaro Beach Hub", "lat": 18.6871, "lng": -68.4484, "address": "Av. Alemania, Bavaro, Punta Cana 23301"},
        "available": True
    },
    {
        "name": "BMW X5 xDrive",
        "brand": "BMW",
        "model": "X5",
        "year": 2024,
        "category": "SUV",
        "price_per_day": 120.00,
        "seats": 7,
        "transmission": "Automatic",
        "fuel_type": "Gasoline",
        "description": "Luxury SUV with spacious interior and advanced tech.",
        "image_url": "https://images.unsplash.com/photo-1637575694029-383a6c97a806?w=800",
        "pickup_location": {"name": "Santo Domingo Downtown", "lat": 18.4722, "lng": -69.8830, "address": "Calle El Conde 103, Zona Colonial"},
        "dropoff_location": {"name": "Las Americas Airport SDQ", "lat": 18.4297, "lng": -69.6689, "address": "Autopista Las Americas Km 22"},
        "available": True
    },
    {
        "name": "Mercedes-Benz S-Class",
        "brand": "Mercedes-Benz",
        "model": "S-Class",
        "year": 2024,
        "category": "Luxury",
        "price_per_day": 199.00,
        "seats": 5,
        "transmission": "Automatic",
        "fuel_type": "Gasoline",
        "description": "The pinnacle of luxury sedans. Unmatched comfort and technology.",
        "image_url": "https://images.unsplash.com/photo-1618843479313-40f8afb4b4d8?w=800",
        "pickup_location": {"name": "Miami International Airport", "lat": 25.7959, "lng": -80.2870, "address": "2100 NW 42nd Ave, Miami, FL 33126"},
        "dropoff_location": {"name": "Miami Beach Rental Center", "lat": 25.7826, "lng": -80.1341, "address": "1200 Collins Ave, Miami Beach"},
        "available": True
    },
    {
        "name": "Toyota Camry",
        "brand": "Toyota",
        "model": "Camry",
        "year": 2024,
        "category": "Sedan",
        "price_per_day": 55.00,
        "seats": 5,
        "transmission": "Automatic",
        "fuel_type": "Gasoline",
        "description": "Reliable and fuel-efficient sedan. Perfect for daily commuting.",
        "image_url": "https://images.unsplash.com/photo-1621007947382-bb3c3994e3fb?w=800",
        "pickup_location": {"name": "JFK Airport New York", "lat": 40.6413, "lng": -73.7781, "address": "Queens, NY 11430"},
        "dropoff_location": {"name": "Manhattan Midtown Hub", "lat": 40.7580, "lng": -73.9941, "address": "420 W 42nd St, New York, NY 10036"},
        "available": True
    },
    {
        "name": "Porsche 911 Carrera",
        "brand": "Porsche",
        "model": "911",
        "year": 2024,
        "category": "Sports",
        "price_per_day": 299.00,
        "seats": 2,
        "transmission": "Automatic",
        "fuel_type": "Gasoline",
        "description": "Iconic sports car. Raw driving thrills with everyday usability.",
        "image_url": "https://images.unsplash.com/photo-1503376780353-7e6692767b70?w=800",
        "pickup_location": {"name": "Miami Beach Rental Center", "lat": 25.7826, "lng": -80.1341, "address": "1200 Collins Ave, Miami Beach"},
        "dropoff_location": {"name": "Miami International Airport", "lat": 25.7959, "lng": -80.2870, "address": "2100 NW 42nd Ave, Miami, FL 33126"},
        "available": True
    },
    {
        "name": "Range Rover Sport",
        "brand": "Land Rover",
        "model": "Range Rover Sport",
        "year": 2024,
        "category": "SUV",
        "price_per_day": 175.00,
        "seats": 5,
        "transmission": "Automatic",
        "fuel_type": "Gasoline",
        "description": "Premium SUV combining off-road capability with luxury.",
        "image_url": "https://images.unsplash.com/photo-1736794111724-f7ddff6ab8f4?w=800",
        "pickup_location": {"name": "Bavaro Beach Hub", "lat": 18.6871, "lng": -68.4484, "address": "Av. Alemania, Bavaro, Punta Cana 23301"},
        "dropoff_location": {"name": "Punta Cana Airport", "lat": 18.5670, "lng": -68.3634, "address": "Carretera Coral, Punta Cana 23000"},
        "available": True
    }
]

async def seed_data():
    # Seed admin
    admin_email = os.environ.get("ADMIN_EMAIL", "admin@damscarrental.com")
    admin_password = os.environ.get("ADMIN_PASSWORD", "Admin@123")
    existing = await db.users.find_one({"email": admin_email})
    if not existing:
        await db.users.insert_one({
            "email": admin_email,
            "password_hash": hash_password(admin_password),
            "name": "Admin",
            "role": "admin",
            "created_at": datetime.now(timezone.utc)
        })
        logger.info(f"Admin seeded: {admin_email}")
    elif not verify_password(admin_password, existing["password_hash"]):
        await db.users.update_one({"email": admin_email}, {"$set": {"password_hash": hash_password(admin_password)}})
        logger.info("Admin password updated")
    
    # Seed locations
    loc_count = await db.locations.count_documents({})
    if loc_count == 0:
        for loc in SEED_LOCATIONS:
            loc["created_at"] = datetime.now(timezone.utc)
            await db.locations.insert_one(loc)
        logger.info(f"Seeded {len(SEED_LOCATIONS)} locations")
    
    # Seed cars - drop old and reseed with new locations
    car_count = await db.cars.count_documents({})
    if car_count == 0:
        for car in SEED_CARS:
            car["created_at"] = datetime.now(timezone.utc)
            await db.cars.insert_one(car)
        logger.info(f"Seeded {len(SEED_CARS)} cars")
    
    # Create indexes
    await db.users.create_index("email", unique=True)
    await db.login_attempts.create_index("identifier")
    await db.cars.create_index("category")
    await db.bookings.create_index("user_id")
    await db.payment_transactions.create_index("session_id")
    await db.locations.create_index("city")
    await db.reviews.create_index("car_id")
    await db.reviews.create_index([("car_id", 1), ("user_id", 1)], unique=True)
    
    # Write test credentials
    creds_path = Path("/app/memory/test_credentials.md")
    creds_path.parent.mkdir(parents=True, exist_ok=True)
    creds_path.write_text(f"""# Test Credentials - Dams Car Rental

## Admin Account
- Email: {admin_email}
- Password: {admin_password}
- Role: admin

## Auth Endpoints
- POST /api/auth/register
- POST /api/auth/login
- GET /api/auth/me
- POST /api/auth/logout
- POST /api/auth/refresh
- POST /api/auth/google/session

## Location Endpoints
- GET /api/locations
- POST /api/locations (admin)
- PUT /api/locations/{{id}} (admin)
- DELETE /api/locations/{{id}} (admin)
""")

@app.on_event("startup")
async def startup():
    try:
        await run_in_threadpool(init_storage)
    except Exception as e:
        logger.warning(f"Object storage init failed (will retry on first upload): {e}")
    await seed_data()
    await migrate_legacy_admins_to_rbac()
    # Kick off background payment-reminder loop. It runs in-process and survives
    # for the lifetime of the worker. If the deployment has multiple workers
    # MongoDB-level idempotency (last_payment_reminder_at) prevents duplicates.
    import asyncio as _aio
    _aio.create_task(payment_reminder_loop())


async def migrate_legacy_admins_to_rbac():
    """One-time idempotent migration: any user with role='admin' that does NOT have
    an explicit `permissions` field gets promoted to a full Super Admin in the DB.

    Also tops up existing Super Admins (admin_role='super_admin') with any newly
    added permissions so that adding entries to `ALL_PERMISSIONS` doesn't require
    a manual data fix.
    """
    try:
        full_perms = list(ALL_PERMISSIONS.keys())
        # Step 1: migrate unmigrated legacy admins
        r1 = await db.users.update_many(
            {"role": "admin", "permissions": {"$exists": False}},
            {"$set": {"permissions": full_perms, "admin_role": "super_admin"}},
        )
        if r1.modified_count:
            logger.info(
                "RBAC migration: promoted %d legacy admin(s) to explicit Super Admin",
                r1.modified_count,
            )
        # Step 2: top-up existing super admins with any newly-added permissions
        # (only those whose current set is missing any of the full perm list).
        topped = 0
        async for su in db.users.find(
            {"role": "admin", "admin_role": "super_admin"},
            {"_id": 1, "permissions": 1, "email": 1},
        ):
            current = set(su.get("permissions") or [])
            missing = [p for p in full_perms if p not in current]
            if missing:
                await db.users.update_one(
                    {"_id": su["_id"]},
                    {"$set": {"permissions": full_perms}},
                )
                topped += 1
        if topped:
            logger.info(
                "RBAC migration: topped up %d super admin(s) with newly added permissions",
                topped,
            )
    except Exception as e:
        logger.warning(f"RBAC migration skipped due to error: {e}")

@app.on_event("shutdown")
async def shutdown():
    client.close()


# ==================== PAYMENT REMINDERS (unpaid cash bookings) ====================
# Default day-threshold; admin can override via /api/settings/payment-reminder-days.
PAYMENT_REMINDER_DEFAULT_DAYS = 2
# Don't re-spam the same customer more than once every N hours.
PAYMENT_REMINDER_COOLDOWN_HOURS = 24


async def get_payment_reminder_days() -> int:
    """Read admin-configured threshold (in days). Falls back to default."""
    try:
        s = await db.settings.find_one({"key": "payment_reminder_days"})
        if s and s.get("value") is not None:
            return max(0, int(s["value"]))
    except Exception:
        pass
    return PAYMENT_REMINDER_DEFAULT_DAYS


async def send_payment_reminders_once() -> dict:
    """Find unpaid bookings older than the configured threshold and email them.
    Returns a dict with `processed` / `sent` / `skipped` counts.
    """
    threshold_days = await get_payment_reminder_days()
    if threshold_days <= 0:
        return {"processed": 0, "sent": 0, "skipped": 0, "threshold_days": threshold_days, "disabled": True}
    now = datetime.now(timezone.utc)
    age_cutoff = now - timedelta(days=threshold_days)
    cooldown_cutoff = now - timedelta(hours=PAYMENT_REMINDER_COOLDOWN_HOURS)
    q = {
        "payment_status": {"$in": ["unpaid", "pending", None]},
        "status": {"$in": ["pending", "pending_payment", "confirmed"]},
        "created_at": {"$lt": age_cutoff},
        "$or": [
            {"last_payment_reminder_at": None},
            {"last_payment_reminder_at": {"$exists": False}},
            {"last_payment_reminder_at": {"$lt": cooldown_cutoff}},
        ],
    }
    sent = 0
    skipped = 0
    processed = 0
    try:
        cursor = db.bookings.find(q).limit(200)
        async for b in cursor:
            processed += 1
            email_to = b.get("user_email") or ""
            if not email_to:
                skipped += 1
                continue
            try:
                booking_id = str(b.get("_id"))
                short_id = booking_id[-8:].upper()
                car_name = b.get("car_name") or "your booking"
                pickup_date = b.get("pickup_date") or "—"
                pickup_loc = (b.get("pickup_location") or {}).get("name", "—")
                total = b.get("total_price") or 0
                age_days = (now - b["created_at"]).days if b.get("created_at") else "?"
                # Build email body
                title = "Friendly reminder · your booking is still unpaid"
                intro = (
                    f"Hi {b.get('user_name') or 'there'}, your booking <strong>#{short_id}</strong> for "
                    f"<strong>{car_name}</strong> at <strong>{pickup_loc}</strong> on <strong>{pickup_date}</strong> "
                    f"is still marked as unpaid (created {age_days} day(s) ago).<br><br>"
                    "Please complete payment so we can confirm your pickup. Cash bookings are paid at the counter "
                    "when you arrive — just make sure you show up on time and bring the agreed amount."
                )
                body_block = _booking_summary_block(serialize_booking({**b}))
                html = _email_template(title, intro, body_block)
                text = (
                    f"Reminder: your DAMS Rent a Car booking #{short_id} for {car_name} on {pickup_date} "
                    f"is still unpaid. Total: ${total}. Please complete payment to confirm pickup."
                )
                result = await send_email(email_to, f"Payment reminder · #{short_id}", html, text)
                if result.get("ok"):
                    sent += 1
                    await db.bookings.update_one(
                        {"_id": b["_id"]},
                        {"$set": {"last_payment_reminder_at": now}, "$inc": {"payment_reminder_count": 1}},
                    )
                else:
                    skipped += 1
            except Exception as inner:
                logger.warning(f"Payment reminder skip for {b.get('_id')}: {inner}")
                skipped += 1
    except Exception as e:
        logger.exception(f"send_payment_reminders_once failed: {e}")
    return {"processed": processed, "sent": sent, "skipped": skipped, "threshold_days": threshold_days, "checked_at": now.isoformat()}


async def payment_reminder_loop():
    """Background loop: runs every hour, sends payment reminders to eligible bookings."""
    import asyncio as _aio
    await _aio.sleep(60)  # initial delay so the app finishes startup
    while True:
        try:
            result = await send_payment_reminders_once()
            if result.get("sent"):
                logger.info(f"Payment-reminder cycle: {result}")
        except Exception as e:
            logger.exception(f"payment_reminder_loop iteration failed: {e}")
        await _aio.sleep(60 * 60)  # 1 hour


class PaymentReminderConfig(BaseModel):
    days: int

@api_router.get("/admin/payment-reminders/config")
async def admin_get_payment_reminders_config(request: Request):
    user = await require_permission(request, "settings.view")
    return {"days": await get_payment_reminder_days(), "cooldown_hours": PAYMENT_REMINDER_COOLDOWN_HOURS}

@api_router.put("/admin/payment-reminders/config")
async def admin_set_payment_reminders_config(cfg: PaymentReminderConfig, request: Request):
    user = await require_permission(request, "settings.manage")
    days = max(0, int(cfg.days))
    await db.settings.update_one({"key": "payment_reminder_days"}, {"$set": {"key": "payment_reminder_days", "value": days, "updated_at": datetime.now(timezone.utc)}}, upsert=True)
    return {"ok": True, "days": days, "note": "0 disables automatic reminders entirely."}

@api_router.post("/admin/payment-reminders/run-now")
async def admin_run_payment_reminders(request: Request):
    user = await require_permission(request, "settings.manage")
    return await send_payment_reminders_once()


# Include router

# ==================== PROMO CODE ENDPOINTS ====================
@api_router.get("/admin/promo-codes")
async def admin_list_promo_codes(request: Request):
    user = await require_permission(request, "promo.view")
    rows = await db.promo_codes.find({}).sort("created_at", -1).to_list(500)
    return [_serialize_promo(r) for r in rows]


@api_router.post("/admin/promo-codes")
async def admin_create_promo_code(body: PromoCodeCreate, request: Request):
    user = await require_permission(request, "promo.manage")
    code = (body.code or "").strip().upper()
    if not code or len(code) < 2:
        raise HTTPException(status_code=400, detail="Code must be at least 2 characters")
    if body.discount_type not in ("percent", "fixed"):
        raise HTTPException(status_code=400, detail="discount_type must be 'percent' or 'fixed'")
    if body.discount_value <= 0:
        raise HTTPException(status_code=400, detail="discount_value must be > 0")
    if body.discount_type == "percent" and body.discount_value > 100:
        raise HTTPException(status_code=400, detail="Percentage discount cannot exceed 100")
    if await db.promo_codes.find_one({"code": code}):
        raise HTTPException(status_code=400, detail="Promo code already exists")
    doc = {
        "code": code,
        "discount_type": body.discount_type,
        "discount_value": float(body.discount_value),
        "max_uses": int(body.max_uses or 0),
        "used_count": 0,
        "expires_at": body.expires_at,
        "min_amount": float(body.min_amount or 0),
        "active": bool(body.active),
        "created_at": datetime.now(timezone.utc),
    }
    res = await db.promo_codes.insert_one(doc)
    doc["_id"] = res.inserted_id
    return _serialize_promo(doc)


@api_router.put("/admin/promo-codes/{promo_id}")
async def admin_update_promo_code(promo_id: str, body: PromoCodeUpdate, request: Request):
    user = await require_permission(request, "promo.manage")
    if not ObjectId.is_valid(promo_id):
        raise HTTPException(status_code=400, detail="Invalid promo id")
    update_data: Dict = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    if "code" in update_data:
        update_data["code"] = update_data["code"].strip().upper()
    if "discount_type" in update_data and update_data["discount_type"] not in ("percent", "fixed"):
        raise HTTPException(status_code=400, detail="discount_type must be 'percent' or 'fixed'")
    if "discount_value" in update_data and update_data["discount_value"] <= 0:
        raise HTTPException(status_code=400, detail="discount_value must be > 0")
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")
    res = await db.promo_codes.update_one({"_id": ObjectId(promo_id)}, {"$set": update_data})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Promo code not found")
    p = await db.promo_codes.find_one({"_id": ObjectId(promo_id)})
    return _serialize_promo(p)


@api_router.delete("/admin/promo-codes/{promo_id}")
async def admin_delete_promo_code(promo_id: str, request: Request):
    user = await require_permission(request, "promo.manage")
    if not ObjectId.is_valid(promo_id):
        raise HTTPException(status_code=400, detail="Invalid promo id")
    res = await db.promo_codes.delete_one({"_id": ObjectId(promo_id)})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Promo code not found")
    return {"ok": True}


@api_router.post("/promo-codes/validate")
async def validate_promo_code(body: PromoValidateRequest, request: Request):
    """Validate a promo code against a given subtotal. Auth required."""
    await get_authenticated_user(request)
    code = (body.code or "").strip().upper()
    if not code:
        raise HTTPException(status_code=400, detail="Code is required")
    promo = await db.promo_codes.find_one({"code": code})
    if not promo:
        return {"valid": False, "message": "Invalid promo code", "discount": 0}
    is_valid, reason, discount = _validate_promo(promo, float(body.subtotal or 0))
    return {
        "valid": is_valid,
        "code": promo.get("code"),
        "discount_type": promo.get("discount_type"),
        "discount_value": promo.get("discount_value"),
        "discount": discount,
        "message": reason if not is_valid else "Promo applied",
    }

# ==================== PUBLIC LEGAL HTML PAGES ====================
# Public HTML pages for /api/legal/terms and /api/legal/privacy so that
# the customer-facing marketing website (damsrentacar.com) can link the
# footer "Terms" / "Privacy" links to a publicly hosted, mobile-responsive,
# branded page. The Terms text is the live `rental_terms` setting (the same
# one the admin manages in the Admin Panel → 📜 Terms tab). The Privacy text
# is stored in /app/backend/legal/privacy.txt.
_PRIVACY_TXT_PATH = _Path(__file__).parent / "legal" / "privacy.txt"
PRIVACY_UPDATED_AT = "May 21st, 2026"

def _legal_layout(title: str, subtitle: str, body_html: str, accent: str = "#FF3B30") -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=5" />
<title>{title} · DAMS Rent a Car</title>
<meta name="robots" content="index, follow" />
<meta name="description" content="{title} for DAMS Rent a Car. Read our policies before booking your next rental." />
<meta property="og:title" content="{title} · DAMS Rent a Car" />
<meta property="og:type" content="article" />
<style>
  :root {{ --accent: {accent}; --ink: #0a0a0a; --muted: #555; --bg: #fafafa; --card: #ffffff; --border: #e5e5e5; }}
  * {{ box-sizing: border-box; }}
  html, body {{ margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; color: var(--ink); background: var(--bg); -webkit-font-smoothing: antialiased; }}
  a {{ color: #007AFF; text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  header {{ background: #0a0a0a; color: #fff; padding: 20px 24px; }}
  header .wrap {{ max-width: 920px; margin: 0 auto; display: flex; align-items: center; gap: 14px; }}
  header img.logo {{ height: 56px; width: auto; max-width: 240px; object-fit: contain; display: block; }}
  main {{ max-width: 920px; margin: 0 auto; padding: 32px 24px 64px; }}
  .titlewrap {{ margin-bottom: 24px; }}
  .titlewrap h2 {{ font-size: 32px; font-weight: 900; margin: 0 0 6px; line-height: 1.15; letter-spacing: -0.5px; }}
  .titlewrap p {{ font-size: 14px; color: var(--muted); margin: 0; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 18px; padding: 28px 32px; box-shadow: 0 1px 4px rgba(0,0,0,0.03); }}
  .card pre {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; font-size: 14.5px; color: #1a1a1a; line-height: 1.7; white-space: pre-wrap; word-wrap: break-word; margin: 0; }}
  .notice {{ display: flex; align-items: flex-start; gap: 10px; background: #f0f8ff; border: 1px solid #cfe3ff; border-radius: 12px; padding: 12px 14px; margin: 0 0 22px; color: #0a5dff; font-size: 13px; font-weight: 600; }}
  .notice.privacy {{ background: #e6f9ed; border-color: #bce7c8; color: #0a5d2b; }}
  .notice strong {{ font-weight: 800; }}
  .crumbs {{ font-size: 12px; color: var(--muted); margin: 0 0 10px; text-transform: uppercase; letter-spacing: 1.2px; font-weight: 700; }}
  footer {{ max-width: 920px; margin: 0 auto; padding: 24px; color: var(--muted); font-size: 12px; text-align: center; }}
  footer a {{ color: var(--accent); font-weight: 700; }}
  @media (max-width: 640px) {{
    .titlewrap h2 {{ font-size: 26px; }}
    .card {{ padding: 20px 18px; border-radius: 14px; }}
    .card pre {{ font-size: 13.5px; line-height: 1.65; }}
    header {{ padding: 14px 18px; }}
    main {{ padding: 24px 16px 48px; }}
  }}
</style>
</head>
<body>
<header>
  <div class="wrap">
    <img class="logo" src="/api/assets/logo.png" alt="DAMS Rent a Car" />
  </div>
</header>
<main>
  <div class="crumbs">Legal · {title}</div>
  <div class="titlewrap">
    <h2>{title}</h2>
    <p>{subtitle}</p>
  </div>
  {body_html}
</main>
<footer>
  © 2026 DAMS Car Rental · <a href="mailto:info@damsrentacar.com">info@damsrentacar.com</a> · <a href="/api/legal/terms">Terms</a> · <a href="/api/legal/privacy">Privacy</a>
</footer>
</body>
</html>"""


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@app.get("/api/legal/terms", response_class=HTMLResponse)
async def legal_terms_html():
    """Public, branded HTML rendering of the rental Terms & Conditions for the customer-facing website footer link."""
    setting = await db.settings.find_one({"key": "rental_terms"})
    terms = (setting or {}).get("value") or DEFAULT_RENTAL_TERMS
    body = f"""
      <div class="notice"><span>📜</span><div>These are the rental Terms &amp; Conditions you accept when booking with DAMS Rent a Car. By using our service, you agree to these terms.</div></div>
      <div class="card"><pre>{_esc(terms)}</pre></div>
    """
    html = _legal_layout("Terms & Conditions", "The rental agreement applicable to all bookings.", body)
    return HTMLResponse(content=html, headers={"Cache-Control": "public, max-age=300"})


@app.get("/api/legal/privacy", response_class=HTMLResponse)
async def legal_privacy_html():
    """Public, branded HTML rendering of the Privacy Policy for the customer-facing website footer link."""
    # First check admin-customised version in db.settings; fall back to bundled default.
    setting = await db.settings.find_one({"key": "privacy_policy"})
    privacy_text = (setting or {}).get("value")
    if not privacy_text:
        try:
            privacy_text = _PRIVACY_TXT_PATH.read_text(encoding="utf-8")
        except Exception as e:
            logger.exception(f"Could not read privacy.txt: {e}")
            privacy_text = "Privacy policy not available. Please contact info@damsrentacar.com."
    body = f"""
      <div class="notice privacy"><span>🔒</span><div><strong>Your privacy matters to us.</strong> &nbsp;Last updated: {PRIVACY_UPDATED_AT}</div></div>
      <div class="card"><pre>{_esc(privacy_text)}</pre></div>
    """
    html = _legal_layout("Privacy Policy", "How we collect, use, and protect your data.", body, accent="#34c759")
    return HTMLResponse(content=html, headers={"Cache-Control": "public, max-age=300"})


# ==================== DRIVER'S LICENSE PHOTOS (Emergent Object Storage) ====================
import requests as _requests
from starlette.concurrency import run_in_threadpool

STORAGE_BASE = (os.environ.get("INTEGRATION_PROXY_URL") or "").strip() or "https://integrations.emergentagent.com"
STORAGE_URL = STORAGE_BASE.rstrip("/") + "/objstore/api/v1/storage"
STORAGE_APP_NAME = "dams-car-rental"
_storage_key = None
LICENSE_SIDES = ("front", "back")
LICENSE_MAX_BYTES = 10 * 1024 * 1024
LICENSE_TYPES = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/webp": "webp", "image/heic": "heic", "image/heif": "heif"}


def init_storage():
    global _storage_key
    if _storage_key:
        return _storage_key
    resp = _requests.post(f"{STORAGE_URL}/init", json={"emergent_key": os.environ.get("EMERGENT_LLM_KEY")}, timeout=30)
    resp.raise_for_status()
    _storage_key = resp.json()["storage_key"]
    return _storage_key


def _storage_call(method: str, path: str, **kw):
    global _storage_key
    for attempt in range(2):
        key = init_storage()
        headers = {"X-Storage-Key": key, **kw.pop("headers", {})}
        resp = _requests.request(method, f"{STORAGE_URL}/objects/{path}", headers=headers, timeout=120, **kw)
        if resp.status_code == 503 and attempt == 0:
            _storage_key = None  # stale key -> re-init once
            continue
        return resp
    return resp


def has_license_photos(user: dict) -> bool:
    lp = user.get("license_photos") or {}
    return all((lp.get(s) or {}).get("path") for s in LICENSE_SIDES)


async def _user_from_header_or_query(request: Request, token: Optional[str]) -> dict:
    if token and not request.headers.get("Authorization"):
        scope = dict(request.scope)
        scope["headers"] = [(b"authorization", f"Bearer {token}".encode())]
        return await get_authenticated_user(Request(scope))
    return await get_authenticated_user(request)


def _user_query(user: dict) -> dict:
    uid = str(user.get("_id") or user.get("id") or user.get("user_id") or "")
    return {"_id": ObjectId(uid)} if ObjectId.is_valid(uid) else {"email": user.get("email")}


@api_router.post("/users/me/license-photo/{side}")
async def upload_license_photo(side: str, request: Request, file: UploadFile = File(...)):
    user = await get_authenticated_user(request)
    if side not in LICENSE_SIDES:
        raise HTTPException(status_code=400, detail="Side must be 'front' or 'back'.")
    ctype = (file.content_type or "").lower()
    if ctype not in LICENSE_TYPES:
        raise HTTPException(status_code=400, detail="Please upload a photo (JPG, PNG, WEBP or HEIC).")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="The photo is empty.")
    if len(data) > LICENSE_MAX_BYTES:
        raise HTTPException(status_code=400, detail="Photo is too large (max 10 MB).")
    head = data[:16]
    is_image = (head.startswith(b"\xff\xd8\xff") or head.startswith(b"\x89PNG")
                or (head[:4] == b"RIFF" and head[8:12] == b"WEBP") or head[4:8] == b"ftyp")
    if not is_image:
        raise HTTPException(status_code=400, detail="Please upload a photo (JPG, PNG, WEBP or HEIC).")
    uid = str(user.get("_id") or user.get("id") or user.get("user_id") or "anon")
    path = f"{STORAGE_APP_NAME}/licenses/{uid}/{side}-{uuid.uuid4().hex}.{LICENSE_TYPES[ctype]}"
    try:
        resp = await run_in_threadpool(_storage_call, "PUT", path, data=data, headers={"Content-Type": ctype})
    except Exception as e:
        logger.error(f"License upload failed: {e}")
        raise HTTPException(status_code=503, detail="Upload service unavailable. Please try again.")
    if resp.status_code == 402:
        raise HTTPException(status_code=503, detail="Uploads are temporarily unavailable. Please try again later.")
    if resp.status_code >= 400:
        logger.error(f"License upload storage error {resp.status_code}: {resp.text[:200]}")
        raise HTTPException(status_code=503, detail="Upload failed. Please try again.")
    stored_path = resp.json().get("path", path)
    now = datetime.now(timezone.utc)
    await db.users.update_one(_user_query(user), {"$set": {
        f"license_photos.{side}": {"path": stored_path, "content_type": ctype, "size": len(data), "uploaded_at": now},
    }})
    return {"side": side, "uploaded_at": now.isoformat()}


@api_router.get("/users/{user_id}/license-photo/{side}")
async def get_license_photo(user_id: str, side: str, request: Request, token: Optional[str] = None):
    user = await _user_from_header_or_query(request, token)
    if side not in LICENSE_SIDES:
        raise HTTPException(status_code=404, detail="Not found")
    if user_id == "me":
        owner = await db.users.find_one(_user_query(user))
    else:
        is_self = user_id == str(user.get("_id") or user.get("id") or "")
        if not is_self and not (user.get("role") == "admin" and (has_permission(user, "customers.view") or has_permission(user, "bookings.view"))):
            raise HTTPException(status_code=404, detail="Not found")
        owner = await db.users.find_one({"_id": ObjectId(user_id)}) if ObjectId.is_valid(user_id) else None
    entry = ((owner or {}).get("license_photos") or {}).get(side) or {}
    if not entry.get("path"):
        raise HTTPException(status_code=404, detail="No photo uploaded")
    try:
        resp = await run_in_threadpool(_storage_call, "GET", entry["path"])
    except Exception as e:
        logger.error(f"License fetch failed: {e}")
        raise HTTPException(status_code=503, detail="Could not load photo")
    if resp.status_code >= 400:
        raise HTTPException(status_code=503, detail="Could not load photo")
    return Response(content=resp.content, media_type=entry.get("content_type") or "image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600"})


app.include_router(api_router)


# ==================== ADMIN: CUSTOMERS ====================
# These are registered directly on `app` so they sit after include_router.

@app.get("/api/admin/customers")
async def admin_list_customers(request: Request, q: Optional[str] = None, role: Optional[str] = None, page: int = 1, limit: int = 50):
    """List all registered customers/users for the admin panel.
    Supports search by name/email/phone (case-insensitive), optional role filter, and pagination."""
    user = await require_permission(request, "customers.view")

    page = max(1, int(page or 1))
    limit = max(1, min(200, int(limit or 50)))
    skip = (page - 1) * limit

    query: Dict[str, Any] = {}
    if role and role in ("user", "admin"):
        query["role"] = role
    if q and q.strip():
        rx = {"$regex": q.strip(), "$options": "i"}
        query["$or"] = [{"name": rx}, {"email": rx}, {"phone": rx}]

    total = await db.users.count_documents(query)
    cursor = db.users.find(query).sort("created_at", -1).skip(skip).limit(limit)
    users_list = await cursor.to_list(length=limit)

    # Batch fetch booking counts for the returned users for performance.
    user_ids = [str(u.get("_id")) for u in users_list]
    counts_pipeline = [
        {"$match": {"user_id": {"$in": user_ids}}},
        {"$group": {"_id": "$user_id", "count": {"$sum": 1}, "total_spent": {"$sum": {"$ifNull": ["$total_price", 0]}}}},
    ]
    counts_map: Dict[str, Dict[str, Any]] = {}
    async for row in db.bookings.aggregate(counts_pipeline):
        counts_map[row["_id"]] = {"count": row.get("count", 0), "total_spent": row.get("total_spent", 0)}

    items = []
    for u in users_list:
        uid = str(u.get("_id"))
        stats = counts_map.get(uid, {"count": 0, "total_spent": 0})
        created_at = u.get("created_at")
        terms_at = u.get("terms_accepted_at")
        items.append({
            "id": uid,
            "name": u.get("name") or "",
            "email": u.get("email") or "",
            "phone": u.get("phone") or "",
            "national_id": u.get("national_id") or "",
            "drivers_license": u.get("drivers_license") or "",
            "role": u.get("role") or "user",
            "created_at": created_at.isoformat() if isinstance(created_at, datetime) else None,
            "terms_accepted_at": terms_at.isoformat() if isinstance(terms_at, datetime) else None,
            "bookings_count": stats["count"],
            "total_spent": round(float(stats.get("total_spent") or 0), 2),
        })
    return {"items": items, "total": total, "page": page, "limit": limit, "pages": (total + limit - 1) // limit}


@app.get("/api/admin/customers/{customer_id}")
async def admin_customer_detail(customer_id: str, request: Request):
    """Full profile + booking history of a single customer."""
    user = await require_permission(request, "customers.view")
    try:
        oid = ObjectId(customer_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid customer id")
    u = await db.users.find_one({"_id": oid})
    if not u:
        raise HTTPException(status_code=404, detail="Customer not found")

    bookings_cursor = db.bookings.find({"user_id": str(u.get("_id"))}).sort("created_at", -1).limit(100)
    bookings_raw = await bookings_cursor.to_list(100)

    # Batch-fetch all referenced cars in a single query (was N+1).
    # Collect valid ObjectIds and build a lookup map; skip invalid/missing car_ids.
    car_oids = []
    for b in bookings_raw:
        cid = b.get("car_id")
        if not cid:
            continue
        try:
            car_oids.append(ObjectId(cid))
        except Exception:
            continue
    cars_map = {}
    if car_oids:
        proj = {"_id": 1, "name": 1, "brand": 1}
        async for c in db.cars.find({"_id": {"$in": car_oids}}, proj):
            cars_map[str(c["_id"])] = c

    bookings_list = []
    total_spent = 0.0
    for b in bookings_raw:
        car = cars_map.get(str(b.get("car_id"))) if b.get("car_id") else None
        created = b.get("created_at")
        pickup = b.get("pickup_date")
        dropoff = b.get("dropoff_date")
        bookings_list.append({
            "id": str(b.get("_id")),
            "car_name": (car.get("name") if car else None) or "(deleted car)",
            "car_brand": (car.get("brand") if car else None) or "",
            "pickup_date": pickup.isoformat() if isinstance(pickup, datetime) else pickup,
            "dropoff_date": dropoff.isoformat() if isinstance(dropoff, datetime) else dropoff,
            "status": b.get("status") or "pending",
            "payment_status": b.get("payment_status") or "unpaid",
            "payment_method": b.get("payment_method") or "",
            "total_price": float(b.get("total_price") or 0),
            "created_at": created.isoformat() if isinstance(created, datetime) else None,
        })
        total_spent += float(b.get("total_price") or 0)

    created_at = u.get("created_at")
    terms_at = u.get("terms_accepted_at")
    pwd_at = u.get("password_updated_at")
    return {
        "id": str(u.get("_id")),
        "name": u.get("name") or "",
        "email": u.get("email") or "",
        "phone": u.get("phone") or "",
        "drivers_license": u.get("drivers_license") or "",
        "license_photo_sides": [s for s in ("front", "back") if ((u.get("license_photos") or {}).get(s) or {}).get("path")],
        "role": u.get("role") or "user",
        "created_at": created_at.isoformat() if isinstance(created_at, datetime) else None,
        "terms_accepted_at": terms_at.isoformat() if isinstance(terms_at, datetime) else None,
        "password_updated_at": pwd_at.isoformat() if isinstance(pwd_at, datetime) else None,
        "bookings": bookings_list,
        "bookings_count": len(bookings_list),
        "total_spent": round(total_spent, 2),
    }


class AdminResetCustomerPasswordRequest(BaseModel):
    new_password: str


@app.post("/api/admin/customers/{customer_id}/reset-password")
async def admin_reset_customer_password(customer_id: str, body: AdminResetCustomerPasswordRequest, request: Request):
    """Admin sets a new password for a customer directly (no current-password needed).

    Notes:
      - Admin-only (401/403).
      - Cannot be used to change the admin's OWN password — admin must use POST /api/auth/change-password.
      - New password must be at least 8 characters.
      - Updates password_hash + password_updated_at on the customer document.
      - Logs the action for audit purposes.
      - Clears any pending password-reset codes and recent login_attempts for the user.
    """
    user = await require_permission(request, "customers.reset_password")

    new_password = (body.new_password or "").strip()
    if not new_password or len(new_password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters.")

    try:
        oid = ObjectId(customer_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid customer id")

    target = await db.users.find_one({"_id": oid})
    if not target:
        raise HTTPException(status_code=404, detail="Customer not found")

    # Safety: don't allow admin to change their own password via this endpoint
    # (which would bypass the current-password check on /auth/change-password).
    admin_id = str(user.get("_id") or user.get("id") or "")
    if admin_id == str(target.get("_id")):
        raise HTTPException(
            status_code=400,
            detail="Use POST /api/auth/change-password to update your own password.",
        )

    now = datetime.now(timezone.utc)
    await db.users.update_one(
        {"_id": oid},
        {"$set": {"password_hash": hash_password(new_password), "password_updated_at": now}},
    )
    # Best-effort cleanup of any in-flight reset attempts / login lockouts.
    try:
        await db.password_resets.delete_many({"email": target.get("email")})
    except Exception:
        pass
    try:
        await db.login_attempts.delete_many({"email": target.get("email")})
    except Exception:
        pass

    logger.info(
        f"Admin {user.get('email')} reset password for customer {target.get('email')} (id={customer_id})."
    )
    return {
        "ok": True,
        "customer_id": customer_id,
        "email": target.get("email"),
        "name": target.get("name"),
        "password_updated_at": now.isoformat(),
    }


# Serve admin panel HTML
ADMIN_HTML = _Path(__file__).parent / "admin_panel.html"

# Brand logo file (used by PDF receipts, public legal pages, etc.)
LOGO_PATH = _Path(__file__).parent.parent / "frontend" / "assets" / "images" / "dams-logo.png"

@app.get("/api/admin-panel", response_class=HTMLResponse)
async def serve_admin_panel():
    if ADMIN_HTML.exists():
        # No-cache so admins always get the latest version after a hot-reload.
        return HTMLResponse(
            content=ADMIN_HTML.read_text(),
            status_code=200,
            headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0", "Pragma": "no-cache", "Expires": "0"},
        )
    return HTMLResponse(content="<h1>Admin panel not found</h1>", status_code=404)


@app.get("/api/assets/logo.png")
async def serve_brand_logo():
    """Public endpoint that serves the DAMS Rent A Car brand logo.
    Cached for 1 day. Returned as image/png with the original bytes.
    """
    from fastapi.responses import Response as _FResp
    if LOGO_PATH.exists():
        return _FResp(
            content=LOGO_PATH.read_bytes(),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    raise HTTPException(status_code=404, detail="Logo not found")

# Serve uploaded images
app.mount("/api/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")


# ============================================================
# RBAC ENDPOINTS — Admin user management (Super Admin only)
# ============================================================

@app.get("/api/admin/me")
async def admin_me(request: Request):
    """Return the currently authenticated admin's profile + effective permissions.
    Used by the admin panel to hide/show menu items.
    """
    user = await require_admin(request)
    perms = sorted(get_user_permissions(user))
    return {
        "id": str(user.get("_id")),
        "email": user.get("email"),
        "name": user.get("name"),
        "admin_role": user.get("admin_role") or ("super_admin" if "admins.manage" in perms else "custom"),
        "permissions": perms,
        "is_super_admin": "admins.manage" in perms,
    }


@app.get("/api/admin/permissions")
async def list_permissions(request: Request):
    """Return all available permissions and preset roles (for the UI form)."""
    await require_super_admin(request)
    return {
        "permissions": [{"key": k, "description": v} for k, v in ALL_PERMISSIONS.items()],
        "roles": [
            {"key": k, "name": v["name"], "description": v["description"], "permissions": v["permissions"]}
            for k, v in PRESET_ROLES.items()
        ],
    }


@app.get("/api/admin/admins")
async def list_admins(request: Request):
    """List all admin users with their role + permissions."""
    await require_super_admin(request)
    rows = []
    async for u in db.users.find({"role": "admin"}).sort("created_at", 1):
        perms = list(get_user_permissions(u))
        rows.append({
            "id": str(u.get("_id")),
            "email": u.get("email"),
            "name": u.get("name"),
            "phone": u.get("phone"),
            "admin_role": u.get("admin_role") or "super_admin",
            "permissions": perms,
            "permission_count": len(perms),
            "is_super_admin": "admins.manage" in perms,
            "created_at": u.get("created_at").isoformat() if isinstance(u.get("created_at"), datetime) else None,
            "last_login_at": u.get("last_login_at").isoformat() if isinstance(u.get("last_login_at"), datetime) else None,
        })
    return rows


class CreateAdminRequest(BaseModel):
    email: str
    name: str
    password: str
    phone: Optional[str] = None
    admin_role: Optional[str] = "manager"          # preset role key
    permissions: Optional[List[str]] = None        # if provided, overrides preset


@app.post("/api/admin/admins")
async def create_admin(payload: CreateAdminRequest, request: Request):
    """Create a new admin user.
    - If `permissions` is set, it's the source of truth.
    - Otherwise the preset role's permissions are applied.
    """
    actor = await require_super_admin(request)

    email = (payload.email or "").strip().lower()
    name = (payload.name or "").strip()
    password = payload.password or ""
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Valid email is required")
    if len(name) < 2:
        raise HTTPException(status_code=400, detail="Name must be at least 2 characters")
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")

    existing = await db.users.find_one({"email": email})
    if existing:
        raise HTTPException(status_code=400, detail="A user with this email already exists")

    role_key = payload.admin_role or "manager"
    if role_key not in PRESET_ROLES and role_key != "custom":
        raise HTTPException(status_code=400, detail=f"Unknown admin_role '{role_key}'")

    if payload.permissions is not None:
        perms = [p for p in payload.permissions if p in ALL_PERMISSIONS]
        effective_role = "custom"
    else:
        perms = list(PRESET_ROLES[role_key]["permissions"])
        effective_role = role_key

    hashed = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    doc = {
        "email": email,
        "name": name,
        "phone": payload.phone or "",
        "password_hash": hashed,
        "role": "admin",
        "admin_role": effective_role,
        "permissions": perms,
        "created_at": datetime.now(timezone.utc),
        "created_by": str(actor.get("_id") or ""),
        "terms_accepted": True,
        "terms_accepted_at": datetime.now(timezone.utc),
    }
    result = await db.users.insert_one(doc)
    new_id = str(result.inserted_id)
    await log_admin_action(
        actor, "admin.create", new_id,
        {"email": email, "admin_role": effective_role, "permissions_count": len(perms)},
        request,
    )
    return {"id": new_id, "email": email, "name": name, "admin_role": effective_role, "permissions": perms}


class UpdateAdminRequest(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None
    admin_role: Optional[str] = None
    permissions: Optional[List[str]] = None
    new_password: Optional[str] = None


@app.put("/api/admin/admins/{admin_id}")
async def update_admin(admin_id: str, payload: UpdateAdminRequest, request: Request):
    """Update an admin's role/permissions/password.
    Safety: a super admin can't strip their own `admins.manage` permission
    (would lock everyone out if they're the last super admin).
    """
    actor = await require_super_admin(request)
    try:
        oid = ObjectId(admin_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid admin id")

    target = await db.users.find_one({"_id": oid})
    if not target or target.get("role") != "admin":
        raise HTTPException(status_code=404, detail="Admin not found")

    updates: dict = {}
    if payload.name is not None and payload.name.strip():
        updates["name"] = payload.name.strip()
    if payload.phone is not None:
        updates["phone"] = payload.phone.strip()
    if payload.new_password:
        if len(payload.new_password) < 8:
            raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
        updates["password_hash"] = bcrypt.hashpw(
            payload.new_password.encode("utf-8"), bcrypt.gensalt()
        ).decode("utf-8")
        updates["password_updated_at"] = datetime.now(timezone.utc)

    # Resolve permissions
    new_perms = None
    if payload.permissions is not None:
        new_perms = [p for p in payload.permissions if p in ALL_PERMISSIONS]
        updates["admin_role"] = "custom"
    elif payload.admin_role is not None:
        if payload.admin_role not in PRESET_ROLES:
            raise HTTPException(status_code=400, detail=f"Unknown admin_role '{payload.admin_role}'")
        new_perms = list(PRESET_ROLES[payload.admin_role]["permissions"])
        updates["admin_role"] = payload.admin_role

    if new_perms is not None:
        # Self-demotion guard
        if str(target.get("_id")) == str(actor.get("_id")) and "admins.manage" not in new_perms:
            raise HTTPException(
                status_code=400,
                detail="You cannot remove your own 'admins.manage' permission. Ask another Super Admin to do it.",
            )
        # Last-super-admin guard
        if "admins.manage" not in new_perms:
            other_super = await db.users.count_documents({
                "role": "admin",
                "_id": {"$ne": oid},
                "permissions": "admins.manage",
            })
            if other_super == 0:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot demote the last Super Admin — promote someone else first.",
                )
        updates["permissions"] = new_perms

    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")

    await db.users.update_one({"_id": oid}, {"$set": updates})
    await log_admin_action(
        actor, "admin.update", admin_id,
        {"fields": sorted(updates.keys()), "admin_role": updates.get("admin_role")},
        request,
    )
    return {"ok": True, "updated_fields": sorted(updates.keys())}


@app.delete("/api/admin/admins/{admin_id}")
async def revoke_admin(admin_id: str, request: Request):
    """Revoke admin privileges by downgrading to role='user'.
    Does NOT delete the underlying user account.
    """
    actor = await require_super_admin(request)
    try:
        oid = ObjectId(admin_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid admin id")
    if str(oid) == str(actor.get("_id")):
        raise HTTPException(status_code=400, detail="You cannot revoke yourself")

    target = await db.users.find_one({"_id": oid})
    if not target or target.get("role") != "admin":
        raise HTTPException(status_code=404, detail="Admin not found")

    # Last-super-admin guard
    if "admins.manage" in get_user_permissions(target):
        other_super = await db.users.count_documents({
            "role": "admin",
            "_id": {"$ne": oid},
            "permissions": "admins.manage",
        })
        if other_super == 0:
            raise HTTPException(status_code=400, detail="Cannot revoke the last Super Admin.")

    await db.users.update_one(
        {"_id": oid},
        {"$set": {"role": "user"}, "$unset": {"permissions": "", "admin_role": ""}},
    )
    await log_admin_action(
        actor, "admin.revoke", admin_id,
        {"email": target.get("email"), "name": target.get("name")},
        request,
    )
    return {"ok": True, "message": f"{target.get('email')} no longer has admin access"}


@app.get("/api/admin/audit-log")
async def list_audit_log(request: Request, limit: int = 100, action: Optional[str] = None):
    """Return recent audit log entries (most recent first). Requires audit.view."""
    user = await require_admin(request)
    if not has_permission(user, "audit.view"):
        raise HTTPException(status_code=403, detail="Missing permission: audit.view")

    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = 100

    q: dict = {}
    if action:
        q["action"] = action

    rows = []
    async for row in db.audit_log.find(q).sort("created_at", -1).limit(limit):
        rows.append({
            "id": str(row.get("_id")),
            "actor_id": row.get("actor_id"),
            "actor_email": row.get("actor_email"),
            "actor_name": row.get("actor_name"),
            "action": row.get("action"),
            "target": row.get("target"),
            "meta": row.get("meta") or {},
            "ip": row.get("ip"),
            "created_at": row.get("created_at").isoformat() if isinstance(row.get("created_at"), datetime) else None,
        })
    return rows
# ============================================================

app.add_middleware(
    CORSMiddleware,
    # Explicit origins are required when allow_credentials=True (the CORS spec
    # forbids wildcard "*" with credentials). We allow:
    #   - the customer marketing website damsrentacar.com (+ www) so it can do
    #     full booking flow with cookies/JWT.
    #   - the Expo packager preview URL and the production deploy host.
    # Anything else (third-party tools, dev tunnels, etc.) is matched by the
    # regex below so the Expo Go QR-code session and any Emergent preview URL
    # work out-of-the-box.
    allow_origins=[
        "https://damsrentacar.com",
        "https://www.damsrentacar.com",
        "https://rental-routes.emergent.host",
        "https://rental-routes.preview.emergentagent.com",
        "http://localhost:3000",
        "http://localhost:19006",
        "http://localhost:8081",
    ],
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|[\w-]+\.preview\.emergentagent\.com|[\w-]+\.emergent\.host|[\w-]+\.exp\.direct|[\w-]+\.expo\.dev|[\w-]+\.damsrentacar\.com):?\d*$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
