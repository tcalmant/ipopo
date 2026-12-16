#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
LDAP filter parser tests

:author: Thomas Calmant
"""

import inspect
import sys
import unittest
from collections.abc import Callable, Iterable
from typing import Any, cast
from unittest import mock

import pelix.ldapfilter
from pelix.ldapfilter import LDAPCriteria, get_ldap_filter
from pelix.security import AUDIT_SECRET_REVEAL, Secret

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

# ------------------------------------------------------------------------------


def applyTest(self: unittest.TestCase, filters: dict[str, tuple[Iterable[Any], ...]], key: str) -> None:
    """
    Applies a list of tests according to the given dictionary

    Dictionary format: filter -> ([True, results], [False, results])

    @param filters: A filters test dictionary
    @param key: The key to use in the property dictionary
    """
    props = {}

    for filter_str, tests in filters.items():
        ldap_filter = get_ldap_filter(filter_str)
        self.assertIsNotNone(ldap_filter, f"{filter_str} is a valid filter")
        assert ldap_filter is not None

        for good in tests[0]:
            props[key] = good
            self.assertTrue(ldap_filter.matches(props), f"Filter '{ldap_filter}' should match {props}")

        for bad in tests[1]:
            props[key] = bad
            self.assertFalse(ldap_filter.matches(props), f"Filter '{ldap_filter}' should not match {props}")


# ------------------------------------------------------------------------------


class LDAPUtilitiesTest(unittest.TestCase):
    """
    Tests for LDAP utility methods
    """

    def testComparator2str(self) -> None:
        """
        Tests comparator2str()
        """
        for comparator in ("=", "<", "<=", ">", ">=", "=", "~="):
            # Parse a criteria with that comparator
            ldap_filter = cast(LDAPCriteria, get_ldap_filter(f"(a{comparator}1)"))

            # Get the string version of the parsed comparator
            str_comparator = pelix.ldapfilter.comparator2str(ldap_filter.comparator)

            self.assertEqual(
                str_comparator,
                comparator,
                f"Bad string for comparator '{comparator}': '{str_comparator}'",
            )

        # Invalid comparators
        for comparator in (None, str, "", 0):
            str_comparator = pelix.ldapfilter.comparator2str(comparator)  # type: ignore
            self.assertEqual(
                str_comparator,
                "??",
                f"Bad string for comparator '{comparator}': '{str_comparator}'",
            )

    def testOperator2str(self) -> None:
        """
        Tests operator2str()
        """
        operators = {pelix.ldapfilter.AND: "&", pelix.ldapfilter.OR: "|", pelix.ldapfilter.NOT: "!"}

        for operator, str_operator in operators.items():
            conv_operator = pelix.ldapfilter.operator2str(operator)
            self.assertEqual(
                str_operator,
                conv_operator,
                f"Invalid operator conversion '{str_operator}': '{conv_operator}'",
            )

        for operator in (None, str, int, "", "AND", "OR", "NOT", 42):
            conv_operator = pelix.ldapfilter.operator2str(operator)  # type: ignore
            self.assertEqual(
                "<unknown>",
                conv_operator,
                f"Invalid operator conversion '{operator}': '{conv_operator}'",
            )

    def testEscapeLDAP(self) -> None:
        """
        Tests escape_LDAP() and unescape_LDAP()

        Tested values from :
        https://www.owasp.org/index.php/Preventing_LDAP_Injection_in_Java
        """
        # Tested values: normal -> escaped
        tested_values = {
            None: None,
            # Empty string -> Empty string
            "": "",
            # No escape needed
            "Helloé": "Helloé",
            # Sharp escape
            "# Helloé": "\\# Helloé",
            # Space escapes
            " Helloé": "\\ Helloé",
            "Helloé ": "Helloé\\ ",
            "Hello é": "Hello é",
            # Only spaces
            "   ": "\\  \\ ",
            # Complex
            ' Hello\\ + , "World" ; ': '\\ Hello\\\\ \\+ \\, \\"World\\" \\;\\ ',
        }

        for normal, escaped in tested_values.items():
            # Escape
            ldap_escape = pelix.ldapfilter.escape_LDAP(normal)
            self.assertEqual(escaped, ldap_escape, f"Invalid escape '{ldap_escape}' should be '{escaped}'")

            # Un-escape
            ldap_unescape = pelix.ldapfilter.unescape_LDAP(ldap_escape)
            self.assertEqual(
                normal, ldap_unescape, f"Invalid unescape '{ldap_unescape}' should be '{normal}'"
            )

    def testEscapeLDAPStar(self) -> None:
        """
        Tests escape_LDAP() and unescape_LDAP() symmetry with stars
        """
        for normal, escaped in (
            ("*", "\\*"),
            ("spec*", "spec\\*"),
            ("a*b*c", "a\\*b\\*c"),
            ("a\\*", "a\\\\\\*"),
            ("(*)", "\\(\\*\\)"),
        ):
            ldap_escape = pelix.ldapfilter.escape_LDAP(normal)
            self.assertEqual(escaped, ldap_escape, f"Invalid escape '{ldap_escape}' should be '{escaped}'")
            self.assertEqual(normal, pelix.ldapfilter.unescape_LDAP(ldap_escape))

            # An escaped value must be matched literally, whatever it contains
            ldap_filter = get_ldap_filter(f"(value={ldap_escape})")
            assert ldap_filter is not None
            self.assertTrue(ldap_filter.matches({"value": normal}), f"{ldap_filter} should match {normal}")
            self.assertFalse(ldap_filter.matches({"value": normal + "x"}))

    def testParseCriteria(self) -> None:
        """
        Tests the _parse_ldap_criteria() method
        """
        # Invalid criteria / incomplete operators
        for invalid in ("test 12", "=12", "test=", "test~12", "test~"):
            self.assertRaises(ValueError, pelix.ldapfilter._parse_ldap_criteria, invalid)

        # Escape test (avoid the first test)
        value = "a=2 tes\\ t\\==1\\ 2\\~"
        criteria = pelix.ldapfilter._parse_ldap_criteria(value, 4, len(value))
        self.assertEqual(criteria.name, "tes t=", "Escaped name not correctly parsed")
        self.assertEqual(criteria.value, "1 2~", "Escaped value not correctly parsed")

        # Invalid test range
        test_str = "test=1"
        self.assertRaises(ValueError, pelix.ldapfilter._parse_ldap_criteria, test_str, -1, len(test_str))

        self.assertRaises(
            ValueError, pelix.ldapfilter._parse_ldap_criteria, test_str, len(test_str) - 1, len(test_str) - 2
        )

    def testParseLDAP(self) -> None:
        """
        Tests the _parse_ldap method
        """
        # Empty filters
        for empty in (None, "", "   "):
            self.assertEqual(pelix.ldapfilter._parse_ldap(empty), None, "Empty filter: must return None")  # type: ignore

        # Invalid filters
        for invalid in ("(", "(test", "(|(test=True)(test=False))))", "(test)", "((test=1)(test2=1))"):
            self.assertRaises(ValueError, pelix.ldapfilter._parse_ldap, invalid)

        # Criteria parsing
        criteria = pelix.ldapfilter.LDAPCriteria("test", True, pelix.ldapfilter._comparator_eq)
        self.assertEqual(
            pelix.ldapfilter._parse_ldap(str(criteria)), criteria, f"Incorrect result: {criteria}"
        )

        # Filter parsing
        ldap_filter = pelix.ldapfilter.LDAPFilter(pelix.ldapfilter.AND)
        sub_filter = pelix.ldapfilter.LDAPFilter(pelix.ldapfilter.OR)
        sub_filter_2 = pelix.ldapfilter.LDAPFilter(pelix.ldapfilter.NOT)
        sub_filter_2.subfilters.append(criteria)
        sub_filter.subfilters.append(sub_filter_2)
        sub_filter.subfilters.append(criteria)
        ldap_filter.subfilters.append(sub_filter)
        ldap_filter.subfilters.append(criteria)

        criteria_2 = pelix.ldapfilter.LDAPCriteria("te st=", True, pelix.ldapfilter._comparator_eq)
        ldap_filter.subfilters.append(criteria_2)

        self.assertEqual(
            pelix.ldapfilter._parse_ldap(str(ldap_filter)),
            ldap_filter.normalize(),
            f"Incorrect result: {ldap_filter}",
        )

    def testParseLDAPRFC1960(self) -> None:
        """
        Tests that the parser follows RFC 1960: a single filter, nothing outside the parentheses or between
        the sub-filters, no operator without sub-filter
        """
        for invalid in (
            # Second top-level filter
            "(a=1)(b=2)",
            "(a=1)  (b=2)",
            "(&(a=1)(b=2))(c=3)",
            # Text outside the filter
            "xyz(a=1)",
            "(a=1)xyz",
            "(a=1)\\",
            # Text between the sub-filters, repeated operator
            "(&(a=1)junk(b=2))",
            "(&(a=1)(b=2)junk)",
            "(&junk(a=1))",
            "(!x(a=1))",
            "(&&(a=1))",
            # Operator without sub-filter
            "(&)",
            "(|)",
            "(!)",
            "(& )",
            "(&(&))",
            "(&(a=1)(|))",
            # Unescaped opening parenthesis in a criterion
            "(a=1\\)(b=2)",
            "(a=1(b=2)",
            "(&(a=1(b=2))",
            "((a=1)",
            "((a=1))",
            "( (a=1))",
            "(&((a=1))",
            "(a(b=1)",
        ):
            with self.subTest(invalid=invalid):
                self.assertRaises(ValueError, pelix.ldapfilter._parse_ldap, invalid)
                self.assertRaises(ValueError, get_ldap_filter, invalid)

        for text, expected in (
            ("(a=1)", "(a=1)"),
            ("  (a=1)  ", "(a=1)"),
            ("(a=1)\n", "(a=1)"),
            ("(& (a=1) (b=2) )", "(&(a=1)(b=2))"),
            ("( & (a=1) (b=2) )", "(&(a=1)(b=2))"),
            ("(&\n(a=1)\n(b=2)\n)", "(&(a=1)(b=2))"),
            ("(&(a=1)(|(b=2)(!(c=3))))", "(&(a=1)(|(b=2)(!(c=3))))"),
            # Pelix extensions and tolerance inside a criterion
            ("(a<1)", "(a<1)"),
            ("(a>1)", "(a>1)"),
            ("(a~=x*)", "(a~=x*)"),
            ("( a = 1 )", "(a=1)"),
            ("(a==1)", "(a=1)"),
            ("(a=\\(x\\))", "(a=\\(x\\))"),
            ("(a=1\\(b)", "(a=1\\(b)"),
            ("(a=\\(1\\))", "(a=\\(1\\))"),
        ):
            with self.subTest(text=text):
                self.assertEqual(str(get_ldap_filter(text)), expected)

    def testParseLDAPDepth(self) -> None:
        """
        Tests the nesting limit of the parser
        """
        nested = pelix.ldapfilter._MAX_DEPTH
        for depth, valid in ((nested, True), (nested + 1, False), (5000, False)):
            with self.subTest(depth=depth):
                text = "(!" * depth + "(a=1)" + ")" * depth
                if valid:
                    ldap_filter = get_ldap_filter(text, untrusted=True)
                    assert ldap_filter is not None
                    self.assertEqual(str(ldap_filter), text)
                    self.assertEqual(ldap_filter.matches({"a": "1"}), depth % 2 == 0)
                else:
                    self.assertRaises(ValueError, get_ldap_filter, text)

    def testParseLDAPDuplicates(self) -> None:
        """
        Tests that the duplicates are removed without comparing the sub-filters one by one
        """
        many = "".join(f"(!(a={i}))" for i in range(50))
        for text, size in (
            (f"(&{many})", 50),
            (f"(&{many}{many})", 50),
            (f"(&(|{many}(b=1))(|(b=1){many}))", 51),
        ):
            with (
                self.subTest(text=text),
                mock.patch.object(pelix.ldapfilter.LDAPFilter, "__eq__", side_effect=AssertionError),
                mock.patch.object(pelix.ldapfilter.LDAPCriteria, "__eq__", side_effect=AssertionError),
            ):
                ldap_filter = get_ldap_filter(text)
                assert isinstance(ldap_filter, pelix.ldapfilter.LDAPFilter)
                self.assertEqual(len(ldap_filter.subfilters), size)

    def testCombine(self) -> None:
        """
        Tests the combine_filters() method
        """
        # Standard case
        criterias = [get_ldap_filter("(test=True)"), get_ldap_filter("(test2=False)")]

        for operator in (pelix.ldapfilter.AND, pelix.ldapfilter.OR):
            ldap_filter = pelix.ldapfilter.combine_filters(criterias, operator)

            assert isinstance(ldap_filter, pelix.ldapfilter.LDAPFilter)
            self.assertEqual(ldap_filter.operator, operator, "Invalid operator")
            self.assertEqual(len(ldap_filter.subfilters), 2, "Invalid count of sub filters")

            for criteria in criterias:
                self.assertIn(criteria, ldap_filter.subfilters, "A criteria is missing in the result")

        # No filter given
        for empty in (None, [], (), (None, None, None)):
            self.assertIsNone(
                pelix.ldapfilter.combine_filters(empty),
                "Can't combine an empty list of filters",
            )

        # Invalid types
        for invalid in ("Filters", get_ldap_filter("(!(test=True))")):
            self.assertRaises(TypeError, pelix.ldapfilter.combine_filters, invalid)

        ldap_filter_1 = get_ldap_filter("(test=True)")
        ldap_filter_2 = pelix.ldapfilter.LDAPFilter(pelix.ldapfilter.AND)

        # Unique filter in result
        self.assertIs(
            pelix.ldapfilter.combine_filters((None, ldap_filter_1)),
            ldap_filter_1,
            "The result of combine must be minimal",
        )

        self.assertIs(
            pelix.ldapfilter.combine_filters((ldap_filter_1, ldap_filter_2)),
            ldap_filter_1,
            "The result of combine must be minimal",
        )

    def testGetLdapFilter(self) -> None:
        """
        Tests the get_ldap_filter() method
        """
        # Simple parsing / re-parsing test
        for str_filter, filter_type in (
            ("(|(test=True)(test2=False))", pelix.ldapfilter.LDAPFilter),
            ("(test=True)", pelix.ldapfilter.LDAPCriteria),
        ):
            ldap_filter = get_ldap_filter(str_filter)
            assert isinstance(ldap_filter, filter_type)

            self.assertEqual(str(ldap_filter), str_filter, "Invalid parsing")
            self.assertIs(
                get_ldap_filter(ldap_filter),
                ldap_filter,
                "get_ldap_filter should return the given object.",
            )

        # Empty filters
        for empty in (None, "", "   "):
            self.assertIsNone(get_ldap_filter(empty), "Empty filter should return None")

        # Invalid types
        for invalid in (1, [], {}):
            self.assertRaises(TypeError, get_ldap_filter, invalid)


# ------------------------------------------------------------------------------


class LDAPCriteriaTest(unittest.TestCase):
    """
    Tests for the LDAP criteria behavior
    """

    def testInit(self) -> None:
        """
        Tests __init__() behavior on invalid values
        """
        for name in (None, "", "name"):
            for value in (None, "", "value", 0):
                for comparator in (None, True, lambda x: True):
                    # name must be a non-empty string; value must not be None;
                    # comparator must be a callable function/method.
                    invalid = (
                        not name
                        or value is None
                        or value == ""
                        or not (inspect.isfunction(comparator) or inspect.ismethod(comparator))
                    )
                    if invalid:
                        self.assertRaises(ValueError, pelix.ldapfilter.LDAPCriteria, name, value, comparator)
                    else:
                        # All values are OK
                        criteria = pelix.ldapfilter.LDAPCriteria(name, value, comparator)  # type: ignore
                        self.assertEqual(name, criteria.name, "Name modified")
                        self.assertEqual(value, criteria.value, "Value modified")
                        self.assertTrue(
                            inspect.ismethod(criteria.comparator) or inspect.isfunction(criteria.comparator),
                            "Invalid comparator accepted",
                        )

    def testRepr(self) -> None:
        """
        Tests repr() -> eval() transformation
        """
        # String filter: no spaces between operators nor operands
        # => allows direct str() results tests
        str_criteria = "(test=False)"

        # Make the filter
        criteria = get_ldap_filter(str_criteria)
        assert isinstance(criteria, pelix.ldapfilter.LDAPCriteria)

        # Assert strings representations are equals
        self.assertEqual(str_criteria, str(criteria))

        # Conversion
        repr_criteria = repr(criteria)
        self.assertIn(str_criteria, repr_criteria, "The representation must contain the criteria string")

        # Evaluation
        eval_filter = eval(repr_criteria)

        # Equality based on the string form
        self.assertEqual(str_criteria, str(eval_filter), "Invalid evaluation")

    def testEq(self) -> None:
        """
        Tests the LDAPFilter objects equality
        """
        # Some filter
        str_filter = "(&(test=False)(test2=True))"
        ldap_filter = get_ldap_filter(str_filter)

        # Test with other values
        self.assertNotEqual(ldap_filter, None, "Filter is not equal to None")
        self.assertEqual(ldap_filter, ldap_filter, "Filter is not self-equal")
        self.assertNotEqual(
            pelix.ldapfilter.LDAPFilter(pelix.ldapfilter.NOT),
            pelix.ldapfilter.LDAPCriteria("test", 123, pelix.ldapfilter._comparator_approximate),
            "Invalid equality (type)",
        )

        # Tests order must not provide a different filter
        str_filter_2 = "(&(test2 = True)(test = False))"
        ldap_filter_2 = get_ldap_filter(str_filter_2)
        self.assertEqual(ldap_filter, ldap_filter_2, "Filters are not equal")

        # Inequality check
        self.assertNotEqual(ldap_filter, get_ldap_filter("(test2=true)"), "Invalid equality (type)")
        self.assertNotEqual(get_ldap_filter("(test2=true)"), ldap_filter, "Invalid equality (type, reverse)")

        self.assertNotEqual(
            ldap_filter, get_ldap_filter("(&(test=False)(test2=True)(test3=1))"), "Invalid equality (size)"
        )
        self.assertNotEqual(
            get_ldap_filter("(&(test=False)(test2=True)(test3=1))"),
            ldap_filter,
            "Invalid equality (size, reverse)",
        )

        self.assertNotEqual(
            ldap_filter, get_ldap_filter("(&(test1=False)(test2=True))"), "Invalid equality (sub-filter)"
        )
        self.assertNotEqual(
            get_ldap_filter("(&(test1=False)(test2=True))"),
            ldap_filter,
            "Invalid equality (sub-filter, reverse)",
        )

        self.assertNotEqual(
            ldap_filter, get_ldap_filter("(|(test=False)(test2=True))"), "Invalid equality (operator)"
        )
        self.assertNotEqual(
            get_ldap_filter("(|(test=False)(test2=True))"),
            ldap_filter,
            "Invalid equality (operator, reverse)",
        )

    def testNormalize(self) -> None:
        """
        Tests the normalize() method
        """
        criteria = get_ldap_filter("(test=True)")
        assert criteria is not None
        self.assertIs(criteria, criteria.normalize(), "Criteria.normalize() must return itself")

    def testEmptyCriteria(self) -> None:
        """
        Empty filter test
        """
        self.assertIsNone(get_ldap_filter(None), "None filter must return None")
        self.assertIsNone(get_ldap_filter(""), "Empty filter must return None")
        self.assertIsNone(get_ldap_filter(" "), "Trimmed filter must return None")

    def testSimpleCriteria(self) -> None:
        """
        Simple boolean filter test
        """
        props: dict[str, Any] = {}

        ldap_filter = get_ldap_filter("(valid=True)")
        self.assertIsNotNone(ldap_filter, "Filter should not be None")
        assert ldap_filter is not None

        # Test with a single property
        props["valid"] = True
        self.assertTrue(ldap_filter.matches(props), f"Filter '{ldap_filter}' should match {props}")

        props["valid"] = False
        self.assertFalse(ldap_filter.matches(props), f"Filter '{ldap_filter}' should not match {props}")

        # Test the ignorance of other properties
        props["valid2"] = True
        self.assertFalse(ldap_filter.matches(props), f"Filter '{ldap_filter}' should not match {props}")

        props["valid"] = "True"
        self.assertTrue(ldap_filter.matches(props), f"Filter '{ldap_filter}' should match {props}")

    def testZeroValueCriteria(self) -> None:
        """
        Tests that a criteria with 0 as value is correctly parsed and matched.
        """
        props: dict[str, Any] = {}

        # Parsed filter
        ldap_filter = get_ldap_filter("(count=0)")
        self.assertIsNotNone(ldap_filter, "Filter '(count=0)' should not be None")
        assert ldap_filter is not None

        props["count"] = 0
        self.assertTrue(ldap_filter.matches(props), f"Filter '{ldap_filter}' should match {props}")

        props["count"] = "0"
        self.assertTrue(ldap_filter.matches(props), f"Filter '{ldap_filter}' should match {props}")

        props["count"] = 1
        self.assertFalse(ldap_filter.matches(props), f"Filter '{ldap_filter}' should not match {props}")

        # Direct construction with 0 integer
        criteria = pelix.ldapfilter.LDAPCriteria("count", 0, pelix.ldapfilter._comparator_eq)
        self.assertEqual(criteria.value, 0, "Criteria value must be 0")

        # Direct construction with False boolean
        criteria_false = pelix.ldapfilter.LDAPCriteria("flag", False, pelix.ldapfilter._comparator_eq)
        self.assertEqual(criteria_false.value, False, "Criteria value must be False")

        # Direct construction with empty list
        criteria_list = pelix.ldapfilter.LDAPCriteria("items", [], pelix.ldapfilter._comparator_eq)
        self.assertEqual(criteria_list.value, [], "Criteria value must be []")

        # None value is not allowed
        self.assertRaises(
            ValueError,
            pelix.ldapfilter.LDAPCriteria,
            "count",
            None,
            pelix.ldapfilter._comparator_eq,
        )

    def testPresenceCriteria(self) -> None:
        """
        Test the presence filter
        """
        props: dict[str, Any] = {}

        ldap_filter = get_ldap_filter("(valid=*)")
        self.assertIsNotNone(ldap_filter, "Filter should not be None")
        assert ldap_filter is not None

        # Missing value
        self.assertFalse(ldap_filter.matches(props), f"Filter '{ldap_filter}' should not match {props}")

        # Still missing
        props["valid2"] = True
        self.assertFalse(ldap_filter.matches(props), f"Filter '{ldap_filter}' should not match {props}")

        # Value present
        props["valid"] = True
        self.assertTrue(ldap_filter.matches(props), f"Filter '{ldap_filter}' should match {props}")

        props["valid"] = False
        self.assertTrue(ldap_filter.matches(props), f"Filter '{ldap_filter}' should match {props}")

        # Some other type
        props["valid"] = "1234"
        self.assertTrue(ldap_filter.matches(props), f"Filter '{ldap_filter}' should match {props}")

        # Empty values
        for empty in ("", [], ()):
            props["valid"] = empty
            self.assertFalse(ldap_filter.matches(props), f"Filter '{ldap_filter}' should not match {props}")

    def testStarCriteria(self) -> None:
        """
        Tests the star/joker filter on strings
        """
        filters: dict[str, tuple[Iterable[Any], ...]] = {}
        # Simple string test
        filters["(string=after*)"] = (("after", "after1234"), ("1324after", "before", "After"))

        filters["(string=*before)"] = (("before", "1234before"), ("after", "before1234"), "Before")

        filters["(string=*middle*)"] = (("middle", "aaamiddle1234", "middle456", "798middle"), ("miDDle",))

        filters["(string=*mi*ed*)"] = (("mixed", "mixed1234", "798mixed", "mi O_O ed"), ("Mixed",))

        # The anchored parts must be found even if they appear earlier in the
        # tested value (requires back-tracking)
        filters["(string=a*b)"] = (("ab", "axb", "abzb", "aXbXb"), ("a", "b", "ba", "abz"))

        filters["(string=*end)"] = (("end", "xend", "xendend"), ("ends", "endx"))

        # Prefix and suffix must not overlap: "ab*b" needs at least "abb"
        filters["(string=ab*b)"] = (("abb", "abzb"), ("ab", "b", "abz"))

        # List test
        filters["(string=*li*ed*)"] = ((["listed"], ["toto", "aaaliXed123"]), ([], ["LixeD"], ["toto"]))

        applyTest(self, filters, "string")

        # Direct call test
        self.assertFalse(
            pelix.ldapfilter._comparator_star("T*ue", True), "String star can't be compared to other values"
        )

        self.assertTrue(pelix.ldapfilter._comparator_star("T*ue", "True"), "String star test failure")

        # A wildcard matches a line break, and the prefix and the suffix don't overlap
        for pattern, value, expected in (
            ("a*c", "a\nc", True),
            ("a*", "a\n", True),
            ("*", "\n", True),
            ("*", "", True),
            ("ab*ba", "aba", False),
            ("ab*ba", "abba", True),
            ("ab*ba", "abXba", True),
            ("*a*", "", False),
            ("a**b", "ab", True),
        ):
            with self.subTest(pattern=pattern, value=value):
                self.assertIs(pelix.ldapfilter._comparator_star(pattern, value), expected)

        # Many wildcards must not backtrack (a regular expression takes minutes here)
        for count in (9, 20, 50):
            with self.subTest(wildcards=count):
                pattern = "*".join(["a"] * count) + "*b"
                self.assertFalse(pelix.ldapfilter._comparator_star(pattern, "a" * 1000))
                self.assertTrue(pelix.ldapfilter._comparator_star(pattern, "a" * 1000 + "b"))
                self.assertFalse(pelix.ldapfilter._comparator_star(pattern, "a" * (count - 1) + "b"))

    def testEscapedStarCriteria(self) -> None:
        """
        Tests that an escaped star is a literal character, not a wildcard
        """
        filters: dict[str, tuple[Iterable[Any], ...]] = {}

        # Literal star only
        filters["(string=spec\\*)"] = (
            ("spec*", ["other", "spec*"]),
            ("spec", "specXYZ", "spec**", ["specX"]),
        )

        # Literal star vs. presence
        filters["(string=\\*)"] = (("*", ["*"]), ("", "a", "**", True, []))
        filters["(string=*)"] = (("*", "a", "**", True), ("", []))

        # Mix of literal stars and wildcards
        filters["(string=a\\*b*c)"] = (("a*bc", "a*bXYc", "a*b*c"), ("abc", "aXbc", "a*b", "aXbXc"))
        filters["(string=*\\**)"] = (("*", "a*", "*b", "a*b"), ("", "ab"))

        # Escaped backslash followed by a wildcard
        filters["(string=a\\\\*)"] = (("a\\", "a\\b"), ("a", "ab", "a*"))

        # Other escapes are still handled in patterns
        filters["(string=\\(*\\))"] = (("()", "(a)"), ("(a", "a)"))

        applyTest(self, filters, "string")

        # Approximate comparison
        filters = {
            "(string~=SPEC\\*)": (("spec*", "Spec*", ["SPEC*"]), ("spec", "specX")),
            "(string~=A\\**)": (("a*", "A*b"), ("ab", "a")),
        }
        applyTest(self, filters, "string")

        # Parsed comparators
        for str_filter, comparator in (
            ("(string=\\*)", pelix.ldapfilter._comparator_eq),
            ("(string=spec\\*)", pelix.ldapfilter._comparator_eq),
            ("(string~=spec\\*)", pelix.ldapfilter._comparator_approximate),
            ("(string=*)", pelix.ldapfilter._comparator_presence),
            ("(string=spec*)", pelix.ldapfilter._comparator_star),
            ("(string=a\\*b*c)", pelix.ldapfilter._comparator_star),
        ):
            criteria = get_ldap_filter(str_filter)
            assert isinstance(criteria, LDAPCriteria)
            self.assertIs(criteria.comparator, comparator, f"Invalid comparator for {str_filter}")

        # Literal value stored for non-pattern comparators
        criteria = get_ldap_filter("(string=spec\\*)")
        assert isinstance(criteria, LDAPCriteria)
        self.assertEqual(criteria.value, "spec*")

    def testStarRoundTrip(self) -> None:
        """
        Tests that str() keeps wildcards and re-escapes literal stars
        """
        for str_filter in (
            "(string=*)",
            "(string=\\*)",
            "(string=spec*)",
            "(string=spec\\*)",
            "(string=*mid*)",
            "(string=a\\*b*c)",
            "(string=a\\\\*)",
            "(string~=*test*)",
            "(string~=test\\*)",
            "(&(objectClass=spec\\*)(|(name=a*)(name=\\*)))",
        ):
            ldap_filter = get_ldap_filter(str_filter)
            assert ldap_filter is not None
            self.assertEqual(str_filter, str(ldap_filter), "Invalid string form")

            # Re-parsing must give the same filter
            self.assertEqual(ldap_filter, get_ldap_filter(str(ldap_filter)), "Invalid re-parsing")

        # Combined filters keep the semantics of their parts
        combined = pelix.ldapfilter.combine_filters(["(objectClass=spec\\*)", "(name=a*)"])
        assert combined is not None
        self.assertEqual(combined, get_ldap_filter(str(combined)))
        self.assertTrue(combined.matches({"objectClass": "spec*", "name": "abc"}))
        self.assertFalse(combined.matches({"objectClass": "specXYZ", "name": "abc"}))

        # Direct construction of a pattern criterion
        criteria = LDAPCriteria("string", "a\\*b*", pelix.ldapfilter._comparator_star)
        self.assertEqual("(string=a\\*b*)", str(criteria))
        self.assertTrue(criteria.matches({"string": "a*bc"}))
        self.assertFalse(criteria.matches({"string": "aXbc"}))

    def testEscapedSpecification(self) -> None:
        """
        Tests a filter built from an escaped specification name containing a star
        """
        spec = "some.spec*"
        str_filter = f"(objectClass={pelix.ldapfilter.escape_LDAP(spec)})"
        ldap_filter = get_ldap_filter(str_filter)
        assert ldap_filter is not None

        self.assertTrue(ldap_filter.matches({"objectClass": [spec]}))
        self.assertTrue(ldap_filter.matches({"objectClass": ["other", spec]}))
        self.assertFalse(ldap_filter.matches({"objectClass": ["some.spec"]}))
        self.assertFalse(ldap_filter.matches({"objectClass": ["some.specXYZ"]}))
        self.assertFalse(ldap_filter.matches({"objectClass": ["some.spec.Other"]}))

    def testListCriteria(self) -> None:
        """
        Test the presence filter on lists
        """
        filters: dict[str, tuple[Iterable[Any], ...]] = {}
        filters["(list=toto)"] = (
            (["toto"], ["titi", "toto"], ["toto", "titi"], ["titi", "toto", "tutu"]),
            ([], ["titi"], ["*toto*"]),
        )

        applyTest(self, filters, "list")

    def testInequalityCriteria(self) -> None:
        """
        Test the inequality operators
        """
        filters: dict[str, tuple[Iterable[Any], ...]] = {}
        filters["(id<10)"] = (("-10", -10, 0, 9), (10, 11, "12"))
        filters["(id<=10)"] = (("-10", -10, 0, 9, 10), (11, "12"))
        filters["(id>=10)"] = ((10, 11, "12"), ("-10", -10, 0, 9))
        filters["(id>10)"] = ((11, "12"), ("-10", -10, 0, 9, 10))

        applyTest(self, filters, "id")

        # Direct call test (for other cases)
        self.assertTrue(pelix.ldapfilter._comparator_gt("13", 14.0), "Integer/Float comparison error")
        self.assertTrue(pelix.ldapfilter._comparator_gt("13.0", 14.0), "Float/Float comparison error")
        self.assertTrue(pelix.ldapfilter._comparator_gt("13.0", 14), "Float/Integer comparison error")

        self.assertTrue(pelix.ldapfilter._comparator_lt("13", 12.0), "Integer/Float comparison error")
        self.assertTrue(pelix.ldapfilter._comparator_lt("13.0", 12.0), "Float/Float comparison error")
        self.assertTrue(pelix.ldapfilter._comparator_lt("13.0", 12), "Float/Integer comparison error")

        self.assertFalse(pelix.ldapfilter._comparator_gt("13.0", 14 + 1j), "Float/Complex comparison error")
        self.assertFalse(pelix.ldapfilter._comparator_gt("13", 14 + 1j), "Integer/Complex comparison error")
        self.assertFalse(pelix.ldapfilter._comparator_gt("13.0 + 1j", 14), "Complex/Integer comparison error")
        self.assertFalse(pelix.ldapfilter._comparator_gt("13.0 + 1j", 14.0), "Complex/Float comparison error")

        self.assertFalse(pelix.ldapfilter._comparator_lt("13.0", 12 + 1j), "Float/Complex comparison error")
        self.assertFalse(pelix.ldapfilter._comparator_lt("13", 12 + 1j), "Integer/Complex comparison error")
        self.assertFalse(pelix.ldapfilter._comparator_lt("13.0 + 1j", 12), "Complex/Integer comparison error")
        self.assertFalse(pelix.ldapfilter._comparator_lt("13.0 + 1j", 12.0), "Complex/Float comparison error")

    def testApproximateCriteria(self) -> None:
        """
        Tests the approximate criteria
        """
        filters: dict[str, tuple[Iterable[Any], ...]] = {}

        # Simple string test
        filters["(string~=aBc)"] = (("abc", "ABC", "aBc", "Abc"), ("bac", "aDc"))

        # Simple list test
        filters["(string~=dEf)"] = ((["abc", "def"], ["DEF"]), ([], ["aBc"]))

        # Star test
        filters["(string~=*test*)"] = ((["bigTest", "def"], "test", "TEST42"), ([], ["aBc"], "T3st"))

        applyTest(self, filters, "string")

        # Direct call test (for other cases)
        self.assertFalse(pelix.ldapfilter._comparator_approximate("test", None), "Invalid None test result")

        self.assertTrue(
            pelix.ldapfilter._comparator_approximate("test", ["Test", 12]), "Invalid list test result"
        )

    def testSecretCriteria(self) -> None:
        """
        A secret matches as its value would, without raising the reveal audit event,
        except in an untrusted filter, which only tests its presence
        """
        reveals: list[Any] = []
        # Audit hooks can't be removed: this one records in a list only this test reads
        sys.addaudithook(lambda event, args: reveals.append(args) if event == AUDIT_SECRET_REVEAL else None)

        props = {"t": Secret("hunter2"), "n": Secret(42), "l": Secret(["a", "b"]), "p": "public"}
        for ldap_filter, expected, untrusted_expected in (
            ("(t=hunter2)", True, False),
            ("(t=hunter3)", False, False),
            ("(t=hun*)", True, False),
            ("(t=*ter*)", True, False),
            ("(t=x*)", False, False),
            ("(t~=HUNTER2)", True, False),
            ("(t>=hunter1)", True, False),
            ("(t<=hunter1)", False, False),
            ("(n=42)", True, False),
            ("(n>=40)", True, False),
            ("(n<40)", False, False),
            ("(l=b)", True, False),
            ("(t=*)", True, True),
            ("(t=\\2a\\2a\\2a)", False, False),
            ("(!(t=hunter2))", False, True),
            ("(&(p=pub*)(t=*))", True, True),
            ("(p=public)", True, True),
        ):
            with self.subTest(ldap_filter=ldap_filter):
                self.assertEqual(get_ldap_filter(ldap_filter).matches(props), expected)
                untrusted = get_ldap_filter(ldap_filter, untrusted=True)
                assert untrusted is not None
                self.assertEqual(untrusted.matches(props), untrusted_expected)

                # Combined with a trusted filter, or parsed again from an object
                combined = pelix.ldapfilter.combine_filters(["(p=*)", untrusted])
                assert combined is not None
                self.assertEqual(combined.matches(props), untrusted_expected)
                trusted = get_ldap_filter(ldap_filter)
                again = get_ldap_filter(trusted, untrusted=True)
                assert again is not None and trusted is not None
                self.assertEqual(again.matches(props), untrusted_expected)
                self.assertEqual(trusted.matches(props), expected)

        self.assertEqual(reveals, [])

    def testUntrustedEquality(self) -> None:
        """
        A trusted criterion is never equal to its untrusted twin, so that removing the duplicates
        keeps both
        """
        trusted = get_ldap_filter("(t=1)")
        untrusted = get_ldap_filter("(t=1)", untrusted=True)
        self.assertNotEqual(trusted, untrusted)
        self.assertNotEqual(untrusted, trusted)
        self.assertEqual(untrusted, get_ldap_filter("(t=1)", untrusted=True))
        self.assertEqual(trusted, get_ldap_filter("(t=1)"))

        # Fewer and more than the children up to which a linear scan is used
        for extra in ((), ("(a=1)", "(b=1)", "(c=1)")):
            with self.subTest(extra=extra):
                and_filter = pelix.ldapfilter.LDAPFilter(pelix.ldapfilter.AND)
                for child in (trusted, untrusted, trusted, untrusted, *map(get_ldap_filter, extra)):
                    assert child is not None
                    and_filter.append(child)

                normalized = and_filter.normalize()
                assert isinstance(normalized, pelix.ldapfilter.LDAPFilter)
                self.assertEqual(len(normalized.subfilters), 2 + len(extra))
                self.assertEqual(
                    sorted(
                        c.untrusted
                        for c in normalized.subfilters
                        if isinstance(c, LDAPCriteria) and c.name == "t"
                    ),
                    [False, True],
                )


# ------------------------------------------------------------------------------


class LDAPFilterTest(unittest.TestCase):
    """
    Tests for the LDAP filter behavior
    """

    def testInit(self) -> None:
        """
        Tests __init__() behavior on invalid values
        """
        # WARNING: don't test True, as True == 1 in Python
        for value in (None, "", -1, {}, lambda x: True):
            self.assertRaises(ValueError, pelix.ldapfilter.LDAPFilter, value)

        for operator in (pelix.ldapfilter.AND, pelix.ldapfilter.OR, pelix.ldapfilter.NOT):
            ldap_filter = pelix.ldapfilter.LDAPFilter(operator)
            self.assertEqual(ldap_filter.operator, operator, "Operator modified")
            self.assertEqual(len(ldap_filter.subfilters), 0, "Filter not empty after init")

    def testRepr(self) -> None:
        """
        Test repr() -> eval() transformation
        """
        # String filter: no spaces between operators nor operands
        # => allows direct str() results tests
        str_filter = "(&(test=False)(test2=True))"

        # Make the filter
        ldap_filter = get_ldap_filter(str_filter)
        assert ldap_filter is not None

        # Assert strings representations are equals
        self.assertEqual(str_filter, str(ldap_filter))

        # Conversion
        repr_filter = repr(ldap_filter)
        self.assertIn(str_filter, repr_filter, "The representation must contain the filter string")

        # Evaluation
        eval_filter = eval(repr_filter)

        # Equality based on the string form
        self.assertEqual(str_filter, str(eval_filter), "Invalid evaluation")

        # Match test
        for test_value in (True, False):
            for test2_value in (True, False):
                for test3_value in (None, True, False, 42, "string"):
                    properties = {"test": test_value, "test2": test2_value, "test3": test3_value}

                    self.assertEqual(
                        ldap_filter.matches(properties),
                        eval_filter.matches(properties),
                        f"Different result found for {properties}",
                    )

    def testEq(self) -> None:
        """
        Tests the LDAPFilter objects equality
        """
        # Some filter
        str_filter = "(&(test=False)(test2=True))"
        ldap_filter = get_ldap_filter(str_filter)

        # Test with other values
        self.assertNotEqual(ldap_filter, None, "Filter is not equal to None")
        self.assertEqual(ldap_filter, ldap_filter, "Filter is not self-equal")
        self.assertNotEqual(
            pelix.ldapfilter.LDAPFilter(pelix.ldapfilter.NOT),
            pelix.ldapfilter.LDAPCriteria("test", 123, pelix.ldapfilter._comparator_approximate),
            "Invalid equality (type)",
        )

        # Tests order must not provide a different filter
        str_filter_2 = "(&(test2=True)(test=False))"
        ldap_filter_2 = get_ldap_filter(str_filter_2)
        self.assertEqual(ldap_filter, ldap_filter_2, "Filters are not equal")

        # Inequality check
        self.assertNotEqual(ldap_filter, get_ldap_filter("(test2=true)"), "Invalid equality (type)")

        self.assertNotEqual(
            ldap_filter, get_ldap_filter("(&(test=False)(test2=True)(test3=1))"), "Invalid equality (size)"
        )

        self.assertNotEqual(
            ldap_filter, get_ldap_filter("(&(test1=False)(test2=True))"), "Invalid equality (sub-filter)"
        )

        self.assertNotEqual(
            ldap_filter, get_ldap_filter("(|(test=False)(test2=True))"), "Invalid equality (operator)"
        )

    def testAppend(self) -> None:
        """
        Tests the filter append() method
        """
        # "And" operator
        ldap_filter = pelix.ldapfilter.LDAPFilter(pelix.ldapfilter.AND)

        # Add a "normal" value
        criteria = get_ldap_filter("(test=True)")
        assert criteria is not None
        ldap_filter.append(criteria)
        self.assertEqual(len(ldap_filter.subfilters), 1, "Criteria not added")

        # Add invalid values
        for invalid_value in (None, "(test=False)", "(|(test=True)(test2=False))"):
            self.assertRaises(TypeError, ldap_filter.append, invalid_value)

        # Special case: 'Not' operator
        ldap_filter = pelix.ldapfilter.LDAPFilter(pelix.ldapfilter.NOT)
        ldap_filter.append(criteria)

        # No more value must be accepted
        self.assertRaises(ValueError, ldap_filter.append, criteria)

    def testNormalize(self) -> None:
        """
        Tests the normalize() method
        """
        # Empty filter
        for operator in (pelix.ldapfilter.AND, pelix.ldapfilter.OR, pelix.ldapfilter.NOT):
            self.assertEqual(
                pelix.ldapfilter.LDAPFilter(operator).normalize(),
                None,
                "Empty filter normalized form must be None",
            )

        # Standard filter
        ldap_filter = get_ldap_filter("(|(test=True)(test2=False))")
        assert ldap_filter is not None
        self.assertIs(ldap_filter.normalize(), ldap_filter, "Normalized filter must return itself")

        criteria = get_ldap_filter("(test=True)")
        assert criteria is not None

        # 'Not' Filter with 1 child
        ldap_filter = pelix.ldapfilter.LDAPFilter(pelix.ldapfilter.NOT)
        ldap_filter.append(criteria)
        self.assertIs(ldap_filter.normalize(), ldap_filter, "'Not' filter with 1 child must return itself")

        # 'Not' filter of an empty filter: kept, and matches nothing
        empty_not = pelix.ldapfilter.LDAPFilter(pelix.ldapfilter.NOT)
        empty_not.append(pelix.ldapfilter.LDAPFilter(pelix.ldapfilter.AND))
        parent = pelix.ldapfilter.LDAPFilter(pelix.ldapfilter.AND)
        parent.append(criteria)
        parent.append(empty_not)
        self.assertIs(parent.normalize(), parent)
        self.assertEqual(parent.subfilters, [criteria, empty_not])
        self.assertFalse(parent.matches({"test": True}))

        # 'And', 'Or' filter
        for operator in (pelix.ldapfilter.AND, pelix.ldapfilter.OR):
            ldap_filter = pelix.ldapfilter.LDAPFilter(operator)
            ldap_filter.append(criteria)
            self.assertEqual(
                ldap_filter.normalize(), criteria, "'And' or 'Or' with 1 child must return the child"
            )

        # Sub-class keeping the normalize() of LDAPFilter, alone or nested
        class SubFilter(pelix.ldapfilter.LDAPFilter):
            pass

        sub_filter = SubFilter(pelix.ldapfilter.OR)
        sub_filter.append(criteria)
        sub_filter.append(get_ldap_filter("(test2=False)"))
        parent = pelix.ldapfilter.LDAPFilter(pelix.ldapfilter.AND)
        parent.append(sub_filter)
        parent.append(criteria)
        for ldap_filter in (sub_filter, parent):
            with self.subTest(ldap_filter=ldap_filter):
                self.assertIs(ldap_filter.normalize(), ldap_filter)
                self.assertEqual(len(ldap_filter.subfilters), 2)

    def testNormalizeDuplicates(self) -> None:
        """
        Tests that the removal of the duplicates of normalize() (set based above 3 children) gives the
        same result as the linear scan
        """
        eq = pelix.ldapfilter._comparator_eq
        lt = pelix.ldapfilter._comparator_lt
        crit = LDAPCriteria

        def nested(*names: str) -> pelix.ldapfilter.LDAPFilter:
            sub = pelix.ldapfilter.LDAPFilter(pelix.ldapfilter.OR)
            for name in names:
                sub.append(crit(name, "x", eq))
            return sub

        def negate(child: Any) -> pelix.ldapfilter.LDAPFilter:
            sub = pelix.ldapfilter.LDAPFilter(pelix.ldapfilter.NOT)
            sub.append(child)
            return sub

        cases: dict[str, Callable[[], list[Any]]] = {
            "duplicates among plain criteria": lambda: [
                crit("a", "1", eq),
                crit("b", "2", eq),
                crit("a", "1", eq),
                crit("c", "3", eq),
                crit("b", "2", eq),
            ],
            "same name, different comparators": lambda: [
                crit("a", "1", eq),
                crit("a", "1", lt),
                crit("a", "1", eq),
                crit("a", "2", eq),
                crit("a", "1", lt),
            ],
            "non-str values": lambda: [
                crit("a", 1, eq),
                crit("a", True, eq),
                crit("a", 1.0, eq),
                crit("a", "1", eq),
                crit("a", 1, eq),
                crit("a", "1", eq),
                crit("a", True, eq),
            ],
            "nested filter duplicated": lambda: [
                crit("a", "1", eq),
                nested("b", "c"),
                crit("d", "4", eq),
                nested("c", "b"),
                nested("b", "c"),
            ],
            "plain and nested mixed": lambda: [
                nested("a"),
                crit("a", "x", eq),
                crit("b", "2", eq),
                nested("b", "c"),
                crit("a", "x", eq),
                crit("b", "2", eq),
            ],
            "nested NOT duplicated": lambda: [
                negate(crit("a", "1", eq)),
                negate(nested("b", "c")),
                negate(crit("a", "1", eq)),
                negate(nested("c", "b")),
                negate(crit("a", 1, eq)),
            ],
            "no duplicate": lambda: [crit(name, "1", eq) for name in "abcde"],
            "all duplicates": lambda: [crit("a", "1", eq) for _ in range(6)],
        }

        for name, make_children in cases.items():
            for operator in (pelix.ldapfilter.AND, pelix.ldapfilter.OR):
                with self.subTest(case=name, operator=operator):
                    # Expected: the linear scan
                    expected: list[Any] = []
                    for child in make_children():
                        norm_child = child.normalize()
                        if norm_child is not None and norm_child not in expected:
                            expected.append(norm_child)

                    ldap_filter = pelix.ldapfilter.LDAPFilter(operator)
                    for child in make_children():
                        ldap_filter.append(child)
                    self.assertGreater(len(ldap_filter.subfilters), 3)

                    result = ldap_filter.normalize()
                    self.assertEqual(ldap_filter.subfilters, expected)
                    # Order is preserved
                    self.assertEqual([repr(c) for c in ldap_filter.subfilters], [repr(c) for c in expected])
                    if len(expected) == 1:
                        # A single child replaces its parent
                        self.assertIs(result, ldap_filter.subfilters[0])
                    else:
                        self.assertIs(result, ldap_filter)

    def testNot(self) -> None:
        """
        Tests the NOT operator
        """
        filters: dict[str, tuple[Iterable[Any], ...]] = {}

        filters["(test=False)"] = ((False, [False], [True, False]), (True, [True], "1123", 1, 0))

        filters["(!(test=False))"] = ((True, [True], "1123", 1, 0), (False, [False], [True, False]))

        # Simple cases
        applyTest(self, filters, "test")

        # NOT handles only one operand
        self.assertRaises(ValueError, get_ldap_filter, "(!(test=True)(test2=False))")

    def testAnd(self) -> None:
        """
        Tests the AND operator
        """
        props = {}
        ldap_filter = get_ldap_filter("(&(test=True)(test2=False))")
        assert ldap_filter is not None

        # Valid
        props["test"] = True
        props["test2"] = False
        self.assertTrue(ldap_filter.matches(props), f"Filter '{ldap_filter}' should match {props}")

        # Invalid...
        props["test"] = False
        props["test2"] = False
        self.assertFalse(ldap_filter.matches(props), f"Filter '{ldap_filter}' should not match {props}")

        props["test"] = False
        props["test2"] = True
        self.assertFalse(ldap_filter.matches(props), f"Filter '{ldap_filter}' should not match {props}")

        props["test"] = True
        props["test2"] = True
        self.assertFalse(ldap_filter.matches(props), f"Filter '{ldap_filter}' should not match {props}")

    def testOr(self) -> None:
        """
        Tests the OR operator
        """
        props = {}
        ldap_filter = get_ldap_filter("(|(test=True)(test2=False))")
        assert ldap_filter is not None

        # Valid ...
        props["test"] = True
        props["test2"] = False
        self.assertTrue(ldap_filter.matches(props), f"Filter '{ldap_filter}' should match {props}")

        props["test"] = False
        props["test2"] = False
        self.assertTrue(ldap_filter.matches(props), f"Filter '{ldap_filter}' should match {props}")

        props["test"] = True
        props["test2"] = True
        self.assertTrue(ldap_filter.matches(props), f"Filter '{ldap_filter}' should match {props}")

        # Invalid...
        props["test"] = False
        props["test2"] = True
        self.assertFalse(ldap_filter.matches(props), f"Filter '{ldap_filter}' should not match {props}")


# ------------------------------------------------------------------------------

if __name__ == "__main__":
    unittest.main()
