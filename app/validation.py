import re


EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_phone(phone):
    digits = "".join(
        character for character in str(phone or "")
        if character.isdigit()
    )

    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]

    if len(digits) != 10:
        raise ValueError("Enter a valid 10-digit mobile number.")

    return digits


def is_valid_email(email):
    return bool(EMAIL_PATTERN.match(email or ""))
