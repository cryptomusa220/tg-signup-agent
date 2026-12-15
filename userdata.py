"""Profile details (name, date of birth...) and the placeholders derived from them."""
import re

MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]

ALIASES = {
    "date_of_birth": "dob", "birthday": "dob", "birthdate": "dob", "birth_date": "dob", "dateofbirth": "dob",
    "firstname": "first_name", "given_name": "first_name", "fname": "first_name",
    "lastname": "last_name", "surname": "last_name", "family_name": "last_name", "lname": "last_name",
    "full_name": "name", "fullname": "name",
    "pass": "password", "passwd": "password",
    "verification_code": "code", "security_code": "code", "email_code": "code",
    "mobile": "phone", "phone_number": "phone",
    "id_card": "id_photo", "id_image": "id_photo", "photo": "id_photo",
    "id_front": "id_photo", "id_back": "id_photo", "front_photo": "id_photo", "back_photo": "id_photo",
    "card": "card_number", "card_no": "card_number", "cardnumber": "card_number",
    "credit_card": "card_number", "credit_card_number": "card_number", "cc": "card_number", "cc_number": "card_number",
    "expiry": "card_expiry", "exp": "card_expiry", "expiration": "card_expiry", "expiration_date": "card_expiry",
    "expiry_date": "card_expiry", "month_year": "card_expiry", "mm_yy": "card_expiry", "exp_date": "card_expiry",
    "card_exp": "card_expiry",
    "exp_month": "card_exp_month", "expiry_month": "card_exp_month", "month": "card_exp_month",
    "exp_year": "card_exp_year", "expiry_year": "card_exp_year", "year": "card_exp_year",
    "cvv": "card_cvv", "cvc": "card_cvv", "cvv2": "card_cvv", "card_code": "card_cvv",
    "zip": "zip_code", "zipcode": "zip_code", "postal": "zip_code", "postal_code": "zip_code", "postcode": "zip_code",
    "referral": "referral_code", "ref": "referral_code", "ref_code": "referral_code",
    "invite": "referral_code", "invite_code": "referral_code", "redeem_code": "referral_code",
}

# Keys whose values are never shown to the AI or echoed in chat.
SECRET_KEYS = {
    "password", "code", "otp", "pin", "link", "id_photo", "id_photo_id",
    "card_number", "card_cvv", "card_expiry", "card_expiry_full",
    "card_exp_month", "card_exp_month_plain", "card_exp_year", "card_exp_year_full",
}

EXAMPLES = {
    "first_name": "Example: John",
    "last_name": "Example: Smith",
    "name": "Example: John Smith",
    "dob": "Format: DD/MM/YYYY (example: 15/08/1998)",
    "password": "Use at least 8 characters with upper and lower case letters, a number and a symbol.\n"
                "Example: MyPass@2025",
    "username": "Example: johnsmith98",
    "phone": "Include the country code. Example: +8801712345678",
    "code": "Example: 482913",
    "link": "Paste the full link, starting with https://",
    "id_photo": "Send the ID card photo directly as an image in Telegram.",
    "card_number": "Example: 4111111111111111",
    "card_expiry": "Format: MM/YY (example: 08/28)",
    "card_cvv": "Example: 123",
    "zip_code": "Example: 10001",
    "referral_code": "Example: ABC123XYZ",
}

QUESTIONS = {
    "first_name": "Please send the first name.",
    "last_name": "Please send the last name.",
    "name": "Please send the full name.",
    "dob": "Please send the date of birth.",
    "password": "Please send the password to use for this account.",
    "username": "Please send the username to use.",
    "phone": "Please send the phone number.",
    "code": "Please send the verification code from your email.",
    "otp": "Please send the one-time code you received.",
    "link": "Please copy and send the verification link from your email.",
    "id_photo": "Please send the ID card photo to upload.",
    "card_number": "Please send the credit card number.",
    "card_expiry": "Please send the card expiry date (MM/YY).",
    "card_cvv": "Please send the card CVV.",
    "zip_code": "Please send the billing ZIP / postal code.",
    "referral_code": "Please send the referral / invite code to redeem.",
}


def norm_key(key: str) -> str:
    k = re.sub(r"[^a-z0-9_]", "_", str(key or "").strip().lower()).strip("_") or "answer"
    return ALIASES.get(k, k)


