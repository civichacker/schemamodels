# SPDX-FileCopyrightText: 2023-2026 Civic Hacker LLC
# SPDX-License-Identifier: GPL-3.0-or-later
import email.headerregistry
import ipaddress
import re
from datetime import date, datetime, time
from functools import partial
from operator import contains, ge, gt, le, lt, mod, not_
from urllib.parse import urlparse

from schemamodels import exceptions
from schemamodels.utils import (
    _are_items_unique,
    ifraises,
    raise_on_none,
    validate_subschema,
)

REQUIRED_MISSING = object()

#  https://www.rfc-editor.org/info/rfc3986/#section-3.1
SCHEME_CHECK_PATTERN = re.compile(r"^[a-z][a-z0-9+.-]*(?=://)", flags=re.IGNORECASE)
HOSTNAME_PATTERN = re.compile(
    r"^(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))*$",
    re.IGNORECASE,
)
#  https://www.rfc-editor.org/info/rfc3986/#appendix-B
URI_CHECK_PATTERN = re.compile(
    r"^(([^:/?#]+):)?(//([^/?#]*))?([^?#]*)(\?([^#]*))?(#(.*))?"
)
URI_SCHEME_PATTERN = re.compile(r"^[a-z][a-z0-9+.-]*$", flags=re.IGNORECASE)
UUID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    flags=re.IGNORECASE,
)
# https://www.rfc-editor.org/info/rfc3339/#appendix-A
DURATION_PATTERN = re.compile(
    r"^P([0-9]+W|T([0-9]+H([0-9]+M([0-9]+S)?)?|[0-9]+M([0-9]+S)?|[0-9]+S)|([0-9]+D|[0-9]+M([0-9]+D)?|[0-9]+Y([0-9]+M([0-9]+D)?)?)(T([0-9]+H([0-9]+M([0-9]+S)?)?|[0-9]+M([0-9]+S)?|[0-9]+S))?)$"
)
# https://www.rfc-editor.org/info/rfc6570/#section-2
_URI_TEMPLATE_HEX_DIGITS = frozenset("0123456789ABCDEFabcdef")
_URI_TEMPLATE_OPERATORS = frozenset("+#./;?&")
_URI_TEMPLATE_VAR_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_"
)
_URI_TEMPLATE_ASCII_LITERALS = frozenset(
    chr(code)
    for start, end in (
        (0x21, 0x21),
        (0x23, 0x24),
        (0x26, 0x26),
        (0x28, 0x3B),
        (0x3D, 0x3D),
        (0x3F, 0x5B),
        (0x5D, 0x5D),
        (0x5F, 0x5F),
        (0x61, 0x7A),
        (0x7E, 0x7E),
    )
    for code in range(start, end + 1)
)


def _consume_pct_encoded(value: str, pos: int, length: int) -> int:
    if (
        pos + 2 < length
        and value[pos] == "%"
        and value[pos + 1] in _URI_TEMPLATE_HEX_DIGITS
        and value[pos + 2] in _URI_TEMPLATE_HEX_DIGITS
    ):
        return pos + 3
    return -1


def _is_uri_template_literal_char(ch: str) -> bool:
    code = ord(ch)
    if code < 0x80:
        return ch in _URI_TEMPLATE_ASCII_LITERALS
    if code <= 0xD7FF:
        return code >= 0x00A0
    if 0xE000 <= code <= 0xFDCF:
        return True
    if 0xFDF0 <= code <= 0xFFEF:
        return True
    if 0x10000 <= code <= 0x10FFFD:
        if 0xE0000 <= code <= 0xE0FFF:
            return False
        return (code & 0xFFFF) <= 0xFFFD
    return False


def _consume_uri_template_literals(value: str, pos: int, length: int) -> int:
    start = pos
    while pos < length:
        ch = value[pos]
        if ch == "{":
            break
        if ch == "%":
            pos = _consume_pct_encoded(value, pos, length)
            if pos < 0:
                return -1
        elif _is_uri_template_literal_char(ch):
            pos += 1
        else:
            return -1
    return pos if pos > start else -1


