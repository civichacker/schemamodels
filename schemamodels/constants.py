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
_URI_TEMPLATE_VARCHAR = r"(?:[A-Za-z0-9_]|%[0-9A-Fa-f]{2})"
_URI_TEMPLATE_VARNAME = rf"{_URI_TEMPLATE_VARCHAR}+(?:\.{_URI_TEMPLATE_VARCHAR}+)*"
_URI_TEMPLATE_VARSPEC = rf"{_URI_TEMPLATE_VARNAME}(?::[1-9][0-9]{{0,3}}|\*)?"
URI_TEMPLATE_EXPRESSION_PATTERN = re.compile(
    rf"\{{[+#./;?&]?{_URI_TEMPLATE_VARSPEC}(?:,{_URI_TEMPLATE_VARSPEC})*\}}"
)
URI_TEMPLATE_LITERALS_PATTERN = re.compile(
    r"(?:[\x21\x23-\x24\x26\x28-\x3b\x3d\x3f-\x5b\x5d\x5f\x61-\x7a\x7e"
    r"\u00a0-\ud7ff\ue000-\uf8ff\uf900-\ufdcf\ufdf0-\uffef"
    r"\U00010000-\U0001fffd\U00020000-\U0002fffd\U00030000-\U0003fffd"
    r"\U00040000-\U0004fffd\U00050000-\U0005fffd\U00060000-\U0006fffd"
    r"\U00070000-\U0007fffd\U00080000-\U0008fffd\U00090000-\U0009fffd"
    r"\U000a0000-\U000afffd\U000b0000-\U000bfffd\U000c0000-\U000cfffd"
    r"\U000d0000-\U000dfffd\U000e1000-\U000efffd\U000f0000-\U000ffffd"
    r"\U00100000-\U0010fffd]|%[0-9A-Fa-f]{2})+"
)


def is_valid_uri_template(value: object) -> bool:
    if not isinstance(value, str):
        return False
    pos = 0
    length = len(value)
    while pos < length:
        if value[pos] == "{":
            match = URI_TEMPLATE_EXPRESSION_PATTERN.match(value, pos)
        else:
            match = URI_TEMPLATE_LITERALS_PATTERN.match(value, pos)
        if match is None:
            return False
        pos = match.end()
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
