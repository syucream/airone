"""Property-based tests for attribute value validation, storage and change detection.

These complement the example-based tests in test_model_validation.py. Instead of
fixed inputs, Hypothesis generates values and checks laws that must hold for all
of them:

- validation laws: a value valid for a mandatory attribute is valid for an
  optional one, an array is valid iff every element is valid, and the size
  limit of strings is enforced on the UTF-8 byte length.
- storage laws: a value that AttributeValue.validate_attr_value accepts can be
  stored by Attribute.add_value, and get_value returns what was stored.
- change detection laws: Attribute.is_updated(v) right after add_value(v) is
  False, and is_updated agrees with whether get_value would change.

Counterexamples Hypothesis found to these laws are pinned as tests of the
current behaviour, so the suite stays green while the behaviour is decided
(see KNOWN VIOLATIONS below).
"""

import functools
import math
import os
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from django.db import transaction
from hypothesis import HealthCheck, assume, given, note, settings
from hypothesis import strategies as st

from airone.lib.drf import ExceedLimitError
from airone.lib.types import AttrType
from entity.models import EntityAttr
from entry.models import Attribute, AttributeValue, Entry
from entry.tests.models.test_model import BaseModelTest

# On CI the inputs are derived from each test instead of drawn at random, so a
# property that only fails on rare inputs cannot break an unrelated pull
# request; local runs keep exploring new inputs and saving failures.
_ON_CI = bool(os.environ.get("CI"))
PBT_SETTINGS = settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
    derandomize=_ON_CI,
    **({"database": None} if _ON_CI else {}),
)

SCALAR_TYPES = [
    AttrType.STRING,
    AttrType.TEXT,
    AttrType.NUMBER,
    AttrType.BOOLEAN,
    AttrType.DATE,
    AttrType.DATETIME,
]
ARRAY_TYPES = [AttrType.ARRAY_STRING, AttrType.ARRAY_NUMBER]

# Anything a JSON request body can carry as an attribute value.
json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(),
    lambda children: st.lists(children, max_size=3)
    | st.dictionaries(st.text(max_size=5), children, max_size=3),
    max_leaves=6,
)

# Array elements: mostly values every element type accepts, so that a single
# invalid element sits among valid ones (an independent draw rarely produces
# that mix, and it is what catches validation that stops after one element).
array_elements = st.one_of(
    st.sampled_from(["", "1", "2.5"]),
    st.integers(-5, 5),
    json_values.filter(lambda v: not isinstance(v, list)),
)

# Numbers Python's float() accepts that are not storable. Mixed into the
# strategy explicitly: st.floats() does produce them, but too rarely to rely on
# once it is one branch of a union.
special_numbers = st.sampled_from(
    [math.nan, math.inf, -math.inf, "nan", "inf", "-inf", "Infinity", "1e309"]
)

# Integers a float can represent exactly; Number values are persisted as
# str(float(value)), so larger integers cannot round-trip (see KNOWN VIOLATIONS).
exact_ints = st.integers(min_value=-(2**53), max_value=2**53)
finite_floats = st.floats(allow_nan=False, allow_infinity=False)

aware_datetimes = st.datetimes(
    min_value=datetime(1900, 1, 1),
    max_value=datetime(2200, 1, 1),
    timezones=st.sampled_from([timezone.utc, timezone(timedelta(hours=9))]),
)

# Pairs for change-detection laws. Drawing the new value independently of the
# old one almost never produces near misses (same text in another case, another
# day of the same month), which is exactly where comparison bugs hide, so the
# new value is often derived from the old one.
text_pairs = (
    st.text(min_size=1, max_size=4)
    .filter(lambda s: "\x00" not in s)
    .flatmap(
        lambda old: st.tuples(
            st.just(old),
            st.sampled_from([old, old.swapcase(), old.upper(), old.lower(), old + " ", ""])
            | st.text(max_size=4).filter(lambda s: "\x00" not in s),
        )
    )
)
number_pairs = (exact_ints | finite_floats).flatmap(
    lambda old: st.tuples(
        st.just(old),
        st.sampled_from([old, -old, old + 0.5, old + 1, None, ""]) | exact_ints | finite_floats,
    )
)
date_pairs = st.dates(min_value=date(2, 1, 1), max_value=date(9998, 12, 1)).flatmap(
    lambda old: st.tuples(
        st.just(old),
        st.just(old)
        | st.integers(-40, 40).map(lambda days: old + timedelta(days=days))
        | st.dates(),
    )
)


def _beyond_float_range(value: Any) -> bool:
    return isinstance(value, int) and abs(value) > 2**1000