def _consume_uri_template_varname(value: str, pos: int, length: int) -> int:
    while True:
        segment_start = pos
        while pos < length:
            ch = value[pos]
            if ch in _URI_TEMPLATE_VAR_CHARS:
                pos += 1
            elif ch == "%":
                pos = _consume_pct_encoded(value, pos, length)
                if pos < 0:
                    return -1
            else:
                break
        if pos == segment_start:
            return -1
        if pos < length and value[pos] == ".":
            pos += 1
        else:
            return pos


def _consume_uri_template_varspec(value: str, pos: int, length: int) -> int:
    pos = _consume_uri_template_varname(value, pos, length)
    if pos < 0 or pos >= length:
        return pos
    ch = value[pos]
    if ch == "*":
        return pos + 1
    if ch == ":":
        pos += 1
        if pos >= length or not ("1" <= value[pos] <= "9"):
            return -1
        pos += 1
        digits = 1
        while digits < 4 and pos < length and ("0" <= value[pos] <= "9"):
            pos += 1
            digits += 1
        return pos
    return pos


def _consume_uri_template_expression(value: str, pos: int, length: int) -> int:
    if pos >= length or value[pos] != "{":
        return -1
    pos += 1
    if pos < length and value[pos] in _URI_TEMPLATE_OPERATORS:
        pos += 1
    while True:
        pos = _consume_uri_template_varspec(value, pos, length)
        if pos < 0 or pos >= length:
            return -1
        ch = value[pos]
        if ch == ",":
            pos += 1
        elif ch == "}":
            return pos + 1
        else:
            return -1


def is_valid_uri_template(value: object) -> bool:
    if not isinstance(value, str):
        return False
    pos = 0
    length = len(value)
    while pos < length:
        if value[pos] == "{":
            pos = _consume_uri_template_expression(value, pos, length)
        else:
            pos = _consume_uri_template_literals(value, pos, length)
        if pos < 0:
            return False
    return True


DEFAULT_FACTORIES = {
    "string": str,
    "integer": int,
    "number": float,
    "null": None,
    "boolean": bool,
    "not": callable,
    "anyof": callable,
    "allof": callable,
    "array": list,
    "object": dict,
}

JSON_TYPE_MAP = {
    "string": lambda d: isinstance(d, str),
    "object": lambda d: isinstance(d, dict),
    "integer": lambda d: isinstance(d, int),
    "number": lambda d: isinstance(d, (float, int)),
    "null": lambda d: d is None,
    "boolean": lambda d: isinstance(d, bool),
    "array": lambda d: isinstance(d, (list, tuple)),
}

PORCELINE_KEYWORDS = [
    "value",
    "default",
    "anyOf",
    "allOf",
    "oneOf",
    "not",
    "description",
]


COMPARISONS = {
    "type": lambda d: JSON_TYPE_MAP[d],
    "not": lambda d: not_(d),
    "minimum": lambda d: partial(le, d),
    "maximum": lambda d: partial(ge, d),
    "exclusiveMinimum": lambda d: partial(lt, d),
    "exclusiveMaximum": lambda d: partial(gt, d),
    "enum": lambda d: partial(contains, d),
    "format": lambda d: partial(validate_string_format, d),
    "maxLength": lambda d: partial(lambda bound, v: len(v) <= bound, d),
    "minLength": lambda d: partial(lambda bound, v: len(v) >= bound, d),
    "multipleOf": lambda d: partial(lambda d, n: mod(n, d) == 0, d),
    "maxItems": lambda d: partial(
        lambda bound, v: 0 <= len(v) <= bound if isinstance(v, (list, tuple)) else True,
        d,
    ),
    "minItems": lambda d: partial(
        lambda bound, v: 0 <= bound <= len(v) if isinstance(v, (list, tuple)) else True,
        d,
    ),
    "uniqueItems": lambda d: partial(
        lambda unique, v: (
            (_are_items_unique(v) if unique else True)
            if isinstance(v, (list, tuple))
            else True
        ),
        d,
    ),
    "contains": lambda d: partial(
        lambda subschema, v: (
            any(validate_subschema(subschema, item) for item in v)
            if isinstance(v, (list, tuple))
            else True
        ),
        d,
    ),
    "minContains": lambda d: lambda v: True,
    "maxContains": lambda d: lambda v: True,
    "maxProperties": lambda d: partial(
        lambda bound, v: 0 <= len(v) <= bound if isinstance(v, dict) else True,
        d,
    ),
    "minProperties": lambda d: partial(
        lambda bound, v: 0 <= bound <= len(v) if isinstance(v, dict) else True,
        d,
    ),
    "dependentRequired": lambda d: partial(
        lambda dep_map, v: (
            all(
                all(req in v for req in reqs)
                for prop, reqs in dep_map.items()
                if prop in v
            )
            if isinstance(v, dict)
            else True
        ),
        d,
    ),
}

