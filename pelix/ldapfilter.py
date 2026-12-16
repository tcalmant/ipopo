#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Dependency-less LDAP filter parser for Python

:author: Thomas Calmant
:copyright: Copyright 2026, Thomas Calmant
:license: Apache License 2.0
:version: 3.3.0

..

    Copyright 2026 Thomas Calmant

    Licensed under the Apache License, Version 2.0 (the "License");
    you may not use this file except in compliance with the License.
    You may obtain a copy of the License at

        https://www.apache.org/licenses/LICENSE-2.0

    Unless required by applicable law or agreed to in writing, software
    distributed under the License is distributed on an "AS IS" BASIS,
    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
    See the License for the specific language governing permissions and
    limitations under the License.
"""

import functools
import inspect
from collections.abc import Callable, Iterable
from typing import Any

from pelix.security import Secret, _compared_value
from pelix.utilities import is_string

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = [
    "AND",
    "ESCAPED_CHARACTERS",
    "ESCAPE_CHARACTER",
    "ITERABLES",
    "NOT",
    "OR",
    "LDAPCriteria",
    "LDAPFilter",
    "LdapFilterOrCriteria",
    "combine_filters",
    "comparator2str",
    "escape_LDAP",
    "get_ldap_filter",
    "operator2str",
    "unescape_LDAP",
]

# ------------------------------------------------------------------------------

ESCAPE_CHARACTER = "\\"
""" The LDAP escape character: \\"""

# Do not insert the ESCAPE CHARACTER in this list
ESCAPED_CHARACTERS = "()&|=<>~*+#,;'\""
"""
The characters to escape in an LDAP string.
See http://www.ldapexplorer.com/en/manual/109010000-ldap-filter-syntax.htm
"""

# ------------------------------------------------------------------------------

AND = 0
""" 'And' LDAP operation """

OR = 1
""" 'Or' LDAP operation """

NOT = 2
""" 'Not' LDAP operation """

_MAX_DEPTH = 100
"""
Maximum nesting of the operators of a parsed filter: the filter objects are handled recursively,
deeper filters are refused before they could reach the recursion limit of Python
"""

# ------------------------------------------------------------------------------


class LDAPFilter:
    """
    Represents an LDAP filter
    """

    __slots__ = ("operator", "subfilters")

    def __init__(self, operator: int) -> None:
        """
        Initializer
        """
        if operator not in (AND, OR, NOT):
            raise ValueError(f"Invalid operator: {operator}")

        self.subfilters: list[LDAPCriteria | LDAPFilter] = []
        self.operator: int = operator

    def __eq__(self, other: object) -> bool:
        """
        Equality testing
        """
        if not isinstance(other, LDAPFilter):
            # Bad type
            return False

        if self.operator != other.operator:
            # Different operators
            return False

        # All sub-filters must match
        if len(self.subfilters) != len(other.subfilters):
            # Not the same size...
            return False

        for subfilter in self.subfilters:
            if subfilter not in other.subfilters:
                # Missing sub filter
                return False

        # Same content
        return True

    def __ne__(self, other: object) -> bool:
        """
        Inequality testing
        """
        return not self.__eq__(other)

    def __repr__(self) -> str:
        """
        String description
        """
        return f"{__name__}.get_ldap_filter({self.__str__()!r})"

    def __str__(self) -> str:
        """
        String representation
        """
        return f"({operator2str(self.operator)}{''.join(str(subfilter) for subfilter in self.subfilters)})"

    def append(self, ldap_filter: "LDAPFilter | LDAPCriteria") -> None:
        """
        Appends a filter or a criterion to this filter

        :param ldap_filter: An LDAP filter or criterion
        :raise TypeError: If the parameter is not of a known type
        :raise ValueError: If the more than one filter is associated to a NOT operator
        """
        if not isinstance(ldap_filter, (LDAPFilter, LDAPCriteria)):
            raise TypeError(f"Invalid filter type: {type(ldap_filter).__name__}")

        if len(self.subfilters) >= 1 and self.operator == NOT:
            raise ValueError("Not operator only handles one child")

        self.subfilters.append(ldap_filter)

    def matches(self, properties: dict[str, Any]) -> bool:
        """
        Tests if the given properties matches this LDAP filter and its children

        :param properties: A dictionary of properties
        :return: True if the properties matches this filter, else False
        """
        # Plain loops: cheaper than a generator expression with any() / all()
        operator = self.operator
        if operator == OR:
            for criterion in self.subfilters:
                if criterion.matches(properties):
                    return True
            return False

        # AND, and NOT which reverts the "all" result
        for criterion in self.subfilters:
            if not criterion.matches(properties):
                return operator == NOT
        return operator != NOT

    def normalize(self) -> "LDAPCriteria | LDAPFilter | None":
        """
        Returns the first meaningful object in this filter.
        """
        return _normalize_filter(self)[0]


class LDAPCriteria:
    """
    Represents an LDAP criterion

    With the substring comparators (``_comparator_star`` and
    ``_comparator_approximate_star``), the value is a pattern where an
    unescaped ``*`` is a wildcard, while ``\\*`` and ``\\\\`` stand for a
    literal star and a literal backslash. With all other comparators, the
    value is the literal, unescaped value.

    An ``untrusted`` criterion, made by ``get_ldap_filter(..., untrusted=True)`` for a
    filter given by a remote caller, only tests the presence of a
    :class:`~pelix.security.Secret` value: comparing it would let the caller guess the
    value, character by character.
    """

    __slots__ = ("comparator", "name", "untrusted", "value")

    def __init__(
        self, name: str, value: Any, comparator: Callable[[Any, Any], bool], untrusted: bool = False
    ) -> None:
        """
        Sets up the criterion

        :param untrusted: If True, a secret value only matches the presence test
        :raise ValueError: If one of the parameters is empty
        """
        if not name or value is None or value == "" or comparator is None:
            # Refuse empty values
            raise ValueError(f"Invalid criterion parameter ({name}, {value}, {comparator})")

        if not (inspect.ismethod(comparator) or inspect.isfunction(comparator)):
            # Ensure we have a valid comparator
            raise ValueError(f"Comparator must be a method: {comparator}")

        self.name = str(name)
        self.value = value
        self.comparator: Callable[[Any, Any], bool] = comparator
        self.untrusted = untrusted

    def __eq__(self, other: object) -> bool:
        """
        Equality testing
        """
        if not isinstance(other, LDAPCriteria):
            # Bad type
            return False

        for member in "name", "comparator", "untrusted":
            if getattr(self, member) != getattr(other, member):
                # Difference found
                return False

        if isinstance(other.value, type(self.value)):
            # Same type: direct comparison
            return bool(self.value == other.value)

        # Convert to strings for comparison
        return str(self.value) == str(other.value)

    def __ne__(self, other: object) -> bool:
        """
        Inequality testing
        """
        return not self.__eq__(other)

    def __repr__(self) -> str:
        """
        String representation
        """
        return f"{__name__}.get_ldap_filter({self.__str__()!r})"

    def __str__(self) -> str:
        """
        String description
        """
        comparator = self.comparator
        if comparator is _comparator_presence:
            # The value is irrelevant and escaping it would turn it into a literal star
            str_value = "*"
        elif comparator is _comparator_star or comparator is _comparator_approximate_star:
            # Only the literal parts must be escaped, to keep the wildcards
            str_value = "*".join(escape_LDAP(part) or "" for part in _split_star_pattern(str(self.value)))
        else:
            str_value = escape_LDAP(str(self.value)) or ""

        return f"({escape_LDAP(self.name)}{comparator2str(comparator)}{str_value})"

    def matches(self, properties: dict[str, Any]) -> bool:
        """
        Tests if the given criterion matches this LDAP criterion

        :param properties: A dictionary of properties
        :return: True if the properties matches this criterion, else False
        """
        try:
            tested = properties[self.name]
        except KeyError:
            # Criterion key is not in the properties
            return False

        if isinstance(tested, Secret):
            if self.untrusted:
                # Whatever the value, never tell more than "it is set"
                return self.comparator is _comparator_presence
            # A secret matches as its value would (see pelix.security._compared_value)
            tested = _compared_value(tested)
        return self.comparator(self.value, tested)

    def normalize(self) -> "LDAPCriteria":
        """
        Returns this criterion
        """
        return self


_NormKey = tuple[Any, ...]
""" Hashable key of a normalized filter or criterion, equal when the objects are equal """


def _normalize(
    ldap_filter: "LDAPFilter | LDAPCriteria",
) -> tuple["LDAPFilter | LDAPCriteria | None", _NormKey | None]:
    """
    Normalizes a filter and its children, like ``LDAPFilter.normalize()``, and removes the duplicates.

    The duplicates are found through a key computed once per object, instead of a scan of the children
    comparing each sub-tree, which made the parsing quadratic. Only plain objects get a key (exact
    ``str`` names and values of the criteria, no subclass): the others are compared with ``==``, as
    their equality can convert the values.

    :param ldap_filter: The filter or criterion to normalize
    :return: The normalized object (None for an empty filter) and its key (None if not plain)
    """
    if type(ldap_filter) is LDAPCriteria:
        if type(ldap_filter.name) is str and type(ldap_filter.value) is str:
            return ldap_filter, (
                ldap_filter.name,
                ldap_filter.comparator,
                ldap_filter.value,
                ldap_filter.untrusted,
            )
        return ldap_filter, None
    elif type(ldap_filter) is not LDAPFilter:
        # Subclass: its normalize() can be overridden
        return ldap_filter.normalize(), None
    return _normalize_filter(ldap_filter)


def _normalize_filter(
    ldap_filter: "LDAPFilter",
) -> tuple["LDAPFilter | LDAPCriteria | None", _NormKey | None]:
    """
    Normalizes the children of a filter, see ``_normalize()``. Kept apart for ``LDAPFilter.normalize()``
    to be callable from the subclasses.

    :param ldap_filter: The filter to normalize
    :return: The normalized object (None for an empty filter) and its key (None if not plain)
    """
    result: list[LDAPCriteria | LDAPFilter] = []
    result_keys: list[_NormKey | None] = []
    keys: set[_NormKey] = set()
    others: list[LDAPCriteria | LDAPFilter] = []
    for subfilter in ldap_filter.subfilters:
        norm_filter, key = _normalize(subfilter)
        if norm_filter is None:
            continue

        if key is not None:
            if key in keys or (others and norm_filter in others):
                continue
            keys.add(key)
        elif norm_filter in result:
            continue
        else:
            others.append(norm_filter)
        result.append(norm_filter)
        result_keys.append(key)

    had_children = bool(ldap_filter.subfilters)
    ldap_filter.subfilters = result
    if not result:
        if had_children and ldap_filter.operator == NOT:
            # Kept as the NOT of empty filters it was: it matches nothing
            return ldap_filter, None
        # No sub-filters
        return None, None
    elif len(result) > 1 or ldap_filter.operator == NOT:
        # Normal filter or NOT, the only operator to accept 1 operand
        plain = not others and type(ldap_filter) is LDAPFilter
        return ldap_filter, (ldap_filter.operator, frozenset(keys)) if plain else None

    # The only child, already normalized, replaces the filter
    return result[0], result_keys[0]


# Utility type alias
LdapFilterOrCriteria = LDAPFilter | LDAPCriteria

# ------------------------------------------------------------------------------


def escape_LDAP(ldap_string: str | None) -> str | None:
    """
    Escape a string to let it go in an LDAP filter

    :param ldap_string: The string to escape
    :return: The protected string
    """
    if not ldap_string:
        # No content
        return ldap_string

    # Protect escape character previously in the string
    assert is_string(ldap_string)
    ldap_string = ldap_string.replace(ESCAPE_CHARACTER, ESCAPE_CHARACTER + ESCAPE_CHARACTER)

    # Leading space
    if ldap_string.startswith(" "):
        ldap_string = f"\\ {ldap_string[1:]}"

    # Trailing space
    if ldap_string.endswith(" "):
        ldap_string = f"{ldap_string[:-1]}\\ "

    # Escape other characters
    for escaped in ESCAPED_CHARACTERS:
        ldap_string = ldap_string.replace(escaped, ESCAPE_CHARACTER + escaped)

    return ldap_string


def unescape_LDAP(ldap_string: str | None) -> str | None:
    """
    Un-escapes an LDAP string

    :param ldap_string: The string to unescape
    :return: The unprotected string
    """
    if ldap_string is None:
        return None

    if ESCAPE_CHARACTER not in ldap_string:
        # No need to loop
        return ldap_string

    escaped = False
    result = []

    for character in ldap_string:
        if not escaped and character == ESCAPE_CHARACTER:
            # Escape character found
            escaped = True
        else:
            # Copy the character
            escaped = False
            result.append(character)

    return "".join(result)


def _parse_star_pattern(ldap_string: str) -> str | None:
    """
    Converts an escaped LDAP filter value to the pattern form used by the
    substring comparators: the escape character is kept only in front of
    literal stars and backslashes, so that unescaped stars stay wildcards.

    :param ldap_string: An escaped LDAP filter value
    :return: The pattern, or None if the value contains no wildcard
    """
    if ESCAPE_CHARACTER not in ldap_string:
        # No escaped star: every star is a wildcard
        return ldap_string

    has_wildcard = False
    escaped = False
    result = []

    for character in ldap_string:
        if escaped:
            escaped = False
            if character == "*" or character == ESCAPE_CHARACTER:
                # Keep the literal star (and the escape character) distinct from wildcards
                result.append(ESCAPE_CHARACTER)
            result.append(character)
        elif character == ESCAPE_CHARACTER:
            escaped = True
        else:
            if character == "*":
                has_wildcard = True
            result.append(character)

    return "".join(result) if has_wildcard else None


@functools.lru_cache(maxsize=1024)
def _split_star_pattern(pattern: str) -> tuple[str, ...]:
    """
    Splits a substring pattern on its wildcards

    :param pattern: A pattern as stored in a substring criterion
    :return: The unescaped literal parts between wildcards
    """
    if ESCAPE_CHARACTER not in pattern:
        return tuple(pattern.split("*"))

    parts = []
    current: list[str] = []
    escaped = False

    for character in pattern:
        if escaped:
            escaped = False
            current.append(character)
        elif character == ESCAPE_CHARACTER:
            escaped = True
        elif character == "*":
            parts.append("".join(current))
            current = []
        else:
            current.append(character)

    parts.append("".join(current))
    return tuple(parts)


def _star_match(parts: tuple[str, ...], value: str) -> bool:
    """
    Tests a string against a substring pattern in linear time, unlike a regular expression which
    backtracks on patterns with many wildcards

    :param parts: The literal parts of the pattern, as returned by ``_split_star_pattern``
    :param value: The tested string
    :return: True if the value matches the pattern
    """
    first = parts[0]
    last = parts[-1]
    if not value.startswith(first):
        return False

    pos = len(first)
    end = len(value) - len(last)
    if end < pos or not value.endswith(last):
        # No suffix, or the prefix and the suffix overlap
        return False

    # The leftmost match of each inner part leaves the most room for the next ones
    for part in parts[1:-1]:
        pos = value.find(part, pos, end)
        if pos < 0:
            return False
        pos += len(part)

    return True


# ------------------------------------------------------------------------------


ITERABLES = (list, tuple, set, frozenset)
""" The types that are considered iterable in comparators """


def _comparator_presence(_: Any, tested_value: Any) -> bool:
    """
    Tests a filter which simply a joker, i.e. a value presence test
    """
    # The filter value is a joker : simple presence test
    if tested_value is None:
        return False
    elif type(tested_value) is str or hasattr(tested_value, "__len__"):
        # Refuse empty values (exact str first: it skips the hasattr() call)
        return len(tested_value) != 0

    # Presence validated
    return True


def _comparator_star(filter_value: Any, tested_value: Any) -> bool:
    """
    Tests a filter containing a joker
    """
    if type(tested_value) is str:
        # Common case, no type test
        parts = _split_star_pattern(filter_value)
        if len(parts) == 2:
            # Single wildcard, no loop and no extra call
            first, last = parts
            return (
                len(tested_value) >= len(first) + len(last)
                and tested_value.startswith(first)
                and tested_value.endswith(last)
            )

        if len(parts) == 3:
            # Two wildcards, no loop and no extra call
            first, middle, last = parts
            if not first and not last:
                return middle in tested_value

            return (
                tested_value.startswith(first)
                and tested_value.endswith(last)
                and tested_value.find(middle, len(first), len(tested_value) - len(last)) >= 0
            )

        return _star_match(parts, tested_value)

    if isinstance(tested_value, ITERABLES):
        for value in tested_value:
            if _star_comparison(filter_value, value):
                return True
        return False

    return _star_comparison(filter_value, tested_value)


def _star_comparison(filter_value: Any, tested_value: Any) -> bool:
    """
    Tests a filter containing a joker
    """
    if not isinstance(tested_value, str):
        # Unhandled value type...
        return False

    return _star_match(_split_star_pattern(filter_value), tested_value)


def _comparator_eq(filter_value: Any, tested_value: Any) -> bool:
    """
    Tests if the filter value is equal to the tested value
    """
    # Exact types first: a str or an int is neither a str subclass nor an iterable.
    # A list (e.g. objectClass) goes straight to the loop
    value_type = type(tested_value)
    if value_type is not list:
        if value_type is str:
            return bool(filter_value == tested_value)
        if value_type is int:
            return bool(filter_value == repr(tested_value))

        if not isinstance(tested_value, ITERABLES):
            if isinstance(tested_value, str):
                # String vs string
                return bool(filter_value == tested_value)

            # String vs string representation
            return bool(filter_value == repr(tested_value))

    # Convert the list items to strings
    for value in tested_value:
        # Try with the string conversion
        if not isinstance(value, str):
            value = repr(value)

        if filter_value == value:
            # Match !
            return True

    return False


def _comparator_approximate(filter_value: Any, tested_value: Any) -> bool:
    """
    Tests if the filter value is nearly equal to the tested value.

    If the tested value is a string or an array of string, it compares their
    lower case forms
    """
    lower_filter_value = filter_value.lower()

    if isinstance(tested_value, str):
        # Lower case comparison
        lower_tested = tested_value.lower()
        if type(lower_tested) is str:
            # Same as _comparator_eq(), without the call
            return bool(lower_filter_value == lower_tested)
        return _comparator_eq(lower_filter_value, lower_tested)

    elif hasattr(tested_value, "__iter__"):
        # Extract a list of strings
        new_tested = [value.lower() for value in tested_value if isinstance(value, str)]

        if _comparator_eq(lower_filter_value, new_tested):
            # Value found in the strings
            return True

    # Compare the raw values
    return _comparator_eq(filter_value, tested_value) or _comparator_eq(lower_filter_value, tested_value)


def _comparator_approximate_star(filter_value: Any, tested_value: Any) -> bool:
    """
    Tests if the filter value, which contains a joker, is nearly equal to the
    tested value.

    If the tested value is a string or an array of string, it compares their
    lower case forms
    """
    lower_filter_value = filter_value.lower()

    if isinstance(tested_value, str):
        # Lower case comparison
        return _comparator_star(lower_filter_value, tested_value.lower())

    elif hasattr(tested_value, "__iter__"):
        # Extract a list of strings
        new_tested = [value.lower() for value in tested_value if isinstance(value, str)]

        if _comparator_star(lower_filter_value, new_tested):
            # Value found in the strings
            return True

    # Compare the raw values
    return _comparator_star(filter_value, tested_value) or _comparator_star(lower_filter_value, tested_value)


def _comparator_le(filter_value: Any, tested_value: Any) -> bool:
    """
    Tests if the filter value is greater than the tested value

    tested_value <= filter_value
    """
    return _comparator_lt(filter_value, tested_value) or _comparator_eq(filter_value, tested_value)


def _comparator_lt(filter_value: Any, tested_value: Any) -> bool:
    """
    Tests if the filter value is strictly greater than the tested value

    tested_value < filter_value
    """
    if isinstance(filter_value, str):
        value_type = type(tested_value)
        try:
            # Try a conversion
            filter_value = value_type(filter_value)

        except (TypeError, ValueError):
            if value_type is int:
                # Integer/float comparison trick
                try:
                    filter_value = float(filter_value)
                except (TypeError, ValueError):
                    # None-float value
                    return False
            else:
                # Incompatible type
                return False
    try:
        return bool(tested_value < filter_value)
    except TypeError:
        # Incompatible type
        return False


def _comparator_ge(filter_value: Any, tested_value: Any) -> bool:
    """
    Tests if the filter value is lesser than the tested value

    tested_value >= filter_value
    """
    return _comparator_gt(filter_value, tested_value) or _comparator_eq(filter_value, tested_value)


def _comparator_gt(filter_value: Any, tested_value: Any) -> bool:
    """
    Tests if the filter value is strictly lesser than the tested value

    tested_value > filter_value
    """
    if isinstance(filter_value, str):
        value_type = type(tested_value)
        try:
            # Try a conversion
            filter_value = value_type(filter_value)
        except (TypeError, ValueError):
            if value_type is int:
                # Integer/float comparison trick
                try:
                    filter_value = float(filter_value)
                except (TypeError, ValueError):
                    # None-float value
                    return False
            else:
                # Incompatible type
                return False
    try:
        return bool(tested_value > filter_value)
    except TypeError:
        # Incompatible type
        return False


_COMPARATOR_SYMBOL: dict[Callable[[Any, Any], bool], str] = {
    _comparator_approximate: "~=",
    _comparator_approximate_star: "~=",
    _comparator_eq: "=",
    _comparator_star: "=",
    _comparator_presence: "=",
    _comparator_le: "<=",
    _comparator_lt: "<",
    _comparator_ge: ">=",
    _comparator_gt: ">",
}


def comparator2str(comparator: Callable[[Any, Any], bool]) -> str:
    """
    Converts an operator method to a string

    :param comparator: A comparator method
    :return: The corresponding LDAP filter comparator string
    """
    return _COMPARATOR_SYMBOL.get(comparator, "??")


def operator2str(operator: int) -> str:
    """
    Converts an operator value to a string

    :param operator: An LDAP filter operator internal value
    :return: The corresponding LDAP operator string
    """
    if operator == AND:
        return "&"
    elif operator == OR:
        return "|"
    elif operator == NOT:
        return "!"
    return "<unknown>"


# ------------------------------------------------------------------------------


def _compute_comparator(string: str, idx: int) -> Callable[[Any, Any], bool] | None:
    """
    Tries to compute the LDAP comparator at the given index

    Valid operators are :

    * = : equality
    * <= : less than
    * >= : greater than
    * ~= : approximate

    :param string: A LDAP filter string
    :param idx: An index in the given string
    :return: The corresponding operator, None if unknown
    """
    part1 = string[idx]
    try:
        part2 = string[idx + 1]
    except IndexError:
        # String is too short (no comparison)
        return None

    if part1 == "=":
        # Equality
        return _comparator_eq
    elif part2 != "=":
        # It's a "strict" operator
        if part1 == "<":
            # Strictly lesser
            return _comparator_lt
        elif part1 == ">":
            # Strictly greater
            return _comparator_gt
    else:
        if part1 == "<":
            # Less or equal
            return _comparator_le
        elif part1 == ">":
            # Greater or equal
            return _comparator_ge
        elif part1 == "~":
            # Approximate equality
            return _comparator_approximate
    return None


def _compute_operation(string: str, idx: int) -> int | None:
    """
    Tries to compute the LDAP operation at the given index

    Valid operations are :

    * & : AND
    * | : OR
    * ! : NOT

    :param string: A LDAP filter string
    :param idx: An index in the given string
    :return: The corresponding operator (AND, OR or NOT)
    """
    operator = string[idx]
    if operator == "&":
        return AND
    elif operator == "|":
        return OR
    elif operator == "!":
        return NOT

    return None


def _skip_spaces(string: str, idx: int) -> int:
    """
    Retrieves the next non-space character after idx index in the given string

    :param string: The string to look into
    :param idx: The base search index
    :return: The next non-space character index, -1 if not found
    """
    # Index loop: no slice of the tail of the string
    length = len(string)
    while idx < length:
        if not string[idx].isspace():
            return idx
        idx += 1

    return -1


def _parse_ldap_criteria(ldap_filter: str, start_idx: int = 0, end_idx: int = -1) -> LDAPCriteria:
    """
    Parses an LDAP sub filter (criterion)

    :param ldap_filter: An LDAP filter string
    :param start_idx: Sub-filter start index
    :param end_idx: Sub-filter end index
    :return: The LDAP sub-filter
    :raise ValueError: Invalid sub-filter
    """
    comparators = "=<>~"
    if start_idx < 0:
        raise ValueError(f"Invalid string range start={start_idx}, end={end_idx}")

    # Get the comparator
    escaped = False
    idx = start_idx
    for char in ldap_filter[start_idx:end_idx]:
        if not escaped:
            if char == ESCAPE_CHARACTER:
                # Next character escaped
                escaped = True
            elif char in comparators:
                # Comparator found
                break
        else:
            # Escaped character ignored
            escaped = False
        idx += 1
    else:
        # Comparator never found
        raise ValueError(f"Comparator not found in '{ldap_filter[start_idx:end_idx]}'")

    # The attribute name can be extracted directly
    attribute_name = unescape_LDAP(ldap_filter[start_idx:idx].strip())
    if not attribute_name:
        # Attribute name is missing
        raise ValueError(f"Attribute name is missing in '{ldap_filter[start_idx:end_idx]}'")

    comparator = _compute_comparator(ldap_filter, idx)
    if comparator is None:
        # Unknown comparator
        raise ValueError(
            f"Unknown comparator in '{ldap_filter[start_idx:end_idx]}' "
            f"- {ldap_filter[idx]}\nFilter : {ldap_filter}"
        )

    # Find the end of the comparator
    while ldap_filter[idx] in comparators:
        idx += 1

    # Skip spaces
    idx = _skip_spaces(ldap_filter, idx)

    # Extract the value
    value = ldap_filter[idx:end_idx].strip()

    # Use the appropriate comparator if an unescaped joker is found in the filter value
    if value == "*":
        # Presence comparator
        return LDAPCriteria(attribute_name, value, _comparator_presence)
    elif "*" in value and (comparator is _comparator_eq or comparator is _comparator_approximate):
        pattern = _parse_star_pattern(value)
        if pattern is not None:
            # Joker
            if comparator is _comparator_eq:
                comparator = _comparator_star
            else:
                comparator = _comparator_approximate_star
            return LDAPCriteria(attribute_name, pattern, comparator)

    return LDAPCriteria(attribute_name, unescape_LDAP(value), comparator)


def _parse_ldap(ldap_filter: str) -> LDAPCriteria | LDAPFilter | None:
    """
    Parses the given LDAP filter string

    :param ldap_filter: An LDAP filter string
    :return: An LDAPFilter object, None if the filter was empty
    :raise ValueError: The LDAP filter string is invalid (RFC 1960: a single filter, no text outside
                       the parentheses or between the sub-filters, no operator without sub-filter, no unescaped
                       parenthesis in a criterion), or nests more than 100 operators
    """
    if ldap_filter is None:
        # Nothing to do
        return None

    assert is_string(ldap_filter)

    # Remove surrounding spaces
    ldap_filter = ldap_filter.strip()
    if not ldap_filter:
        # Empty string
        return None

    escaped = False
    filter_len = len(ldap_filter)
    root: LDAPFilter | None = None
    stack: list[LDAPFilter] = []
    subfilter_stack: list[int] = []
    operator_idx = -1

    idx = 0
    while idx < filter_len:
        if not escaped:
            char = ldap_filter[idx]
            if char == "(":
                if root is not None:
                    raise ValueError(f"Second filter:{idx}: {ldap_filter[idx:]}")

                if subfilter_stack:
                    raise ValueError(f"Unescaped parenthesis:{idx}: {ldap_filter[idx:]}")

                # Opening filter : get the operator
                idx = _skip_spaces(ldap_filter, idx + 1)
                if idx == -1:
                    raise ValueError(f"Missing filter operator: {ldap_filter}")

                operator = _compute_operation(ldap_filter, idx)
                if operator is not None:
                    if len(stack) >= _MAX_DEPTH:
                        raise ValueError(f"Filter nested deeper than {_MAX_DEPTH} operators:{idx}")

                    # New sub-filter
                    stack.append(LDAPFilter(operator))
                    operator_idx = idx
                elif ldap_filter[idx] == "(":
                    raise ValueError(f"Unescaped parenthesis:{idx}: {ldap_filter[idx:]}")
                else:
                    # Sub-filter content
                    subfilter_stack.append(idx)

            elif char == ")":
                # Ending filter : store it in its parent
                if subfilter_stack:
                    # criterion finished
                    start_idx = subfilter_stack.pop()
                    criterion = _parse_ldap_criteria(ldap_filter, start_idx, idx)

                    if stack:
                        top = stack.pop()
                        top.append(criterion)
                        stack.append(top)
                    else:
                        # No parent : filter contains only one criterion
                        # Make a parent to stay homogeneous
                        root = LDAPFilter(AND)
                        root.append(criterion)
                elif stack:
                    # Sub filter finished
                    ended_filter = stack.pop()
                    if not ended_filter.subfilters:
                        raise ValueError(f"Operator without filter:{idx}: {ldap_filter[idx:]}")

                    if stack:
                        top = stack.pop()
                        top.append(ended_filter)
                        stack.append(top)
                    else:
                        # End of the parse
                        root = ended_filter
                else:
                    raise ValueError(f"Too many end of parenthesis:{idx}: {ldap_filter[idx:]}")
            elif subfilter_stack:
                if char == "\\":
                    # Next character must be ignored
                    escaped = True
            elif idx != operator_idx and not char.isspace():
                raise ValueError(f"Unexpected text:{idx}: {ldap_filter[idx:]}")
        else:
            # Escaped character ignored
            escaped = False

        # Don't forget to increment...
        idx += 1

    # No root : invalid content
    if root is None:
        raise ValueError(f"Invalid filter string: {ldap_filter}")

    # Return the root of the filter
    return root.normalize()


def _set_untrusted(ldap_filter: LDAPCriteria | LDAPFilter | None) -> LDAPCriteria | LDAPFilter | None:
    """
    Marks all the criteria of a freshly parsed filter as untrusted

    :param ldap_filter: A filter nobody else holds
    :return: The given filter
    """
    if isinstance(ldap_filter, LDAPCriteria):
        ldap_filter.untrusted = True
    elif ldap_filter is not None:
        for sub_filter in ldap_filter.subfilters:
            _set_untrusted(sub_filter)
    return ldap_filter


def get_ldap_filter(
    ldap_filter: None | str | LDAPCriteria | LDAPFilter, *, untrusted: bool = False
) -> None | LDAPCriteria | LDAPFilter:
    """
    Retrieves the LDAP filter object corresponding to the given filter.
    Parses it the argument if it is an LDAPFilter instance

    A filter given by a remote caller (an HTTP API, a remote shell, a remote service)
    **must** be parsed with ``untrusted=True``: its criteria then only test the presence
    of a :class:`~pelix.security.Secret` value, whatever the operator. The parsed object
    keeps that mode wherever it is given: to the service registry, to
    ``Configuration.matches()``, or combined with other filters.

    :param ldap_filter: An LDAP filter (LDAPFilter or string)
    :param untrusted: If True, the filter comes from a remote caller
    :return: The corresponding filter, can be None
    :raise ValueError: Invalid filter string found
    :raise TypeError: Unknown filter type
    """
    if ldap_filter is None:
        return None

    if untrusted:
        # Parse a filter object again: the one of the caller must not change mode
        return _set_untrusted(_parse_ldap(ldap_filter if isinstance(ldap_filter, str) else str(ldap_filter)))

    if isinstance(ldap_filter, (LDAPFilter, LDAPCriteria)):
        # No conversion needed
        return ldap_filter
    elif is_string(ldap_filter):
        # Parse the filter
        return _parse_ldap(ldap_filter)

    # Unknown type
    raise TypeError(f"Unhandled filter type {type(ldap_filter).__name__}")


def combine_filters(filters: Iterable[Any] | None, operator: int = AND) -> None | LDAPFilter | LDAPCriteria:
    """
    Combines two LDAP filters, which can be strings or LDAPFilter objects

    :param filters: Filters to combine
    :param operator: The operator for combination
    :return: The combined filter, can be None if all filters are None
    :raise ValueError: Invalid filter string found
    :raise TypeError: Unknown filter type
    """
    if filters is None:
        return None

    if not hasattr(filters, "__iter__") or is_string(filters):
        raise TypeError("Filters argument must be iterable")

    # Remove None filters and convert others
    ldap_filters = []
    for sub_filter in filters:
        if sub_filter is None:
            # Ignore None filters
            continue

        ldap_filter = get_ldap_filter(sub_filter)
        if ldap_filter is not None:
            # Valid filter
            ldap_filters.append(ldap_filter)

    if not ldap_filters:
        # Do nothing
        return None
    elif len(ldap_filters) == 1:
        # Only one filter, return it
        return ldap_filters[0]

    new_filter = LDAPFilter(operator)
    for sub_filter in ldap_filters:
        # Direct combination
        new_filter.append(sub_filter)

    return new_filter.normalize()
