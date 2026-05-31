# Dams Rent A Car — App Review Walkthrough

**Submission for:** Apple App Review Team
**App:** Dams Rent A Car (`com.damsrentacar.app`)
**Build:** 1.3.0 (25)
**Reviewer demo account:**
- Email: `reviewer@damscarrental.com`
- Password: `ReviewApp2026!`

This walkthrough demonstrates how the app addresses each of the issues raised in your May 29, 2026 review (Submission ID: `c93fe490-a2c9-4b44-8bcb-c6a3eced0c33`). Screenshots were captured at iPhone dimensions (390 × 844).

---

## ✅ Guideline 4.8 — Login Services

**Status:** No third-party login service is offered. The app uses email + password authentication only. Apple Sign-In and Google Sign-In have been intentionally removed in this build, so guideline 4.8 no longer applies. We may re-introduce them in a future submission once Sign in with Apple is fully provisioned.

---

## ✅ Guideline 5.1.1(v) — Force-Login for Browsing

**Status:** FIXED. Users can now browse all non-account features (vehicles, locations, prices, map directions) without registering.

### Step 1 — Launch the app → land on the guest home

The app opens directly to the car catalogue. **No login is required.** A "Welcome to Dams Rent A Car" greeting appears at the top with a prominent red **Sign In** button — sign-in is offered, never forced.

![Step 1 — Guest Home](./01_guest_home.jpeg)

---

### Step 2 — Tap any car → see car details

The full car detail page (images, specs, pricing, locations, features, reviews) is available to **unauthenticated** users.

![Step 2 — Car Detail](./02_car_detail.jpeg)

---

### Step 3 — Tap "Book Now" → see the sign-in prompt

Only when the user attempts to **reserve** a vehicle does the app prompt for sign-in. The prompt explicitly states: *"Browsing is free — you only need an account when you reserve a vehicle."*

![Step 3 — Sign-In prompt](./03_book_now_signin_prompt.jpeg)

The user can choose **Cancel** to keep browsing or **Sign In** to continue with the reservation.

---

## ✅ Guideline 5.1.1(v) — Account Deletion

**Status:** FIXED. Account deletion is now in a highly-visible **DANGER ZONE** card at the bottom of the Profile screen, with a prominent red button.

### Step 4a — Sign-in screen

After tapping "Sign In" in Step 3, the user is taken to the sign-in screen.

![Step 4a — Login Screen](./04a_login_screen.jpeg)

Tap the **Browse Vehicles** button at the bottom to return to guest browsing at any time.

---

### Step 4b — Signed in → return to home

After signing in with the reviewer demo account, the home screen now greets the user by name (*"Welcome, Apple Reviewer"*) and the **Sign In** pill is replaced with the user's profile avatar.

![Step 4b — Signed-in Home](./04b_home_signed_in.jpeg)

---

### Step 5a — Open Profile tab

The Profile screen shows the user's name, email, language toggle, My Bookings, Legal links, etc.

![Step 5a — Profile Top](./05a_profile_top.jpeg)

---

### Step 5b — Scroll to bottom → see the DANGER ZONE

Scrolling reveals the **Logout** button followed by a clearly-labeled **DANGER ZONE** card containing the **Delete Account** action.

![Step 5b — Danger Zone](./05b_danger_zone.jpeg)

---

### Step 6 — Tap "Delete Account" → confirmation modal

Tapping **Delete Account** opens a confirmation modal that:

- Shows a warning icon
- Lists exactly **what happens** when the account is deleted (profile removed, bookings anonymized for legal/accounting, immediate sign-out)
- Requires the user to **enter their password**
- Requires the user to **type DELETE** as confirmation
- Offers a **Keep My Account** safety button next to **Permanently Delete**

![Step 6 — Delete Account Modal](./06_delete_account_modal.jpeg)

Tapping **Permanently Delete** issues a `DELETE /api/auth/account` call which:
1. Removes the user record from our database
2. Anonymizes their past bookings (PII scrubbed; transaction history retained for legal/accounting only)
3. Signs them out and returns them to the public home screen

The full flow takes **less than 10 seconds** and requires no email, phone call, or web visit.

---

## Summary

| Apple Guideline | Status |
| --- | --- |
| **4.8** — Login services | ✅ N/A — no third-party login is offered (email/password only) |
| **5.1.1(v)** — Force-login | ✅ Fixed — guest browsing implemented |
| **5.1.1(v)** — Account deletion | ✅ Fixed — DANGER ZONE on Profile, in-app flow, no website/phone required |

We will follow up with a screen recording captured on a physical device. The screenshots above were rendered from the same React Native code base that runs in TestFlight, at iPhone dimensions, on a fresh guest session.

Thank you for reviewing.