STRING_FORMATS = {
    "email": lambda e: ifraises(
        partial(email.headerregistry.Address, addr_spec=e),
        e,
        exceptions.StringFormatViolation,
        exception_class=ValueError,
    ),
    "date-time": lambda e: ifraises(
        datetime.fromisoformat,
        e,
        exceptions.StringFormatViolation,
        exception_class=ValueError,
    ),
    "date": lambda e: ifraises(
        date.fromisoformat,
        e,
        exceptions.StringFormatViolation,
        exception_class=ValueError,
    ),
    "time": lambda e: ifraises(
        time.fromisoformat,
        e,
        exceptions.StringFormatViolation,
        exception_class=ValueError,
    ),
    "ipv4": lambda e: ifraises(
        ipaddress.IPv4Address,
        e,
        exceptions.StringFormatViolation,
        exception_class=ipaddress.AddressValueError,
    ),
    "ipv6": lambda e: ifraises(
        ipaddress.IPv6Address,
        e,
        exceptions.StringFormatViolation,
        exception_class=ipaddress.AddressValueError,
    ),
    "hostname": lambda e: raise_on_none(
        host
        if (
            host := (
                urlparse(e).hostname
                if SCHEME_CHECK_PATTERN.match(e)
                else urlparse(f"//{e}").hostname
            )
        )
        and len(host) <= 253
        and HOSTNAME_PATTERN.match(host)
        and not host.split(".")[-1].isdigit()
        else None,
        exceptions.StringFormatViolation,
    ),
    "uri": lambda e: raise_on_none(
        m.group(2)
        if isinstance(e, str)
        and e.isascii()
        and not re.search(r"[\s<>\"\\^`{|}]", e)
        and (m := URI_CHECK_PATTERN.match(e))
        and m.group(2)
        and URI_SCHEME_PATTERN.match(m.group(2))
        else None,
        exceptions.StringFormatViolation,
    ),
    "uri-reference": lambda e: raise_on_none(
        True
        if isinstance(e, str)
        and e.isascii()
        and not re.search(r"[\s<>\"\\^`{|}]", e)
        and (m := URI_CHECK_PATTERN.match(e))
        and (m.group(2) is None or URI_SCHEME_PATTERN.match(m.group(2)))
        else None,
        exceptions.StringFormatViolation,
    ),
    "iri": lambda e: raise_on_none(
        m.group(2)
        if isinstance(e, str)
        and not re.search(r"[\s<>\"\\^`{|}]", e)
        and (m := URI_CHECK_PATTERN.match(e))
        and m.group(2)
        and URI_SCHEME_PATTERN.match(m.group(2))
        else None,
        exceptions.StringFormatViolation,
    ),
    "iri-reference": lambda e: raise_on_none(
        True
        if isinstance(e, str)
        and not re.search(r"[\s<>\"\\^`{|}]", e)
        and (m := URI_CHECK_PATTERN.match(e))
        and (m.group(2) is None or URI_SCHEME_PATTERN.match(m.group(2)))
        else None,
        exceptions.StringFormatViolation,
    ),
    "uuid": lambda e: raise_on_none(
        isinstance(e, str) and UUID_PATTERN.match(e),
        exceptions.StringFormatViolation,
    ),
    "duration": lambda e: raise_on_none(
        isinstance(e, str) and DURATION_PATTERN.match(e),
        exceptions.StringFormatViolation,
    ),
    "uri-template": lambda e: raise_on_none(
        is_valid_uri_template(e),
        exceptions.StringFormatViolation,
    ),
}


def validate_string_format(bound: str, value: object) -> bool:
    if not isinstance(value, str):
        raise exceptions.StringFormatViolation()
    validator = STRING_FORMATS.get(bound)
    if validator is None:
        return True
    return validator(value)