def question_for(key: str, custom: str | None = None) -> str:
    q = custom or QUESTIONS.get(key, f"Please send the value for '{key}'.")
    ex = EXAMPLES.get(key)
    return f"{q}\n{ex}" if ex and ex not in q else q


def parse_dob(text: str):
    """Return (day, month, year) or None. Accepts DD/MM/YYYY, YYYY-MM-DD, '15 August 1998', 'August 15, 1998'."""
    t = text.strip()
    m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", t)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = re.fullmatch(r"(\d{1,2})[-/. ](\d{1,2})[-/. ](\d{4})", t)
        if m:
            d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        else:
            words = re.findall(r"[A-Za-z]+|\d+", t)
            nums = [int(w) for w in words if w.isdigit()]
            names = [w for w in words if w.isalpha()]
            month = next((i + 1 for i, n in enumerate(MONTHS)
                          for w in names if len(w) >= 3 and n.lower().startswith(w.lower())), None)
            if not month or len(nums) != 2:
                return None
            y = next((n for n in nums if n > 31), None)
            d = next((n for n in nums if n <= 31), None)
            mo = month
            if y is None or d is None:
                return None
    if not (1 <= mo <= 12 and 1 <= d <= 31 and 1900 <= y <= 2100):
        return None
    return d, mo, y


def parse_card_expiry(text: str):
    """Return (month, year_2digit, year_4digit) or None. Accepts MM/YY, MM/YYYY, MM-YY, MM YY, MMYY."""
    t = str(text or "").strip()
    m = re.fullmatch(r"(\d{1,2})\s*[/\-. ]\s*(\d{2}|\d{4})", t)
    if not m:
        m = re.fullmatch(r"(\d{2})(\d{2}|\d{4})", t)
    if not m:
        return None
    mo = int(m.group(1))
    yr_raw = m.group(2)
    y4 = int(yr_raw) if len(yr_raw) == 4 else 2000 + int(yr_raw)
    y2 = y4 % 100
    if not (1 <= mo <= 12 and 2020 <= y4 <= 2099):
        return None
    return mo, y2, y4


def mask_card(num: str) -> str:
    """Return masked card like '**** 1234'."""
    digits = re.sub(r"\D", "", str(num or ""))
    if len(digits) >= 4:
        return f"**** {digits[-4:]}"
    return "****" if digits else ""


def derive(data: dict) -> None:
    """Add every placeholder the AI may need, computed from what the user gave."""
    if data.get("dob"):
        parsed = parse_dob(data["dob"])
        if parsed:
            d, mo, y = parsed
            data.update({
                "dob": f"{d:02d}/{mo:02d}/{y}",
                "dob_day": f"{d:02d}", "dob_day_plain": str(d),
                "dob_month": f"{mo:02d}", "dob_month_plain": str(mo),
                "dob_month_name": MONTHS[mo - 1], "dob_month_short": MONTHS[mo - 1][:3],
                "dob_year": str(y),
                "dob_iso": f"{y}-{mo:02d}-{d:02d}",
                "dob_us": f"{mo:02d}/{d:02d}/{y}",
            })
    if not data.get("name") and data.get("first_name") and data.get("last_name"):
        data["name"] = f"{data['first_name']} {data['last_name']}"
    if data.get("name") and not data.get("first_name"):
        parts = data["name"].split()
        if len(parts) >= 2:
            data["first_name"], data["last_name"] = parts[0], " ".join(parts[1:])
    if data.get("card_number"):
        digits = re.sub(r"\D", "", str(data["card_number"]))
        if digits:
            data["card_number"] = digits
    if not data.get("card_expiry") and data.get("card_exp_month") and data.get("card_exp_year"):
        data["card_expiry"] = f"{data['card_exp_month']}/{data['card_exp_year']}"
    if data.get("card_expiry"):
        parsed_exp = parse_card_expiry(data["card_expiry"])
        if parsed_exp:
            mo, y2, y4 = parsed_exp
            data.update({
                "card_expiry": f"{mo:02d}/{y2:02d}",
                "card_expiry_full": f"{mo:02d}/{y4}",
                "card_exp_month": f"{mo:02d}",
                "card_exp_month_plain": str(mo),
                "card_exp_year": f"{y2:02d}",
                "card_exp_year_full": str(y4),
            })