class _Rollback(Exception):
    pass


def property_test(**strategies: Any) -> Callable[..., Any]:
    """Run a test method as a Hypothesis property, one DB transaction per example.

    hypothesis.extra.django.TestCase re-runs Django's per-test setup for every
    example, which collides with the fixtures BaseModelTest.setUp creates. Each
    example here runs in an atomic block that is always rolled back instead, so
    the setUp fixtures stay and examples cannot see each other's rows.
    """

    def decorator(method: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(method)
        def wrapper(self: "AttrValuePropertyTest") -> None:
            def run(**kwargs: Any) -> None:
                note("args: %r" % (kwargs,))
                try:
                    with transaction.atomic():
                        method(self, **kwargs)
                        raise _Rollback()
                except _Rollback:
                    pass

            # Every property shares this inner function, so give Hypothesis the
            # test's own name: failure reports name the test, and each test
            # keeps its own entry in the example database.
            run.__name__ = method.__name__
            run.__qualname__ = method.__qualname__
            run._hypothesis_internal_add_digest = method.__qualname__.encode()  # type: ignore[attr-defined]
            PBT_SETTINGS(given(**strategies)(run))()

        return wrapper

    return decorator


def is_valid(attr_type: int, value: Any, is_mandatory: bool = False) -> bool | str:
    """validate_attr_value as a total function: True, False or "exceed"."""
    try:
        return AttributeValue.validate_attr_value(attr_type, value, is_mandatory)[0]
    except ExceedLimitError:
        return "exceed"


class AttrValuePropertyTest(BaseModelTest):
    def setUp(self) -> None:
        super().setUp()
        self._schemas = {
            attr_type: EntityAttr.objects.create(
                name="pbt_%d" % attr_type,
                type=attr_type,
                created_user=self._user,
                parent_entity=self._entity,
            )
            for attr_type in SCALAR_TYPES + ARRAY_TYPES
        }

    def _new_attr(self, attr_type: int) -> Attribute:
        entry = Entry.objects.create(
            name="pbt-entry",
            created_user=self._user,
            schema=self._entity,
        )
        return Attribute.objects.create(
            name="pbt",
            schema=self._schemas[attr_type],
            created_user=self._user,
            parent_entry=entry,
        )

    def _stored(self, attr_type: int, value: Any) -> Attribute:
        attr = self._new_attr(attr_type)
        attr.add_value(self._user, value)
        return attr

    def _latest(self, attr: Attribute, **kwargs: Any) -> Any:
        attrv = attr.get_latest_value()
        assert attrv is not None
        return attrv.get_value(**kwargs)

    # ------------------------------------------------------------------
    # Validation laws (no storage involved)
    # ------------------------------------------------------------------

    @property_test(attr_type=st.sampled_from(SCALAR_TYPES + ARRAY_TYPES), value=json_values)
    def test_mandatory_is_stricter_than_optional(self, attr_type: int, value: Any) -> None:
        mandatory = is_valid(attr_type, value, is_mandatory=True)
        if mandatory is True:
            self.assertIs(is_valid(attr_type, value, is_mandatory=False), True)

    @property_test(
        attr_type=st.sampled_from(
            [AttrType.STRING, AttrType.TEXT, AttrType.DATE, AttrType.DATETIME] + ARRAY_TYPES
        ),
        empty=st.sampled_from(["", None, []]),
    )
    def test_mandatory_rejects_empty_values(self, attr_type: int, empty: Any) -> None:
        if attr_type & AttrType._ARRAY:
            empty = [] if empty is None else [empty] if empty == "" else empty
        self.assertIsNot(is_valid(attr_type, empty, is_mandatory=True), True)

    @property_test(
        attr_type=st.sampled_from(ARRAY_TYPES),
        values=st.lists(array_elements, max_size=4),
    )
    def test_array_is_valid_iff_every_element_is_valid(
        self, attr_type: int, values: list[Any]
    ) -> None:
        element_type = attr_type & ~AttrType._ARRAY
        expected = all(is_valid(element_type, v) is True for v in values)
        self.assertEqual(is_valid(attr_type, values), expected)

    @property_test(
        attr_type=st.sampled_from([AttrType.STRING, AttrType.TEXT]),
        char=st.characters(exclude_categories=["Cs"]),
        delta=st.integers(min_value=-4, max_value=4),
    )
    def test_string_limit_is_on_utf8_bytes(self, attr_type: int, char: str, delta: int) -> None:
        width = len(char.encode("utf-8"))
        count = AttributeValue.MAXIMUM_VALUE_SIZE // width + delta
        assume(count >= 0)
        value = char * count
        fits = len(value.encode("utf-8")) <= AttributeValue.MAXIMUM_VALUE_SIZE
        expected = True if fits else "exceed"
        self.assertEqual(is_valid(attr_type, value), expected)

    # ------------------------------------------------------------------
    # Storage laws: accepted => storable, and get_value round-trips
    # ------------------------------------------------------------------

    def _check_storable(self, attr_type: int, value: Any) -> None:
        if is_valid(attr_type, value) is not True:
            return
        attr = self._stored(attr_type, value)
        self._latest(attr)

    @property_test(value=json_values)
    def test_accepted_string_is_storable(self, value: Any) -> None:
        self._check_storable(AttrType.STRING, value)

    @property_test(value=json_values)
    def test_accepted_boolean_is_storable(self, value: Any) -> None:
        self._check_storable(AttrType.BOOLEAN, value)

    # Integers beyond float range are a known violation, pinned below.
    @property_test(value=json_values.filter(lambda v: not _beyond_float_range(v)))
    def test_accepted_number_is_storable(self, value: Any) -> None:
        self._check_storable(AttrType.NUMBER, value)

    @property_test(
        value=st.none()
        | st.text()
        | st.builds(lambda d, tail: d.isoformat() + tail, st.dates(), st.text(max_size=3))
    )
    def test_accepted_date_string_is_storable(self, value: Any) -> None:
        self._check_storable(AttrType.DATE, value)

    @property_test(value=json_values.filter(lambda v: isinstance(v, str) or v is None))
    def test_accepted_datetime_string_is_storable(self, value: Any) -> None:
        self._check_storable(AttrType.DATETIME, value)

    @property_test(
        attr_type=st.sampled_from([AttrType.STRING, AttrType.TEXT]),
        value=st.text(min_size=1, max_size=200).filter(lambda s: "\x00" not in s),
    )
    def test_string_round_trip(self, attr_type: int, value: str) -> None:
        self.assertEqual(self._latest(self._stored(attr_type, value)), value)

    @property_test(value=st.floats() | st.floats().map(str) | special_numbers)
    def test_accepted_float_is_stored_as_is(self, value: float | str) -> None:
        if is_valid(AttrType.NUMBER, value) is not True:
            return
        self.assertEqual(self._latest(self._stored(AttrType.NUMBER, value)), float(value))

    @property_test(value=exact_ints | finite_floats)
    def test_number_round_trip(self, value: int | float) -> None:
        self.assertEqual(self._latest(self._stored(AttrType.NUMBER, value)), value)

    @property_test(value=exact_ints | finite_floats)
    def test_number_string_round_trip(self, value: int | float) -> None:
        self.assertEqual(self._latest(self._stored(AttrType.NUMBER, str(value))), value)

    @property_test(value=st.booleans())
    def test_boolean_round_trip(self, value: bool) -> None:
        self.assertIs(self._latest(self._stored(AttrType.BOOLEAN, value)), value)

    @property_test(value=st.dates(min_value=date(1, 1, 1), max_value=date(9999, 12, 31)))
    def test_date_round_trip(self, value: date) -> None:
        attr = self._stored(AttrType.DATE, value.isoformat())
        self.assertEqual(self._latest(attr), value)
        self.assertEqual(self._latest(attr, serialize=True), value.isoformat())

    @property_test(value=aware_datetimes)
    def test_aware_datetime_round_trip(self, value: datetime) -> None:
        attr = self._stored(AttrType.DATETIME, value.isoformat())
        self.assertEqual(self._latest(attr), value)

    # ------------------------------------------------------------------
    # Change detection laws
    # ------------------------------------------------------------------

    def _check_resave_is_not_update(self, attr_type: int, value: Any) -> None:
        if is_valid(attr_type, value) is not True:
            return
        attr = self._stored(attr_type, value)
        self.assertFalse(attr.is_updated(value))

    @property_test(value=json_values)
    def test_resaving_string_is_not_update(self, value: Any) -> None:
        self._check_resave_is_not_update(AttrType.STRING, value)

    @property_test(value=json_values)
    def test_resaving_boolean_is_not_update(self, value: Any) -> None:
        self._check_resave_is_not_update(AttrType.BOOLEAN, value)

    @property_test(value=exact_ints | finite_floats | st.text())
    def test_resaving_number_is_not_update(self, value: Any) -> None:
        self._check_resave_is_not_update(AttrType.NUMBER, value)

    @property_test(value=st.dates().map(date.isoformat))
    def test_resaving_date_is_not_update(self, value: str) -> None:
        self._check_resave_is_not_update(AttrType.DATE, value)

    @property_test(value=aware_datetimes.map(datetime.isoformat))
    def test_resaving_aware_datetime_is_not_update(self, value: str) -> None:
        self._check_resave_is_not_update(AttrType.DATETIME, value)

    def _check_is_updated_matches_change(self, attr_type: int, old: Any, new: Any) -> None:
        attr = self._stored(attr_type, old)
        before = self._latest(attr)
        updated = attr.is_updated(new)
        attr.add_value(self._user, new)
        after = self._latest(attr)
        note("before=%r after=%r is_updated=%r" % (before, after, updated))
        self.assertEqual(updated, before != after)

    @property_test(pair=text_pairs)
    def test_string_is_updated_iff_value_changes(self, pair: tuple[str, str]) -> None:
        self._check_is_updated_matches_change(AttrType.STRING, *pair)

    @property_test(pair=number_pairs)
    def test_number_is_updated_iff_value_changes(self, pair: tuple[Any, Any]) -> None:
        old, new = pair
        self._check_is_updated_matches_change(AttrType.NUMBER, old, new)

    @property_test(old=st.booleans(), new=st.booleans())
    def test_boolean_is_updated_iff_value_changes(self, old: bool, new: bool) -> None:
        self._check_is_updated_matches_change(AttrType.BOOLEAN, old, new)

    @property_test(pair=date_pairs)
    def test_date_is_updated_iff_value_changes(self, pair: tuple[date, date]) -> None:
        old, new = pair
        self._check_is_updated_matches_change(AttrType.DATE, old.isoformat(), new.isoformat())

    @property_test(
        old=aware_datetimes.map(datetime.isoformat), new=aware_datetimes.map(datetime.isoformat)
    )
    def test_aware_datetime_is_updated_iff_value_changes(self, old: str, new: str) -> None:
        self._check_is_updated_matches_change(AttrType.DATETIME, old, new)

    # ------------------------------------------------------------------
    # KNOWN VIOLATIONS
    #
    # Hypothesis found these counterexamples to the laws above; the strategies
    # above leave them out. Each test pins the current behaviour on the shrunk
    # counterexample, so that a fix (or a different failure) makes it fail
    # loudly. Once a behaviour is fixed, delete its test here and widen the
    # strategy of the corresponding law instead.
    # ------------------------------------------------------------------

    def test_known_falsy_non_string_dates_pass_validation_but_cannot_be_stored(self) -> None:
        # validate_attr_value only parses truthy values, so these are accepted;
        # add_value then raises TypeError (via API v2: 202 Accepted and the edit
        # job ends in ERROR).
        for attr_type in [AttrType.DATE, AttrType.DATETIME]:
            for value in [[], {}, 0]:
                with self.subTest(attr_type=attr_type, value=value):
                    self.assertIs(is_valid(attr_type, value), True)
                    with self.assertRaises(TypeError):
                        self._stored(attr_type, value)

    def test_known_huge_integers_pass_validation_but_cannot_be_stored(self) -> None:
        # Integers are accepted as-is, but add_value stores str(float(value)),
        # which raises OverflowError beyond ~1.8e308.
        self.assertIs(is_valid(AttrType.NUMBER, 10**400), True)
        with self.assertRaises(OverflowError):
            self._stored(AttrType.NUMBER, 10**400)

    def test_known_large_integers_lose_precision(self) -> None:
        # Spec question rather than a crash: Number is stored as a float string.
        self.assertEqual(self._latest(self._stored(AttrType.NUMBER, 2**53 + 1)), 2**53)

    def test_known_resaving_naive_datetime_is_an_update(self) -> None:
        # A stored naive datetime comes back timezone-aware, so it never compares
        # equal to the input and every save adds a history entry.
        attr = self._stored(AttrType.DATETIME, "2000-01-01T00:00:00")
        self.assertTrue(attr.is_updated("2000-01-01T00:00:00"))

    def test_known_array_reorder_and_duplicates_are_not_updates(self) -> None:
        # ARRAY_STRING compares only the length and membership; ARRAY_NUMBER
        # compares sorted lists. get_value keeps insertion order, so these
        # changes are silently dropped.
        cases = [
            (AttrType.ARRAY_STRING, ["a", "b"], ["b", "a"]),
            (AttrType.ARRAY_STRING, ["a", "b"], ["a", "a"]),
            (AttrType.ARRAY_NUMBER, [1, 2], [2, 1]),
        ]
        for attr_type, old, new in cases:
            with self.subTest(old=old, new=new):
                attr = self._stored(attr_type, old)
                self.assertFalse(attr.is_updated(new))
