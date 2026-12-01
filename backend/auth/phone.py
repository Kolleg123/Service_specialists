"""Russian service contact numbers are stored as +7 followed by ten digits."""
import re


def normalize_phone(value):
    if not re.fullmatch(r'\+?[0-9][0-9 ().-]*', value):
        return None
    digits = re.sub(r'[^0-9]', '', value)
    if len(digits) == 11 and digits[0] in '78' and not value.startswith('+8'):
        digits = digits[1:]
    elif value.startswith('+'):
        return None
    # The Russian part of the +7 numbering zone uses codes beginning with
    # 3, 4, 8 or 9. This validates the format, not subscriber ownership.
    if re.fullmatch(r'[3489][0-9]{9}', digits):
        return '+7' + digits
    return None
