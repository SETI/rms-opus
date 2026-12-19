"""Tests for search-URL parsing and for the SQL each kind of search clause builds.

These are the unit tests for `url_to_search_params` and the clause builders
beneath it -- the code that turns a user-readable OPUS URL into a query. They
need the database because the parsing consults the parameter-info tables the
import writes.

These tests require the following volumes, imported in this order:
COISS_2002,COISS_2008,COISS_2111,COUVIS_0002,GO_0017,VGISS_6210,VGISS_8201,
HSTI1_2003
"""

import logging
from collections.abc import Mapping
from typing import Any
from unittest import TestCase

import pytest
from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.http import Http404, QueryDict
from django.test import RequestFactory

from opus_app.apps.search.models import Mult, ObsGeneral
from opus_app.apps.search.views import (
    api_normalize_input,
    api_string_search_choices,
    construct_query_string,
    get_longitude_query,
    get_range_query,
    get_string_query,
    set_user_search_number,
    url_to_search_params,
)
from opus_app.apps.tools.import_constants import mult_field_id

from ..brand import ON_MYSQL, restart_user_searches_ids, transaction_isolation
from ._broken_requests import request_without_get, request_without_meta


def _longitude_params(expected: list[float]) -> list[float]:
    """Return the parameters of a longitude clause as the connection's brand binds them.

    The clause's parameters are pairs, the longitude searched and its half-width. MySQL
    binds each pair once; PostgreSQL's expression for the angular distance uses its
    target twice, so each pair is bound as the target, the target again and the half-width.
    """
    if ON_MYSQL:
        return expected
    return [
        value for i in range(0, len(expected), 2) for value in (expected[i], *expected[i : i + 2])
    ]


def _mult_id(param_qualified_name: str, value: str) -> int:
    """Return the id of a mult field's row holding a value.

    A field without ``mult_options`` numbers its values as the importers meet them, and
    importers running at once meet them in no fixed order, so a test reads such an id
    rather than writing it down.
    """
    return Mult.objects.get(field_id=mult_field_id(param_qualified_name), value=value).id


class SearchTests(TestCase):
    """Search-URL parsing, and the SQL each kind of search clause builds."""

    def _empty_user_searches(self) -> None:
        """Delete every stored search and its results.

        A search records itself in `user_searches` and its results in `search_results`,
        so leaving either behind would let one test answer another's query. The count is
        checked first because the common case is an already-empty table, and the counter
        is reset because the tests expect the first search registered to be number 1.

        It also empties the Django cache and builds the request factory these tests
        call the views with, because `setUp` calls this instead of doing either.
        """
        cursor = connection.cursor()
        sql = 'SELECT COUNT(*) FROM user_searches'  # Check first for efficiency
        cursor.execute(sql)
        results = cursor.fetchall()
        if int(results[0][0]) != 0:
            cursor.execute('DELETE FROM search_results')
            cursor.execute('DELETE FROM user_searches')
            restart_user_searches_ids(cursor)
        cache.clear()
        self.factory = RequestFactory()

    def setUp(self) -> None:
        """Turn off fault injection and error logging for one test.

        The `OPUS_FAKE_*` knobs are turned all the way up by other tests and are global,
        so every suite resets them; a suite that did not would see its own API calls
        fail at random.

        It also calls `_empty_user_searches`, which clears the rows a search leaves
        behind and builds this suite's request factory.
        """
        settings.OPUS_FAKE_API_DELAYS = 0
        settings.OPUS_FAKE_SERVER_ERROR404_PROBABILITY = 0
        settings.OPUS_FAKE_SERVER_ERROR500_PROBABILITY = 0
        self._empty_user_searches()
        self.maxDiff = None
        logging.disable(logging.ERROR)

    def _assert_sql(self, sql: str | None, expected: str | None) -> None:
        """Assert the SQL text a builder returned.

        MySQL's text is the one `expected` is written in, so it is compared whole. The
        text of PostgreSQL's quoting and operators is pinned by the unit tests in
        `tests/`, so there it is only required to be a statement fragment when MySQL's
        is, and to be None when MySQL's is.
        """
        if ON_MYSQL or expected is None:
            self.assertEqual(sql, expected)
        else:
            self.assertIsInstance(sql, str)
            self.assertTrue(sql)

    def tearDown(self) -> None:
        """Restore logging after one test."""
        logging.disable(logging.NOTSET)

    def _search_params(
        self,
        request_get: Mapping[str, str],
        *,
        allow_errors: bool = False,
        allow_regex_errors: bool = False,
        return_slugs: bool = False,
        pretty_results: bool = False,
        allow_empty: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Parse a query string, requiring that it parsed.

        `url_to_search_params` answers None for both halves when it cannot parse a
        query, so a test that goes on to index the result is asserting that this
        query did parse. Stating that once here is what lets those tests read the
        result directly; the tests that expect the None call the view itself.

        The mode flags are repeated rather than forwarded as ``**kwargs`` so that
        they keep their names: under ``**kwargs`` a misspelled flag would type-check
        at every call site and only fail when the test ran. The cost of repeating
        them is that the defaults are pinned here too, so a changed default in
        `url_to_search_params` would not reach these tests; a changed *name* still
        fails immediately, at the forwarding call below.

        Parameters:
            request_get: The query string to parse.
            allow_errors: Keep going past a value that cannot be parsed, marking
                that slug None instead of failing the whole query.
            allow_regex_errors: Keep going past a malformed regular expression.
            return_slugs: Key the result by slug, one value each, rather than by
                qualified column name with a list per clause.
            pretty_results: Return each value as the text it formats to rather than
                as a number or a list.
            allow_empty: Keep a search term that has neither a min nor a max
                value, which is what building a UI search widget needs.

        Returns:
            The selections and the extras, both known to be present.
        """
        selections, extras = url_to_search_params(
            request_get,
            allow_errors=allow_errors,
            allow_regex_errors=allow_regex_errors,
            return_slugs=return_slugs,
            pretty_results=pretty_results,
            allow_empty=allow_empty,
        )
        assert selections is not None
        assert extras is not None
        return selections, extras

        ##################################################
        ######### api_normalize_input UNIT TESTS #########
        ##################################################

    def test__api_normalize_input_no_request(self) -> None:
        "[test_search.py] api_normalize_input: no request"
        with self.assertRaisesRegex(
            Http404, r'Internal error \(No request was provided\) for /__api/normalizeinput.json'
        ):
            api_normalize_input(None)

    def test__api_normalize_input_no_meta(self) -> None:
        "[test_search.py] api_normalize_input: no META"
        request = request_without_meta(self.factory, '/__api/normalizeinput.json')
        with self.assertRaisesRegex(
            Http404, r'Internal error \(No request was provided\) for /__api/normalizeinput.json'
        ):
            api_normalize_input(request)

    def test__api_normalize_input_no_get(self) -> None:
        "[test_search.py] api_normalize_input: no GET"
        request = request_without_get(self.factory, '/__api/normalizeinput.json')
        with self.assertRaisesRegex(
            Http404, r'Internal error \(No request was provided\) for /__api/normalizeinput.json'
        ):
            api_normalize_input(request)

            ########################################################
            ######### api_string_search_choices UNIT TESTS #########
            ########################################################

    def test__api_string_search_choices_no_request(self) -> None:
        "[test_search.py] api_string_search_choices: no request"
        with self.assertRaisesRegex(
            Http404,
            r'Internal error \(No request was provided\) for /__api/stringsearchchoices/slug.json',
        ):
            api_string_search_choices(None, 'slug')

    def test__api_string_search_choices_no_meta(self) -> None:
        "[test_search.py] api_string_search_choices: no META"
        request = request_without_meta(self.factory, '/__api/stringsearchchoices/bundleid.json')
        with self.assertRaisesRegex(
            Http404,
            r'Internal error \(No request was provided\) for /__api/stringsearchchoices/slug.json',
        ):
            api_string_search_choices(request, 'slug')

    def test__api_string_search_choices_no_get(self) -> None:
        "[test_search.py] api_string_search_choices: no GET"
        request = request_without_get(self.factory, '/__api/stringsearchchoices/bundleid.json')
        with self.assertRaisesRegex(
            Http404,
            r'Internal error \(No request was provided\) for /__api/stringsearchchoices/slug.json',
        ):
            api_string_search_choices(request, 'slug')

            ###################################################
            ######### url_to_search_params UNIT TESTS #########
            ###################################################

    ####################
    ### TIME PARSING ###
    ####################

    def test__url_to_search_params_times_yd(self) -> None:
        "[test_search.py] url_to_search_params: date parsing in YYYY-DDD format oldslug"
        # Using old slug name
        q = QueryDict('timesec1=2000-023T06:00:00&timesec2=2000-024T06:00:00')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.time1': [1879232.0], 'obs_general.time2': [1965632.0]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.time': ['any']}
        units_expected = {'obs_general.time': ['ymdhms']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_times_yd_any(self) -> None:
        "[test_search.py] url_to_search_params: date parsing in YYYY-DDD format any"
        q = QueryDict('time1=2000-023T06:00:00&time2=2000-024T06:00:00&qtype-time=any')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.time1': [1879232.0], 'obs_general.time2': [1965632.0]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.time': ['any']}
        units_expected = {'obs_general.time': ['ymdhms']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_times_yd_all(self) -> None:
        "[test_search.py] url_to_search_params: date parsing in YYYY-DDD format all"
        q = QueryDict('time1=2000-023T06:00:00&time2=2000-024T06:00:00&qtype-time=all')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.time1': [1879232.0], 'obs_general.time2': [1965632.0]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.time': ['all']}
        units_expected = {'obs_general.time': ['ymdhms']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_times_yd_only(self) -> None:
        "[test_search.py] url_to_search_params: date parsing in YYYY-DDD format only"
        q = QueryDict('time1=2000-023T06:00:00&time2=2000-024T06:00:00&qtype-time=only')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.time1': [1879232.0], 'obs_general.time2': [1965632.0]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.time': ['only']}
        units_expected = {'obs_general.time': ['ymdhms']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_times_ymd(self) -> None:
        "[test_search.py] url_to_search_params: date parsing in YYYY-MM-DD format"
        # Using old slug name
        q = QueryDict('timesec1=2000-01-23T06:00:00&timesec2=2000-01-24T06:00:00')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.time1': [1879232.0], 'obs_general.time2': [1965632.0]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.time': ['any']}
        units_expected = {'obs_general.time': ['ymdhms']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_times_expanded(self) -> None:
        "[test_search.py] url_to_search_params: date parsing in YYYY MMM DD format"
        q = QueryDict('time1=2000+JAN+23+6:00:00&time2=2000+January+24+6:00:00')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.time1': [1879232.0], 'obs_general.time2': [1965632.0]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.time': ['any']}
        units_expected = {'obs_general.time': ['ymdhms']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_times_expanded_2(self) -> None:
        "[test_search.py] url_to_search_params: date parsing in YYYY/MM/DD format"
        q = QueryDict('time1=2000/1/23+06:00:00.000&time2=2000/01/24+06:00')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.time1': [1879232.0], 'obs_general.time2': [1965632.0]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.time': ['any']}
        units_expected = {'obs_general.time': ['ymdhms']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_times_multi_1(self) -> None:
        "[test_search.py] url_to_search_params: date parsing multi 1"
        # Using old slug name
        q = QueryDict('time1_1=2000-01-23T06:00:00&time2_1=2000-01-24T06:00:00')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.time1': [1879232.0], 'obs_general.time2': [1965632.0]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.time': ['any']}
        units_expected = {'obs_general.time': ['ymdhms']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_times_multi_2(self) -> None:
        "[test_search.py] url_to_search_params: date parsing multi 2"
        # Using old slug name
        q = QueryDict(
            'time1=2000-01-23T06:00:00&time2=2000-01-24T06:00:00&time1_2=2000-01-24T06:00:01'
        )
        (selections, extras) = self._search_params(q)
        sel_expected = {
            'obs_general.time1': [1879232.0, 1965633.0],
            'obs_general.time2': [1965632.0, None],
        }
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.time': ['any', 'any']}
        units_expected = {'obs_general.time': ['ymdhms', 'ymdhms']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_times_multi_3(self) -> None:
        "[test_search.py] url_to_search_params: date parsing multi 3 oldslug"
        # Using old slug name
        q = QueryDict(
            'timesec1=2000-01-23T06:00:00&timesec2=2000-01-24T06:00:00&timesec1_2=2000-01-24T06:00:01&timesec2_2=2000-01-24T06:00:02'
        )
        (selections, extras) = self._search_params(q)
        sel_expected = {
            'obs_general.time1': [1879232.0, 1965633.0],
            'obs_general.time2': [1965632.0, 1965634.0],
        }
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.time': ['any', 'any']}
        units_expected = {'obs_general.time': ['ymdhms', 'ymdhms']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_times_multi_4(self) -> None:
        "[test_search.py] url_to_search_params: date parsing multi 4 all/only"
        # Using old slug name
        q = QueryDict(
            'time1=2000-01-23T06:00:00&time2=2000-01-24T06:00:00&time1_2=2000-01-24T06:00:01&time2_2=2000-01-24T06:00:02&qtype-time=all&qtype-time_2=only'
        )
        (selections, extras) = self._search_params(q)
        sel_expected = {
            'obs_general.time1': [1879232.0, 1965633.0],
            'obs_general.time2': [1965632.0, 1965634.0],
        }
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.time': ['all', 'only']}
        units_expected = {'obs_general.time': ['ymdhms', 'ymdhms']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_times_multi_4_bad_case(self) -> None:
        "[test_search.py] url_to_search_params: date parsing multi 4 all/only"
        # Using old slug name
        q = QueryDict(
            'time1=2000-01-23T06:00:00&time2=2000-01-24T06:00:00&time1_2=2000-01-24T06:00:01&time2_2=2000-01-24T06:00:02&qtype-time=AlL&qtype-time_2=ONly'
        )
        (selections, extras) = self._search_params(q)
        sel_expected = {
            'obs_general.time1': [1879232.0, 1965633.0],
            'obs_general.time2': [1965632.0, 1965634.0],
        }
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.time': ['all', 'only']}
        units_expected = {'obs_general.time': ['ymdhms', 'ymdhms']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_times_multi_5(self) -> None:
        "[test_search.py] url_to_search_params: date parsing multi 5 none/only"
        # Using old slug name
        q = QueryDict(
            'time1=2000-01-23T06:00:00&time2=2000-01-24T06:00:00&time1_2=2000-01-24T06:00:01&time2_2=2000-01-24T06:00:02&qtype-time_2=only'
        )
        (selections, extras) = self._search_params(q)
        sel_expected = {
            'obs_general.time1': [1879232.0, 1965633.0],
            'obs_general.time2': [1965632.0, 1965634.0],
        }
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.time': ['any', 'only']}
        units_expected = {'obs_general.time': ['ymdhms', 'ymdhms']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_times_multi_6(self) -> None:
        "[test_search.py] url_to_search_params: date parsing multi 6 only/none"
        # Using old slug name
        q = QueryDict(
            'time1=2000-01-23T06:00:00&time2=2000-01-24T06:00:00&time1_20=2000-01-24T06:00:01&time2_20=2000-01-24T06:00:02&qtype-time=only'
        )
        (selections, extras) = self._search_params(q)
        sel_expected = {
            'obs_general.time1': [1879232.0, 1965633.0],
            'obs_general.time2': [1965632.0, 1965634.0],
        }
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.time': ['only', 'any']}
        units_expected = {'obs_general.time': ['ymdhms', 'ymdhms']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_times_multi_7(self) -> None:
        "[test_search.py] url_to_search_params: date parsing multi 7"
        # Using old slug name
        q = QueryDict(
            'time1_1=&time2_2=&time1_3=2000-01-24T06:00:00&time2_3=2000-01-24T06:00:00&qtype-time_1=only'
        )
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.time1': [1965632.0], 'obs_general.time2': [1965632.0]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.time': ['any']}
        units_expected = {'obs_general.time': ['ymdhms']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_times_multi_8(self) -> None:
        "[test_search.py] url_to_search_params: date parsing multi 8"
        # Using old slug name
        q = QueryDict('time1_1=&time2_2=&time1_3=2000-01-24T06:00:00&time2_3=&qtype-time_3=only')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.time1': [1965632.0], 'obs_general.time2': [None]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.time': ['only']}
        units_expected = {'obs_general.time': ['ymdhms']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_times_bad(self) -> None:
        "[test_search.py] url_to_search_params: bad date format"
        q = QueryDict('time1=2000 XXX 01')
        (selections, _extras) = url_to_search_params(q)
        self.assertIsNone(selections)

    def test__url_to_search_params_times_bad_2(self) -> None:
        "[test_search.py] url_to_search_params: bad date format #2"
        q = QueryDict('time1=2000/13/23+06:00:00')
        (selections, _extras) = url_to_search_params(q)
        self.assertIsNone(selections)

    def test__url_to_search_params_times_bad_3(self) -> None:
        "[test_search.py] url_to_search_params: bad date format #3"
        q = QueryDict('time1=2000-')
        (selections, _extras) = url_to_search_params(q)
        self.assertIsNone(selections)

    def test__url_to_search_params_times_bad_4(self) -> None:
        "[test_search.py] url_to_search_params: bad date format #4"
        q = QueryDict('time1=06:00:00')
        (selections, _extras) = url_to_search_params(q)
        self.assertIsNone(selections)

    def test__url_to_search_params_times_bad_qtype(self) -> None:
        "[test_search.py] url_to_search_params: bad qtype"
        q = QueryDict('time1=2000-023T06:00:00&time2=2000-024T06:00:00&qtype-time=contains')
        (selections, _extras) = url_to_search_params(q)
        self.assertIsNone(selections)

    def test__url_to_search_params_times_bad_qtype_2(self) -> None:
        "[test_search.py] url_to_search_params: bad qtype 2"
        q = QueryDict(
            'time1=2000-023T06:00:00&time2=2000-024T06:00:00&time1_2=2000-023T06:00:00&qtype-time=fred&qtype-time_2=all'
        )
        (selections, _extras) = url_to_search_params(q)
        self.assertIsNone(selections)

    def test__url_to_search_params_times_bad_qtype_3(self) -> None:
        "[test_search.py] url_to_search_params: bad qtype slug 3"
        q = QueryDict('qtype-time1=all')
        (selections, _extras) = url_to_search_params(q)
        self.assertIsNone(selections)

    def test__url_to_search_params_times_bad_qtype_4(self) -> None:
        "[test_search.py] url_to_search_params: bad qtype slug 4"
        q = QueryDict('qtype-XXX=all')
        (selections, _extras) = url_to_search_params(q)
        self.assertIsNone(selections)

    def test__url_to_search_params_times_bad_unit_1(self) -> None:
        "[test_search.py] url_to_search_params: bad unit slug 1"
        q = QueryDict('unit-time1=secs')
        (selections, _extras) = url_to_search_params(q)
        self.assertIsNone(selections)

    def test__url_to_search_params_times_bad_clause_1(self) -> None:
        "[test_search.py] url_to_search_params: bad clause 1"
        q = QueryDict('time1_0=2000-023T06:00:00')
        (selections, _extras) = url_to_search_params(q)
        self.assertIsNone(selections)

    def test__url_to_search_params_times_bad_clause_2(self) -> None:
        "[test_search.py] url_to_search_params: bad clause 2"
        q = QueryDict('time1_-1=2000-023T06:00:00')
        (selections, _extras) = url_to_search_params(q)
        self.assertIsNone(selections)

    def test__url_to_search_params_times_bad_clause_3(self) -> None:
        "[test_search.py] url_to_search_params: bad clause 3"
        q = QueryDict('time1_XX=2000-023T06:00:00')
        (selections, _extras) = url_to_search_params(q)
        self.assertIsNone(selections)

    ####################
    ### BASIC RANGES ###
    ####################

    def test__url_to_search_params_qtype_only(self) -> None:
        "[test_search.py] url_to_search_params: range with qtype only"
        q = QueryDict('qtype-RINGGEOphase=only')
        (selections, extras) = self._search_params(q)
        sel_expected: dict[str, Any] = {}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_qtype_only_bad_slug(self) -> None:
        "[test_search.py] url_to_search_params: qtype only bad slug"
        q = QueryDict('qtype-RINGGEOphaseX=only')
        (selections, extras) = url_to_search_params(q)
        print(selections)
        print(extras)
        self.assertIsNone(selections)
        self.assertIsNone(extras)

    def test__url_to_search_params_unit_only(self) -> None:
        "[test_search.py] url_to_search_params: range with unit only"
        q = QueryDict('unit-RINGGEOphase=degrees')
        (selections, extras) = self._search_params(q)
        sel_expected: dict[str, Any] = {}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_unit_only_bad_case(self) -> None:
        "[test_search.py] url_to_search_params: range with unit only bad case"
        q = QueryDict('unit-RINGGEOphase=DeGreeS')
        (selections, extras) = self._search_params(q)
        sel_expected: dict[str, Any] = {}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_unit_only_bad_slug(self) -> None:
        "[test_search.py] url_to_search_params: unit only bad slug"
        q = QueryDict('unit-RINGGEOphaseX=only')
        (selections, extras) = url_to_search_params(q)
        print(selections)
        print(extras)
        self.assertIsNone(selections)
        self.assertIsNone(extras)

    def test__url_to_search_params_both_empty_min(self) -> None:
        "[test_search.py] url_to_search_params: range with only missing min value"
        q = QueryDict('RINGGEOphase1=')
        (selections, extras) = self._search_params(q)
        sel_expected: dict[str, Any] = {}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_both_empty_min_empty_ok(self) -> None:
        "[test_search.py] url_to_search_params: range with only missing min value allow_empty"
        q = QueryDict('RINGGEOphase1=')
        (selections, extras) = self._search_params(q, allow_empty=True)
        sel_expected = {'obs_ring_geometry.phase1': [None], 'obs_ring_geometry.phase2': [None]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['any']}
        units_expected = {'obs_ring_geometry.phase': ['degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_both_empty_max(self) -> None:
        "[test_search.py] url_to_search_params: range with only missing max value"
        q = QueryDict('RINGGEOphase2=')
        (selections, extras) = self._search_params(q)
        sel_expected: dict[str, Any] = {}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_both_empty_max_empty_ok(self) -> None:
        "[test_search.py] url_to_search_params: range with only missing max value allow_empty"
        q = QueryDict('RINGGEOphase2=')
        (selections, extras) = self._search_params(q, allow_empty=True)
        sel_expected = {'obs_ring_geometry.phase1': [None], 'obs_ring_geometry.phase2': [None]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['any']}
        units_expected = {'obs_ring_geometry.phase': ['degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_both_empty_min_max(self) -> None:
        "[test_search.py] url_to_search_params: range with both missing"
        q = QueryDict('RINGGEOphase1=&RINGGEOphase2=')
        (selections, extras) = self._search_params(q)
        sel_expected: dict[str, Any] = {}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_both_empty_min_max_empty_ok(self) -> None:
        "[test_search.py] url_to_search_params: range with both missing allow_empty"
        q = QueryDict('RINGGEOphase1=&RINGGEOphase2=')
        (selections, extras) = self._search_params(q, allow_empty=True)
        sel_expected = {'obs_ring_geometry.phase1': [None], 'obs_ring_geometry.phase2': [None]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['any']}
        units_expected = {'obs_ring_geometry.phase': ['degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_both_empty_qtype(self) -> None:
        "[test_search.py] url_to_search_params: range with both missing with qtype"
        q = QueryDict('qtype-RINGGEOphase=only')
        (selections, extras) = self._search_params(q)
        sel_expected: dict[str, Any] = {}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_both_empty_qtype_empty_ok(self) -> None:
        "[test_search.py] url_to_search_params: range with both missing with qtype allow_empty"
        q = QueryDict('qtype-RINGGEOphase=only')
        (selections, extras) = self._search_params(q, allow_empty=True)
        sel_expected = {'obs_ring_geometry.phase1': [None], 'obs_ring_geometry.phase2': [None]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['only']}
        units_expected = {'obs_ring_geometry.phase': ['degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_left_side(self) -> None:
        "[test_search.py] url_to_search_params: range with min only, max missing value"
        q = QueryDict('RINGGEOphase1=80.1&RINGGEOphase2=')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_ring_geometry.phase1': [80.1], 'obs_ring_geometry.phase2': [None]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['any']}
        units_expected = {'obs_ring_geometry.phase': ['degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_left_side_2(self) -> None:
        "[test_search.py] url_to_search_params: range with min only, max missing entirely #2"
        q = QueryDict('RINGGEOphase1=80.1')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_ring_geometry.phase1': [80.1], 'obs_ring_geometry.phase2': [None]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['any']}
        units_expected = {'obs_ring_geometry.phase': ['degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_left_side_ignore_ui_slugs(self) -> None:
        "[test_search.py] url_to_search_params: range with min only, max missing value, ignored UI slugs"
        q = QueryDict('RINGGEOphase1=80.1&widgets=fred,ethel&RINGGEOphase2=&reqno=5')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_ring_geometry.phase1': [80.1], 'obs_ring_geometry.phase2': [None]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['any']}
        units_expected = {'obs_ring_geometry.phase': ['degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_right_side(self) -> None:
        "[test_search.py] url_to_search_params: range with max only, min missing value"
        q = QueryDict('RINGGEOphase1=&RINGGEOphase2=90.5')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_ring_geometry.phase1': [None], 'obs_ring_geometry.phase2': [90.5]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['any']}
        units_expected = {'obs_ring_geometry.phase': ['degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_right_side_2(self) -> None:
        "[test_search.py] url_to_search_params: range with max only, min missing entirely"
        q = QueryDict('RINGGEOphase2=90.5')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_ring_geometry.phase1': [None], 'obs_ring_geometry.phase2': [90.5]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['any']}
        units_expected = {'obs_ring_geometry.phase': ['degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_both_side(self) -> None:
        "[test_search.py] url_to_search_params: range with both min and max"
        q = QueryDict('RINGGEOphase1=0&RINGGEOphase2=355.201')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_ring_geometry.phase1': [0.0], 'obs_ring_geometry.phase2': [355.201]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['any']}
        units_expected = {'obs_ring_geometry.phase': ['degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_both_side_any(self) -> None:
        "[test_search.py] url_to_search_params: range with qtype=any"
        q = QueryDict('RINGGEOphase1=0&RINGGEOphase2=355.201&qtype-RINGGEOphase=any')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_ring_geometry.phase1': [0.0], 'obs_ring_geometry.phase2': [355.201]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['any']}
        units_expected = {'obs_ring_geometry.phase': ['degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_both_side_all(self) -> None:
        "[test_search.py] url_to_search_params: range with qtype=all"
        q = QueryDict('RINGGEOphase1=0&RINGGEOphase2=355.201&qtype-RINGGEOphase=all')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_ring_geometry.phase1': [0.0], 'obs_ring_geometry.phase2': [355.201]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['all']}
        units_expected = {'obs_ring_geometry.phase': ['degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_both_side_only(self) -> None:
        "[test_search.py] url_to_search_params: range with qtype=only"
        q = QueryDict('RINGGEOphase1=0&RINGGEOphase2=355.201&qtype-RINGGEOphase=only')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_ring_geometry.phase1': [0.0], 'obs_ring_geometry.phase2': [355.201]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['only']}
        units_expected = {'obs_ring_geometry.phase': ['degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_range_multi_1(self) -> None:
        "[test_search.py] url_to_search_params: range multi 1"
        q = QueryDict(
            'RINGGEOphase1=0&RINGGEOphase2=355.201&RINGGEOphase1_1=10&RINGGEOphase2_1=255.201'
        )
        (selections, extras) = self._search_params(q)
        sel_expected = {
            'obs_ring_geometry.phase1': [0.0, 10.0],
            'obs_ring_geometry.phase2': [355.201, 255.201],
        }
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['any', 'any']}
        units_expected = {'obs_ring_geometry.phase': ['degrees', 'degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_range_multi_2(self) -> None:
        "[test_search.py] url_to_search_params: range multi 2"
        q = QueryDict(
            'RINGGEOphase1=0&RINGGEOphase2=355.201&RINGGEOphase1_1=10&RINGGEOphase2_2=255.201'
        )
        (selections, extras) = self._search_params(q)
        sel_expected = {
            'obs_ring_geometry.phase1': [0.0, 10.0, None],
            'obs_ring_geometry.phase2': [355.201, None, 255.201],
        }
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['any', 'any', 'any']}
        units_expected = {'obs_ring_geometry.phase': ['degrees', 'degrees', 'degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_range_multi_3(self) -> None:
        "[test_search.py] url_to_search_params: range multi 3"
        q = QueryDict(
            'RINGGEOphase1=0&RINGGEOphase2=355.201&RINGGEOphase1_1=10&RINGGEOphase2_1=255.201&qtype-RINGGEOphase=only&qtype-RINGGEOphase_1=all&qtype-RINGGEOphase_2=only'
        )
        (selections, extras) = self._search_params(q)
        sel_expected = {
            'obs_ring_geometry.phase1': [0.0, 10.0],
            'obs_ring_geometry.phase2': [355.201, 255.201],
        }
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['only', 'all']}
        units_expected = {'obs_ring_geometry.phase': ['degrees', 'degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_range_multi_4(self) -> None:
        "[test_search.py] url_to_search_params: range multi 4"
        q = QueryDict(
            'RINGGEOphase1=0&RINGGEOphase2=355.201&RINGGEOphase1_1=10&RINGGEOphase2_1=255.201&qtype-RINGGEOphase=only&qtype-RINGGEOphase_2=only'
        )
        (selections, extras) = self._search_params(q)
        sel_expected = {
            'obs_ring_geometry.phase1': [0.0, 10.0],
            'obs_ring_geometry.phase2': [355.201, 255.201],
        }
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['only', 'any']}
        units_expected = {'obs_ring_geometry.phase': ['degrees', 'degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_range_multi_5(self) -> None:
        "[test_search.py] url_to_search_params: range multi 5"
        q = QueryDict(
            'RINGGEOphase1_10=10&RINGGEOphase2_10=255.201&qtype-RINGGEOphase=only&qtype-RINGGEOphase_10=only'
        )
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_ring_geometry.phase1': [10.0], 'obs_ring_geometry.phase2': [255.201]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.phase': ['only']}
        units_expected = {'obs_ring_geometry.phase': ['degrees']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_range_return_pretty1(self) -> None:
        "[test_search.py] url_to_search_params: range return_slugs pretty, with wavelength cm values and unit: cm"
        q = QueryDict('wavelength1_01=0.000039&wavelength2_01=0.00007&unit-wavelength_01=cm')
        (selections, extras) = self._search_params(q, return_slugs=True, pretty_results=True)
        sel_expected = {'wavelength1_01': '0.000039', 'wavelength2_01': '0.00007'}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_wavelength.wavelength': ['any']}
        units_expected = {'obs_wavelength.wavelength': ['cm']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_range_return_pretty2(self) -> None:
        "[test_search.py] url_to_search_params: range return_slugs pretty, with wavelength cm values and no unit (default unit)"
        q = QueryDict('wavelength1_01=0.000039&wavelength2_01=0.00007')
        (selections, extras) = self._search_params(q, return_slugs=True, pretty_results=True)
        sel_expected = {'wavelength1_01': '0', 'wavelength2_01': '0.0001'}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_wavelength.wavelength': ['any']}
        units_expected = {'obs_wavelength.wavelength': ['microns']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    #######################
    ### NUMERIC FORMATS ###
    #######################

    def test__url_to_search_params_numeric_spaces(self) -> None:
        "[test_search.py] url_to_search_params: numeric with spaces"
        q = QueryDict('observationduration1=+1+0+')
        (selections, extras) = self._search_params(q)
        sel_expected = {
            'obs_general.observation_duration1': [10.0],
            'obs_general.observation_duration2': [None],
        }
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected = {'obs_general.observation_duration': ['seconds']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_numeric_commas(self) -> None:
        "[test_search.py] url_to_search_params: numeric with commas"
        q = QueryDict('observationduration1=,100,000.0,')
        (selections, extras) = self._search_params(q)
        sel_expected = {
            'obs_general.observation_duration1': [100000.0],
            'obs_general.observation_duration2': [None],
        }
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected = {'obs_general.observation_duration': ['seconds']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_numeric_bad_1(self) -> None:
        "[test_search.py] url_to_search_params: numeric bad 1"
        q = QueryDict('observationduration1=XXX"&observationduration2=10.')
        (selections, extras) = url_to_search_params(q)
        print(selections)
        print(extras)
        self.assertIsNone(selections)

    def test__url_to_search_params_numeric_bad_2(self) -> None:
        "[test_search.py] url_to_search_params: numeric bad 2"
        q = QueryDict('observationduration1=10."&observationduration2=XXX')
        (selections, extras) = url_to_search_params(q)
        print(selections)
        print(extras)
        self.assertIsNone(selections)

    def test__url_to_search_params_numeric_bad_12(self) -> None:
        "[test_search.py] url_to_search_params: numeric bad 12"
        q = QueryDict('observationduration1=XXX"&observationduration2=XXX')
        (selections, extras) = url_to_search_params(q)
        print(selections)
        print(extras)
        self.assertIsNone(selections)

    ###################
    ### ALLOW EMPTY ###
    ###################

    def test__url_to_search_params_range_input_allow_empty_1(self) -> None:
        "[test_search.py] url_to_search_params: search allowing empty range input set 1"
        q = QueryDict('wavelength1_02=0.0100&wavelength2_03=0.4000')
        (selections, extras) = self._search_params(q, allow_empty=True)
        sel_expected = {
            'obs_wavelength.wavelength1': [None, 0.01, None],
            'obs_wavelength.wavelength2': [None, None, 0.4],
        }
        qtypes_expected = {'obs_wavelength.wavelength': [None, 'any', 'any']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)

    def test__url_to_search_params_range_input_allow_empty_2(self) -> None:
        "[test_search.py] url_to_search_params: search allowing empty range input set 2"
        q = QueryDict('qtype-wavelength_03=any')
        (selections, extras) = self._search_params(q, allow_empty=True)
        sel_expected = {
            'obs_wavelength.wavelength1': [None, None, None],
            'obs_wavelength.wavelength2': [None, None, None],
        }
        qtypes_expected = {'obs_wavelength.wavelength': [None, None, 'any']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)

    def test__url_to_search_params_range_input_allow_empty_3(self) -> None:
        "[test_search.py] url_to_search_params: search allowing empty range input set 3"
        q = QueryDict('wavelength1_03=0.0100')
        (selections, extras) = self._search_params(q, allow_empty=True)
        sel_expected = {
            'obs_wavelength.wavelength1': [None, None, 0.01],
            'obs_wavelength.wavelength2': [None, None, None],
        }
        qtypes_expected = {'obs_wavelength.wavelength': [None, None, 'any']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)

    def test__url_to_search_params_range_input_allow_empty_4(self) -> None:
        "[test_search.py] url_to_search_params: search allowing empty range input set 4"
        q = QueryDict('wavelength2_03=0.4000')
        (selections, extras) = self._search_params(q, allow_empty=True)
        sel_expected = {
            'obs_wavelength.wavelength1': [None, None, None],
            'obs_wavelength.wavelength2': [None, None, 0.4],
        }
        qtypes_expected = {'obs_wavelength.wavelength': [None, None, 'any']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)

    def test__url_to_search_params_string_input_allow_empty_1(self) -> None:
        "[test_search.py] url_to_search_params: search allowing empty string input set 1"
        q = QueryDict('bundleid_03=COISS')
        (selections, extras) = self._search_params(q, allow_empty=True)
        sel_expected = {'obs_pds.bundle_id': [None, None, 'COISS']}
        qtypes_expected = {'obs_pds.bundle_id': [None, None, 'contains']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)

    def test__url_to_search_params_string_input_allow_empty_2(self) -> None:
        "[test_search.py] url_to_search_params: search allowing empty string input set 2"
        q = QueryDict('qtype-bundleid_03=contains')
        (selections, extras) = self._search_params(q, allow_empty=True)
        sel_expected = {'obs_pds.bundle_id': [None, None, None]}
        qtypes_expected = {'obs_pds.bundle_id': [None, None, 'contains']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)

    ######################
    ### STRING FORMATS ###
    ######################

    def test__url_to_search_params_stringsearch_empty(self) -> None:
        "[test_search.py] url_to_search_params: search on a string value empty"
        q = QueryDict('note=')
        (selections, extras) = self._search_params(q)
        sel_expected: dict[str, Any] = {}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_stringsearch_empty_empty_ok(self) -> None:
        "[test_search.py] url_to_search_params: search on a string value empty allow_empty"
        q = QueryDict('note=')
        (selections, extras) = self._search_params(q, allow_empty=True)
        sel_expected = {'obs_pds.note': [None]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_pds.note': ['contains']}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_stringsearch_missing_qtype(self) -> None:
        "[test_search.py] url_to_search_params: search on a missing string with qtype"
        q = QueryDict('qtype-note=matches')
        (selections, extras) = self._search_params(q)
        sel_expected: dict[str, Any] = {}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_stringsearch_missing_qtype_empty_ok(self) -> None:
        "[test_search.py] url_to_search_params: search on a missing string with qtype allow_empty"
        q = QueryDict('qtype-note=matches')
        (selections, extras) = self._search_params(q, allow_empty=True)
        sel_expected = {'obs_pds.note': [None]}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_pds.note': ['matches']}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_stringsearch_note(self) -> None:
        "[test_search.py] url_to_search_params: search on a string value note"
        q = QueryDict('note=Incomplete')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_pds.note': ['Incomplete']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_pds.note': ['contains']}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_stringsearch_opusid(self) -> None:
        "[test_search.py] url_to_search_params: search on a string value opusid"
        q = QueryDict('opusid=XXX')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.opus_id': ['XXX']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_general.opus_id': ['contains']}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_stringsearch_contains(self) -> None:
        "[test_search.py] url_to_search_params: string search with qtype=contains"
        q = QueryDict('note=Incomplete&qtype-note=contains')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_pds.note': ['Incomplete']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_pds.note': ['contains']}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_stringsearch_contains_units(self) -> None:
        "[test_search.py] url_to_search_params: string search with units"
        q = QueryDict('note=Incomplete&unit-note=fred')
        (selections, extras) = url_to_search_params(q)
        sel_expected = None
        extras_expected = None
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras, extras_expected)

    def test__url_to_search_params_stringsearch_one_comma(self) -> None:
        "[test_search.py] url_to_search_params: string with one comma"
        q = QueryDict('note=,')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_pds.note': [',']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_pds.note': ['contains']}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_stringsearch_commas(self) -> None:
        "[test_search.py] url_to_search_params: string with commas"
        q = QueryDict('note=,Note1,Note2,&qtype-note=ends')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_pds.note': [',Note1,Note2,']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_pds.note': ['ends']}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_stringsearch_one_space(self) -> None:
        "[test_search.py] url_to_search_params: string with one space"
        q = QueryDict('note=+')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_pds.note': [' ']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_pds.note': ['contains']}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_stringsearch_spaces(self) -> None:
        "[test_search.py] url_to_search_params: string with spaces"
        q = QueryDict('note=++++')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_pds.note': ['    ']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_pds.note': ['contains']}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_stringsearch_multi_1(self) -> None:
        "[test_search.py] url_to_search_params: search on a string value multi 1"
        q = QueryDict('note=Incomplete&note_2=Fred')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_pds.note': ['Incomplete', 'Fred']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_pds.note': ['contains', 'contains']}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_stringsearch_multi_2(self) -> None:
        "[test_search.py] url_to_search_params: search on a string value multi 2"
        q = QueryDict('note=Incomplete&note_2=Fred&qtype-note=ends&qtype-note_2=matches')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_pds.note': ['Incomplete', 'Fred']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_pds.note': ['ends', 'matches']}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    #############
    ### MULTS ###
    #############

    def test__url_to_search_params_mults_empty(self) -> None:
        "[test_search.py] url_to_search_params: mults empty"
        q = QueryDict('planet=&target=')
        (selections, extras) = self._search_params(q)
        sel_expected: dict[str, Any] = {}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_mults_empty_return_pretty(self) -> None:
        "[test_search.py] url_to_search_params: mults empty return_slugs pretty"
        q = QueryDict('planet=&target=')
        (selections, extras) = self._search_params(q, return_slugs=True, pretty_results=True)
        sel_expected = {'planet': '', 'target': ''}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_mults_empty_comma(self) -> None:
        "[test_search.py] url_to_search_params: mults empty comma"
        q = QueryDict('planet=,&target=,,')
        (selections, extras) = self._search_params(q)
        sel_expected: dict[str, Any] = {}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_mults_empty_comma_return_pretty(self) -> None:
        "[test_search.py] url_to_search_params: mults empty comma return_slugs pretty"
        q = QueryDict('planet=,&target=,,')
        (selections, extras) = self._search_params(q, return_slugs=True, pretty_results=True)
        sel_expected = {'planet': '', 'target': ''}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_mults_uc(self) -> None:
        "[test_search.py] url_to_search_params: mults upper case"
        q = QueryDict('planet=SATURN&target=PAN')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.target_name': ['PAN'], 'obs_general.planet_id': ['SATURN']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_mults_lc(self) -> None:
        "[test_search.py] url_to_search_params: mults lower case"
        q = QueryDict('planet=saturn&target=pan')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.target_name': ['pan'], 'obs_general.planet_id': ['saturn']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_mults_lc_dual(self) -> None:
        "[test_search.py] url_to_search_params: mults lower case dual"
        q = QueryDict('planet=saturn,jupiter')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.planet_id': ['jupiter', 'saturn']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_mults_lc_dual_pretty(self) -> None:
        "[test_search.py] url_to_search_params: mults lower case dual pretty"
        q = QueryDict('planet=saturn,jupiter')
        (selections, extras) = self._search_params(q, pretty_results=True)
        sel_expected = {'obs_general.planet_id': 'jupiter,saturn'}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_mults_lc_dual_slug(self) -> None:
        "[test_search.py] url_to_search_params: mults lower case dual return_slug"
        q = QueryDict('planet=saturn,jupiter')
        (selections, extras) = self._search_params(q, return_slugs=True)
        sel_expected = {'planet': ['jupiter', 'saturn']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_mults_lc_dual_slug_pretty(self) -> None:
        "[test_search.py] url_to_search_params: mults lower case dual return_slug pretty"
        q = QueryDict('planet=saturn,jupiter')
        (selections, extras) = self._search_params(q, return_slugs=True, pretty_results=True)
        sel_expected = {'planet': 'jupiter,saturn'}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_mults_duplicate(self) -> None:
        "[test_search.py] url_to_search_params: mults duplicate"
        # Mult items are sorted and uniquified before looking up
        q = QueryDict('planet=SATURN,SATURN')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.planet_id': ['SATURN']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_mults_lc_qtype(self) -> None:
        "[test_search.py] url_to_search_params: mults lower case qtype"
        q = QueryDict('planet=saturn&target=pan&qtype-planet=only')
        (selections, extras) = url_to_search_params(q)
        print(selections)
        print(extras)
        self.assertIsNone(selections)
        self.assertIsNone(extras)

    def test__url_to_search_params_mults_lc_unit(self) -> None:
        "[test_search.py] url_to_search_params: mults lower case unit"
        q = QueryDict('planet=saturn&target=pan&unit-planet=km')
        (selections, extras) = url_to_search_params(q)
        print(selections)
        print(extras)
        self.assertIsNone(selections)
        self.assertIsNone(extras)

    def test__url_to_search_params_mults_plus(self) -> None:
        "[test_search.py] url_to_search_params: mults using a + to mean space"
        q = QueryDict('instrument=Cassini+ISS')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.instrument_id': ['Cassini ISS']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_mults_2b(self) -> None:
        "[test_search.py] url_to_search_params: mults using %2B to mean plus"
        q = QueryDict('COISSfilter=BL1%2BGRN')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_instrument_coiss.combined_filter': ['BL1+GRN']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_with_join(self) -> None:
        "[test_search.py] url_to_search_params: mults from different tables"
        q = QueryDict('planet=Saturn&RINGGEOringradius1=60000')
        (selections, extras) = self._search_params(q)
        sel_expected = {
            'obs_general.planet_id': ['Saturn'],
            'obs_ring_geometry.ring_radius1': [60000],
            'obs_ring_geometry.ring_radius2': [None],
        }
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_ring_geometry.ring_radius': ['any']}
        units_expected = {'obs_ring_geometry.ring_radius': ['km']}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_stringmultmix(self) -> None:
        "[test_search.py] url_to_search_params: mults and string searches at the same time"
        q = QueryDict('planet=SATURN&target=PAN&note=Incomplete&qtype-note=begins')
        (selections, extras) = self._search_params(q)
        sel_expected = {
            'obs_general.planet_id': ['SATURN'],
            'obs_general.target_name': ['PAN'],
            'obs_pds.note': ['Incomplete'],
        }
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected = {'obs_pds.note': ['begins']}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_mults_bad_1(self) -> None:
        "[test_search.py] url_to_search_params: mult bad val"
        q = QueryDict('planet=XXX&target=PAN')
        (selections, extras) = url_to_search_params(q)
        print(selections)
        print(extras)
        self.assertIsNone(selections)
        self.assertIsNone(extras)

    def test__url_to_search_params_mults_bad_1_allow(self) -> None:
        "[test_search.py] url_to_search_params: mult bad val allow_errors"
        q = QueryDict('planet=SATURN,XXX&target=PAN')
        (selections, extras) = self._search_params(q, allow_errors=True)
        sel_expected = {'obs_general.planet_id': None, 'obs_general.target_name': ['PAN']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_mults_bad_2(self) -> None:
        "[test_search.py] url_to_search_params: mult bad val 2"
        q = QueryDict('planet=SATURN,XXX&target=PAN')
        (selections, extras) = url_to_search_params(q)
        print(selections)
        print(extras)
        self.assertIsNone(selections)
        self.assertIsNone(extras)

    def test__url_to_search_params_mults_bad_3(self) -> None:
        "[test_search.py] url_to_search_params: mult bad qtype"
        q = QueryDict('qtype-planet=contains')
        (selections, extras) = url_to_search_params(q)
        print(selections)
        print(extras)
        self.assertIsNone(selections)
        self.assertIsNone(extras)

    def test__url_to_search_params_mults_bad_4(self) -> None:
        "[test_search.py] url_to_search_params: mult bad clause"
        q = QueryDict('planet_1=SATURN')
        (selections, extras) = url_to_search_params(q)
        print(selections)
        print(extras)
        self.assertIsNone(selections)
        self.assertIsNone(extras)

    def test__url_to_search_params_mults_bad_5(self) -> None:
        "[test_search.py] url_to_search_params: mult bad units"
        q = QueryDict('unit-planet=fred')
        (selections, extras) = url_to_search_params(q)
        print(selections)
        print(extras)
        self.assertIsNone(selections)
        self.assertIsNone(extras)

    ##################
    ### SORT ORDER ###
    ##################

    def test__url_to_search_params_from_sort_default(self) -> None:
        "[test_search.py] url_to_search_params: default sort order"
        q = QueryDict('planet=Saturn')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.planet_id': ['Saturn']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_from_sort_blank(self) -> None:
        "[test_search.py] url_to_search_params: blank sort order"
        q = QueryDict('planet=Saturn&order=')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.planet_id': ['Saturn']}
        order_expected = (['obs_general.time1', 'obs_general.opus_id'], [False, False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_from_sort_bad(self) -> None:
        "[test_search.py] url_to_search_params: bad sort order"
        q = QueryDict('planet=Saturn&order=time1,-fredethel')
        (selections, extras) = url_to_search_params(q)
        print(selections)
        print(extras)
        self.assertIsNone(selections)
        self.assertIsNone(extras)

    def test__url_to_search_params_from_sort_opusid(self) -> None:
        "[test_search.py] url_to_search_params: sort on opusid"
        q = QueryDict('planet=Saturn&order=opusid')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.planet_id': ['Saturn']}
        order_expected = (['obs_general.opus_id'], [False])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_from_sort_opusid_desc(self) -> None:
        "[test_search.py] url_to_search_params: sort on descending opusid"
        q = QueryDict('planet=Saturn&order=-opusid')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.planet_id': ['Saturn']}
        order_expected = (['obs_general.opus_id'], [True])
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

    def test__url_to_search_params_from_sort_multi(self) -> None:
        "[test_search.py] url_to_search_params: sort on descending opusid"
        q = QueryDict('planet=Saturn&order=-opusid,RINGGEOphase1,-bundleid')
        (selections, extras) = self._search_params(q)
        sel_expected = {'obs_general.planet_id': ['Saturn']}
        order_expected = (
            ['obs_general.opus_id', 'obs_ring_geometry.phase1', 'obs_pds.bundle_id'],
            [True, False, True],
        )
        qtypes_expected: dict[str, Any] = {}
        units_expected: dict[str, Any] = {}
        print(selections)
        print(extras)
        self.assertEqual(selections, sel_expected)
        self.assertEqual(extras['order'], order_expected)
        self.assertEqual(extras['qtypes'], qtypes_expected)
        self.assertEqual(extras['units'], units_expected)

        ##############################################
        ######### get_range_query UNIT TESTS #########
        ##############################################

    def test__range_query_single_col_range_left_side(self) -> None:
        "[test_search.py] range_query: single column range with min only"
        selections = {'obs_type_image.duration1': [20.0], 'obs_type_image.duration2': [None]}
        sql, params = get_range_query(selections, 'obs_type_image.duration1', [], [])
        print(sql)
        print(params)
        expected = '`obs_type_image`.`duration` >= %s'
        expected_params = [20.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_single_col_range_right_side(self) -> None:
        "[test_search.py] range_query: single column range with max only"
        selections = {'obs_type_image.duration1': [None], 'obs_type_image.duration2': [180.0]}
        sql, params = get_range_query(selections, 'obs_type_image.duration1', [], [])
        print(sql)
        print(params)
        expected = '`obs_type_image`.`duration` <= %s'
        expected_params = [180.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_single_col_range_both_side(self) -> None:
        "[test_search.py] range_query: single column range with both min and max"
        selections = {'obs_type_image.duration2': [180.0], 'obs_type_image.duration1': [20.0]}
        sql, params = get_range_query(selections, 'obs_type_image.duration1', ['any'], [])
        print(sql)
        print(params)
        expected = '`obs_type_image`.`duration` >= %s AND `obs_type_image`.`duration` <= %s'
        expected_params = [20.0, 180.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_single_col_range_all(self) -> None:
        "[test_search.py] range_query: single column range with bogus qtype=all"
        selections = {'obs_type_image.duration2': [180.0], 'obs_type_image.duration1': [20.0]}
        sql, params = get_range_query(selections, 'obs_type_image.duration1', ['all'], [])
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__range_query_no_qtype_left_side(self) -> None:
        "[test_search.py] range_query: multi column range with no qtype, min only"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0],
            'obs_ring_geometry.ring_radius2': [None],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', [], [])
        print(sql)
        print(params)
        # Effectively 10000 to inf
        expected = '`obs_ring_geometry`.`ring_radius2` >= %s'
        expected_params = [10000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_any_left_side(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=any, min only"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0],
            'obs_ring_geometry.ring_radius2': [None],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', ['any'], [])
        print(sql)
        print(params)
        # Effectively 10000 to inf
        expected = '`obs_ring_geometry`.`ring_radius2` >= %s'
        expected_params = [10000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_any_right_side(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=any, max only"
        selections = {
            'obs_ring_geometry.ring_radius1': [None],
            'obs_ring_geometry.ring_radius2': [40000.0],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', ['any'], [])
        print(sql)
        print(params)
        # Effectively -inf to 40000
        expected = '`obs_ring_geometry`.`ring_radius1` <= %s'
        expected_params = [40000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_any_both_side(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=any, both min and max"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0],
            'obs_ring_geometry.ring_radius2': [40000.0],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', ['any'], [])
        print(sql)
        print(params)
        # 10000 to 40000
        expected = (
            '`obs_ring_geometry`.`ring_radius2` >= %s AND `obs_ring_geometry`.`ring_radius1` <= %s'
        )
        expected_params = [10000.0, 40000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_all_left_side(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=all, min only"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0],
            'obs_ring_geometry.ring_radius2': [None],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', ['all'], [])
        print(sql)
        print(params)
        # Effectively 10000 to inf
        expected = '`obs_ring_geometry`.`ring_radius1` <= %s'
        expected_params = [10000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_all_right_side(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=all, max only"
        selections = {
            'obs_ring_geometry.ring_radius1': [None],
            'obs_ring_geometry.ring_radius2': [40000.0],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', ['all'], [])
        print(sql)
        print(params)
        # Effectively -inf to 40000
        expected = '`obs_ring_geometry`.`ring_radius2` >= %s'
        expected_params = [40000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_all_both_side(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=all, both min and max"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0],
            'obs_ring_geometry.ring_radius2': [40000.0],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', ['all'], [])
        print(sql)
        print(params)
        # 10000 to 40000
        expected = (
            '`obs_ring_geometry`.`ring_radius1` <= %s AND `obs_ring_geometry`.`ring_radius2` >= %s'
        )
        expected_params = [10000.0, 40000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_only_left_side(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=only, min only"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0],
            'obs_ring_geometry.ring_radius2': [None],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', ['only'], [])
        print(sql)
        print(params)
        # Effectively 10000 to inf
        expected = '`obs_ring_geometry`.`ring_radius1` >= %s'
        expected_params = [10000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_only_right_side(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=only, max only"
        selections = {
            'obs_ring_geometry.ring_radius1': [None],
            'obs_ring_geometry.ring_radius2': [40000.0],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', ['only'], [])
        print(sql)
        print(params)
        # Effectively -inf to 40000
        expected = '`obs_ring_geometry`.`ring_radius2` <= %s'
        expected_params = [40000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_only_both_side(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=only, both min and max"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0],
            'obs_ring_geometry.ring_radius2': [40000.0],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', ['only'], [])
        print(sql)
        print(params)
        # 10000 to 40000
        expected = (
            '`obs_ring_geometry`.`ring_radius1` >= %s AND `obs_ring_geometry`.`ring_radius2` <= %s'
        )
        expected_params = [10000.0, 40000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_clause_1(self) -> None:
        "[test_search.py] range_query: clause 1 second all None"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0, None],
            'obs_ring_geometry.ring_radius2': [40000.0, None],
        }
        sql, params = get_range_query(
            selections, 'obs_ring_geometry.ring_radius1', ['only', 'any'], []
        )
        print(sql)
        print(params)
        # 10000 to 40000
        expected = (
            '`obs_ring_geometry`.`ring_radius1` >= %s AND `obs_ring_geometry`.`ring_radius2` <= %s'
        )
        expected_params = [10000.0, 40000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_clause_2(self) -> None:
        "[test_search.py] range_query: clause 2 second part None"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0, None],
            'obs_ring_geometry.ring_radius2': [40000.0, 50000.0],
        }
        sql, params = get_range_query(
            selections, 'obs_ring_geometry.ring_radius1', ['only', 'any'], []
        )
        print(sql)
        print(params)
        # 10000 to 40000
        expected = '(`obs_ring_geometry`.`ring_radius1` >= %s AND `obs_ring_geometry`.`ring_radius2` <= %s) OR (`obs_ring_geometry`.`ring_radius1` <= %s)'
        expected_params = [10000.0, 40000.0, 50000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_clause_3(self) -> None:
        "[test_search.py] range_query: clause 3 some each None"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0, None, 60000.0],
            'obs_ring_geometry.ring_radius2': [40000.0, 50000.0, None],
        }
        sql, params = get_range_query(
            selections, 'obs_ring_geometry.ring_radius1', ['only', 'any', 'all'], []
        )
        print(sql)
        print(params)
        # 10000 to 40000
        expected = '(`obs_ring_geometry`.`ring_radius1` >= %s AND `obs_ring_geometry`.`ring_radius2` <= %s) OR (`obs_ring_geometry`.`ring_radius1` <= %s) OR (`obs_ring_geometry`.`ring_radius1` <= %s)'
        expected_params = [10000.0, 40000.0, 50000.0, 60000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_clause_4(self) -> None:
        "[test_search.py] range_query: clause 4 wrote qtype len"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0, None, 60000.0],
            'obs_ring_geometry.ring_radius2': [40000.0, 50000.0, None],
        }
        sql, params = get_range_query(
            selections, 'obs_ring_geometry.ring_radius1', ['only', 'any'], []
        )
        print(sql)
        print(params)
        expected = None
        expected_params = None
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_clause_5(self) -> None:
        "[test_search.py] range_query: clause 5 qtype any second part both None"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0, None],
            'obs_ring_geometry.ring_radius2': [40000.0, None],
        }
        sql, params = get_range_query(
            selections, 'obs_ring_geometry.ring_radius1', ['any', 'any'], []
        )
        print(sql)
        print(params)
        # 10000 to 40000
        expected = (
            '`obs_ring_geometry`.`ring_radius2` >= %s AND `obs_ring_geometry`.`ring_radius1` <= %s'
        )
        expected_params = [10000.0, 40000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_clause_6(self) -> None:
        "[test_search.py] range_query: clause 6 qtype all second part both None"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0, None],
            'obs_ring_geometry.ring_radius2': [40000.0, None],
        }
        sql, params = get_range_query(
            selections, 'obs_ring_geometry.ring_radius1', ['any', 'all'], []
        )
        print(sql)
        print(params)
        # 10000 to 40000
        expected = (
            '`obs_ring_geometry`.`ring_radius2` >= %s AND `obs_ring_geometry`.`ring_radius1` <= %s'
        )
        expected_params = [10000.0, 40000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_clause_7(self) -> None:
        "[test_search.py] range_query: clause 7 qtype only second part both None"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0, None],
            'obs_ring_geometry.ring_radius2': [40000.0, None],
        }
        sql, params = get_range_query(
            selections, 'obs_ring_geometry.ring_radius1', ['any', 'only'], []
        )
        print(sql)
        print(params)
        # 10000 to 40000
        expected = (
            '`obs_ring_geometry`.`ring_radius2` >= %s AND `obs_ring_geometry`.`ring_radius1` <= %s'
        )
        expected_params = [10000.0, 40000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_any_left_side_units_default(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=any, min only, units default"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0],
            'obs_ring_geometry.ring_radius2': [None],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', ['any'], ['km'])
        print(sql)
        print(params)
        # Effectively 10000 to inf
        expected = '`obs_ring_geometry`.`ring_radius2` >= %s'
        expected_params = [10000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_any_right_side_units_default(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=any, max only, units default"
        selections = {
            'obs_ring_geometry.ring_radius1': [None],
            'obs_ring_geometry.ring_radius2': [40000.0],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', ['any'], ['km'])
        print(sql)
        print(params)
        # Effectively -inf to 40000
        expected = '`obs_ring_geometry`.`ring_radius1` <= %s'
        expected_params = [40000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_any_both_side_units_default(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=any, both min and max, units default"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0],
            'obs_ring_geometry.ring_radius2': [40000.0],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', ['any'], ['km'])
        print(sql)
        print(params)
        # 10000 to 40000
        expected = (
            '`obs_ring_geometry`.`ring_radius2` >= %s AND `obs_ring_geometry`.`ring_radius1` <= %s'
        )
        expected_params = [10000.0, 40000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_any_left_side_units_m(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=any, min only, units m"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000000.0],
            'obs_ring_geometry.ring_radius2': [None],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', ['any'], ['m'])
        print(sql)
        print(params)
        # Effectively 10000 to inf
        expected = '`obs_ring_geometry`.`ring_radius2` >= %s'
        expected_params = [10000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_any_left_side_unit_overflow(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=any, min only, unit overflow"
        selections = {
            'obs_ring_geometry.ring_radius1': [1e307],
            'obs_ring_geometry.ring_radius2': [None],
        }
        sql, params = get_range_query(
            selections, 'obs_ring_geometry.ring_radius1', ['any'], ['saturnradii']
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__range_query_any_right_side_units_m(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=any, max only, units default"
        selections = {
            'obs_ring_geometry.ring_radius1': [None],
            'obs_ring_geometry.ring_radius2': [40000000.0],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', ['any'], ['m'])
        print(sql)
        print(params)
        # Effectively -inf to 40000
        expected = '`obs_ring_geometry`.`ring_radius1` <= %s'
        expected_params = [40000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_any_right_side_unit_overflow(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=any, max only, unit overflow"
        selections = {
            'obs_ring_geometry.ring_radius1': [None],
            'obs_ring_geometry.ring_radius2': [1e307],
        }
        sql, params = get_range_query(
            selections, 'obs_ring_geometry.ring_radius1', ['any'], ['saturnradii']
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__range_query_any_both_side_units_m(self) -> None:
        "[test_search.py] range_query: multi column range with qtype=any, both min and max, units default"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000000.0],
            'obs_ring_geometry.ring_radius2': [40000000.0],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', ['any'], ['m'])
        print(sql)
        print(params)
        # 10000 to 40000
        expected = (
            '`obs_ring_geometry`.`ring_radius2` >= %s AND `obs_ring_geometry`.`ring_radius1` <= %s'
        )
        expected_params = [10000.0, 40000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_clause_3_units_default(self) -> None:
        "[test_search.py] range_query: clause 3 some each None units default"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000.0, None, 60000.0],
            'obs_ring_geometry.ring_radius2': [40000.0, 50000.0, None],
        }
        sql, params = get_range_query(
            selections, 'obs_ring_geometry.ring_radius1', ['only', 'any', 'all'], ['km', 'km', 'km']
        )
        print(sql)
        print(params)
        # 10000 to 40000
        expected = '(`obs_ring_geometry`.`ring_radius1` >= %s AND `obs_ring_geometry`.`ring_radius2` <= %s) OR (`obs_ring_geometry`.`ring_radius1` <= %s) OR (`obs_ring_geometry`.`ring_radius1` <= %s)'
        expected_params = [10000.0, 40000.0, 50000.0, 60000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_clause_3_units_various(self) -> None:
        "[test_search.py] range_query: clause 3 some each None units various"
        # We don't use 6xxx as the last value here because the floating point inaccuracy makes the assert fail
        selections = {
            'obs_ring_geometry.ring_radius1': [10000000.0, None, 80000000.0],
            'obs_ring_geometry.ring_radius2': [40000000.0, 50000.0, None],
        }
        sql, params = get_range_query(
            selections, 'obs_ring_geometry.ring_radius1', ['only', 'any', 'all'], ['m', 'km', 'm']
        )
        print(sql)
        print(params)
        # 10000 to 40000
        expected = '(`obs_ring_geometry`.`ring_radius1` >= %s AND `obs_ring_geometry`.`ring_radius2` <= %s) OR (`obs_ring_geometry`.`ring_radius1` <= %s) OR (`obs_ring_geometry`.`ring_radius1` <= %s)'
        expected_params = [10000.0, 40000.0, 50000.0, 80000.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__range_query_bad_none(self) -> None:
        "[test_search.py] range_query: no selections"
        # The checker is right that this argument does not fit the signature,
        # and that is the case under test: the builder is called from code that
        # can hand it one, and answering rather than raising is the behavior
        # this pins.
        selections = None
        sql, params = get_range_query(
            selections,  # type: ignore[arg-type]
            'obs_ring_geometry.ring_radius1',
            [],
            [],
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__range_query_bad_param(self) -> None:
        "[test_search.py] range_query: bad param"
        selections = {
            'obs_ring_geometry.ring_radius3': [100000.0],
            'obs_ring_geometry.ring_radius2': [200000.0],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius1', [], [])
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__range_query_bad_param_2(self) -> None:
        "[test_search.py] range_query: bad param 2"
        selections = {
            'obs_ring_geometry.ring_radius1': [100000.0],
            'obs_ring_geometry.ring_radius2': [200000.0],
        }
        sql, params = get_range_query(selections, 'obs_ring_geometry.ring_radius3', [], [])
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__range_query_clause_bad_length_qtypes(self) -> None:
        "[test_search.py] range_query: inconsistent length qtypes"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000000.0, None, 8000000000.0],
            'obs_ring_geometry.ring_radius2': [40000000.0, 50000.0, None],
        }
        sql, params = get_range_query(
            selections, 'obs_ring_geometry.ring_radius1', ['only', 'all'], ['m', 'km', 'cm']
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__range_query_clause_bad_length_units(self) -> None:
        "[test_search.py] range_query: inconsistent length units"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000000.0, None, 8000000000.0],
            'obs_ring_geometry.ring_radius2': [40000000.0, 50000.0, None],
        }
        sql, params = get_range_query(
            selections, 'obs_ring_geometry.ring_radius1', ['only', 'all', 'all'], ['m', 'cm']
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__range_query_bad_qtype(self) -> None:
        "[test_search.py] range_query: bad qtype"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000000.0, None, 8000000000.0],
            'obs_ring_geometry.ring_radius2': [40000000.0, 50000.0, None],
        }
        sql, params = get_range_query(
            selections, 'obs_ring_geometry.ring_radius1', ['only', 'some', 'all'], ['m', 'km', 'cm']
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__range_query_bad_unit(self) -> None:
        "[test_search.py] range_query: bad unit"
        selections = {
            'obs_ring_geometry.ring_radius1': [10000000.0, None, 8000000000.0],
            'obs_ring_geometry.ring_radius2': [40000000.0, 50000.0, None],
        }
        sql, params = get_range_query(
            selections,
            'obs_ring_geometry.ring_radius1',
            ['only', 'all', 'all'],
            ['m', 'fred', 'cm'],
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

        ###################################################
        ######### get_longitude_query UNIT TESTS ##########
        ###################################################

    def test__longitude_query_single_col_range_left_side_no_right(self) -> None:
        "[test_search.py] longitude_query: single column long range with min only"
        selections = {'obs_type_image.duration1': [20.0]}
        sql, params = get_longitude_query(selections, 'obs_type_image.duration1', [], [])
        print(sql)
        print(params)
        expected = None  # Can't have one-sided longitude queries
        expected_params = None
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_single_col_range_left_side(self) -> None:
        "[test_search.py] longitude_query: single column long range with min only"
        selections = {'obs_type_image.duration1': [20.0], 'obs_type_image.duration2': [None]}
        sql, params = get_longitude_query(selections, 'obs_type_image.duration1', [], [])
        print(sql)
        print(params)
        expected = '`obs_type_image`.`duration` >= %s'
        expected_params = [20.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_single_col_range_right_side(self) -> None:
        "[test_search.py] longitude_query: single column long range with max only"
        selections = {'obs_type_image.duration1': [None], 'obs_type_image.duration2': [180.0]}
        sql, params = get_longitude_query(selections, 'obs_type_image.duration1', [], [])
        print(sql)
        print(params)
        expected = '`obs_type_image`.`duration` <= %s'
        expected_params = [180.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_single_col_range_both_side(self) -> None:
        "[test_search.py] longitude_query: single column long range with both min and max"
        selections = {'obs_type_image.duration2': [180.0], 'obs_type_image.duration1': [20.0]}
        sql, params = get_longitude_query(selections, 'obs_type_image.duration1', [], [])
        print(sql)
        print(params)
        expected = '`obs_type_image`.`duration` >= %s AND `obs_type_image`.`duration` <= %s'
        expected_params = [20.0, 180.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_single_col_range_all(self) -> None:
        "[test_search.py] longitude_query: single column long range with bogus qtype=all"
        selections = {'obs_type_image.duration2': [180.0], 'obs_type_image.duration1': [20.0]}
        sql, params = get_longitude_query(selections, 'obs_type_image.duration1', ['all'], [])
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__longitude_query_single_col_range_clause_1(self) -> None:
        "[test_search.py] longitude_query: single column long range clause 1 second both None"
        selections = {
            'obs_type_image.duration2': [180.0, None],
            'obs_type_image.duration1': [20.0, None],
        }
        sql, params = get_longitude_query(
            selections, 'obs_type_image.duration1', ['any', 'any'], []
        )
        print(sql)
        print(params)
        expected = '`obs_type_image`.`duration` >= %s AND `obs_type_image`.`duration` <= %s'
        expected_params = [20.0, 180.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_single_col_range_clause_2(self) -> None:
        "[test_search.py] longitude_query: single column long range clause 2 second one None"
        selections = {
            'obs_type_image.duration2': [180.0, None],
            'obs_type_image.duration1': [20.0, 30.0],
        }
        sql, params = get_longitude_query(
            selections, 'obs_type_image.duration1', ['any', 'any'], []
        )
        print(sql)
        print(params)
        expected = '(`obs_type_image`.`duration` >= %s AND `obs_type_image`.`duration` <= %s) OR (`obs_type_image`.`duration` >= %s)'
        expected_params = [20.0, 180.0, 30.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_single_col_range_clause_3(self) -> None:
        "[test_search.py] longitude_query: single column long range clause 3 second both OK"
        selections = {
            'obs_type_image.duration2': [180.0, 280.0],
            'obs_type_image.duration1': [20.0, 220.0],
        }
        sql, params = get_longitude_query(
            selections, 'obs_type_image.duration1', ['any', 'any'], []
        )
        print(sql)
        print(params)
        expected = '(`obs_type_image`.`duration` >= %s AND `obs_type_image`.`duration` <= %s) OR (`obs_type_image`.`duration` >= %s AND `obs_type_image`.`duration` <= %s)'
        expected_params = [20.0, 180.0, 220.0, 280.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_any_left_side_no_right(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=any, min only"
        selections = {'obs_ring_geometry.J2000_longitude1': [240.0]}
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['any'], []
        )
        print(sql)
        print(params)
        expected = None  # Can't have one-sided longitude queries
        expected_params = None
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_any_left_side(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=any, min only"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [240.0],
            'obs_ring_geometry.J2000_longitude2': [None],
        }
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['any'], []
        )
        print(sql)
        print(params)
        expected = '`obs_ring_geometry`.`j2000_longitude2` >= %s'
        expected_params = [240.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_any_right_side(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=any, max only"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [None],
            'obs_ring_geometry.J2000_longitude2': [310.5],
        }
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['any'], []
        )
        print(sql)
        print(params)
        expected = '`obs_ring_geometry`.`j2000_longitude1` <= %s'
        expected_params = [310.5]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_any_both_side(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=any, both min and max"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [240.0],
            'obs_ring_geometry.J2000_longitude2': [310.5],
        }
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['any'], []
        )
        print(sql)
        print(params)
        # 240 to 310.5
        expected = 'ABS(MOD(%s - `obs_ring_geometry`.`j2000_longitude` + 540., 360.) - 180.) <= %s + `obs_ring_geometry`.`d_j2000_longitude`'
        expected_params = [275.25, 35.25]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, _longitude_params(expected_params))

    def test__longitude_query_all_left_side(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=all, min only"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [240.0],
            'obs_ring_geometry.J2000_longitude2': [None],
        }
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['all'], []
        )
        print(sql)
        print(params)
        expected = '`obs_ring_geometry`.`j2000_longitude1` <= %s'
        expected_params = [240.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_all_right_side(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=all, max only"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [None],
            'obs_ring_geometry.J2000_longitude2': [310.5],
        }
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['all'], []
        )
        print(sql)
        print(params)
        expected = '`obs_ring_geometry`.`j2000_longitude2` >= %s'
        expected_params = [310.5]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_all_both_side(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=all, both min and max"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [240.0],
            'obs_ring_geometry.J2000_longitude2': [310.5],
        }
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['all'], []
        )
        print(sql)
        print(params)
        # 240 to 310.5
        expected = 'ABS(MOD(%s - `obs_ring_geometry`.`j2000_longitude` + 540., 360.) - 180.) <= `obs_ring_geometry`.`d_j2000_longitude` - %s'
        expected_params = [275.25, 35.25]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, _longitude_params(expected_params))

    def test__longitude_query_only_left_side(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=only, min only"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [240.0],
            'obs_ring_geometry.J2000_longitude2': [None],
        }
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['only'], []
        )
        print(sql)
        print(params)
        expected = '`obs_ring_geometry`.`j2000_longitude1` >= %s'
        expected_params = [240.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_only_right_side(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=only, max only"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [None],
            'obs_ring_geometry.J2000_longitude2': [310.5],
        }
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['only'], []
        )
        print(sql)
        print(params)
        expected = '`obs_ring_geometry`.`j2000_longitude2` <= %s'
        expected_params = [310.5]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_only_both_side(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=only, both min and max"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [240.0],
            'obs_ring_geometry.J2000_longitude2': [310.5],
        }
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['only'], []
        )
        print(sql)
        print(params)
        # 240 to 310.5
        expected = 'ABS(MOD(%s - `obs_ring_geometry`.`j2000_longitude` + 540., 360.) - 180.) <= %s - `obs_ring_geometry`.`d_j2000_longitude`'
        expected_params = [275.25, 35.25]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, _longitude_params(expected_params))

    def test__longitude_query_single_col_range_both_side_wrap(self) -> None:
        "[test_search.py] longitude_query: single column long range with both min and max"
        selections = {'obs_type_image.duration1': [180.0], 'obs_type_image.duration2': [20.0]}
        sql, params = get_longitude_query(selections, 'obs_type_image.duration1', ['any'], [])
        print(sql)
        print(params)
        expected = '`obs_type_image`.`duration` >= %s OR `obs_type_image`.`duration` <= %s'
        expected_params = [180.0, 20.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_any_both_side_wrap(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=any, both min and max"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [240.0],
            'obs_ring_geometry.J2000_longitude2': [30.5],
        }
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['any'], []
        )
        print(sql)
        print(params)
        # 240 to 30.5
        expected = 'ABS(MOD(%s - `obs_ring_geometry`.`j2000_longitude` + 540., 360.) - 180.) <= %s + `obs_ring_geometry`.`d_j2000_longitude`'
        expected_params = [315.25, 75.25]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, _longitude_params(expected_params))

    def test__longitude_query_all_both_side_wrap(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=all, both min and max"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [240.0],
            'obs_ring_geometry.J2000_longitude2': [30.5],
        }
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['all'], []
        )
        print(sql)
        print(params)
        # 240 to 30.5
        expected = 'ABS(MOD(%s - `obs_ring_geometry`.`j2000_longitude` + 540., 360.) - 180.) <= `obs_ring_geometry`.`d_j2000_longitude` - %s'
        expected_params = [315.25, 75.25]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, _longitude_params(expected_params))

    def test__longitude_query_only_both_side_wrap(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=only, both min and max"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [240.0],
            'obs_ring_geometry.J2000_longitude2': [30.5],
        }
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['only'], []
        )
        print(sql)
        print(params)
        # 240 to 30.5
        expected = 'ABS(MOD(%s - `obs_ring_geometry`.`j2000_longitude` + 540., 360.) - 180.) <= %s - `obs_ring_geometry`.`d_j2000_longitude`'
        expected_params = [315.25, 75.25]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, _longitude_params(expected_params))

    def test__longitude_query_all_clause_1(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=all, clause 1 second both None"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [240.0, None],
            'obs_ring_geometry.J2000_longitude2': [310.5, None],
        }
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['all', 'all'], []
        )
        print(sql)
        print(params)
        # 240 to 310.5
        expected = 'ABS(MOD(%s - `obs_ring_geometry`.`j2000_longitude` + 540., 360.) - 180.) <= `obs_ring_geometry`.`d_j2000_longitude` - %s'
        expected_params = [275.25, 35.25]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, _longitude_params(expected_params))

    def test__longitude_query_all_clause_2(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=all, clause 2 second one None"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [240.0, 20.0],
            'obs_ring_geometry.J2000_longitude2': [310.5, None],
        }
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['all'], []
        )
        print(sql)
        print(params)
        expected = None
        expected_params = None
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_only_all_both_side_clause_3(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=only, clause 3 both OK"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [240.0, 250.0],
            'obs_ring_geometry.J2000_longitude2': [30.5, 40.5],
        }
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['only', 'all'], []
        )
        print(sql)
        print(params)
        # 240 to 30.5
        expected = '(ABS(MOD(%s - `obs_ring_geometry`.`j2000_longitude` + 540., 360.) - 180.) <= %s - `obs_ring_geometry`.`d_j2000_longitude`) OR (ABS(MOD(%s - `obs_ring_geometry`.`j2000_longitude` + 540., 360.) - 180.) <= `obs_ring_geometry`.`d_j2000_longitude` - %s)'
        expected_params = [315.25, 75.25, 325.25, 75.25]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, _longitude_params(expected_params))

    def test__longitude_query_all_clause_4(self) -> None:
        "[test_search.py] longitude_query: long range with qtype=all, clause 4 wrote qtype len"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [240.0, None],
            'obs_ring_geometry.J2000_longitude2': [310.5, None],
        }
        # Inconsistent qtype length
        sql, params = get_longitude_query(
            selections, 'obs_ring_geometry.J2000_longitude1', ['all'], []
        )
        print(sql)
        print(params)
        expected = None
        expected_params = None
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_single_col_range_left_side_units_default(self) -> None:
        "[test_search.py] longitude_query: single column long range with min only units default"
        selections = {'obs_type_image.duration1': [20.0], 'obs_type_image.duration2': [None]}
        sql, params = get_longitude_query(selections, 'obs_type_image.duration1', [], ['seconds'])
        print(sql)
        print(params)
        expected = '`obs_type_image`.`duration` >= %s'
        expected_params = [20.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_single_col_range_right_side_units_default(self) -> None:
        "[test_search.py] longitude_query: single column long range with max only units default"
        selections = {'obs_type_image.duration1': [None], 'obs_type_image.duration2': [180.0]}
        sql, params = get_longitude_query(selections, 'obs_type_image.duration1', [], ['seconds'])
        print(sql)
        print(params)
        expected = '`obs_type_image`.`duration` <= %s'
        expected_params = [180.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_single_col_range_both_side_units_default(self) -> None:
        "[test_search.py] longitude_query: single column long range with both min and max units default"
        selections = {'obs_type_image.duration2': [180.0], 'obs_type_image.duration1': [20.0]}
        sql, params = get_longitude_query(selections, 'obs_type_image.duration1', [], ['seconds'])
        print(sql)
        print(params)
        expected = '`obs_type_image`.`duration` >= %s AND `obs_type_image`.`duration` <= %s'
        expected_params = [20.0, 180.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__longitude_query_bad_none_single(self) -> None:
        "[test_search.py] longitude_query: no selections single column"
        # The checker is right that this argument does not fit the signature,
        # and that is the case under test: the builder is called from code that
        # can hand it one, and answering rather than raising is the behavior
        # this pins.
        selections = None
        sql, params = get_longitude_query(
            selections,  # type: ignore[arg-type]
            'obs_type_image.duration1',
            [],
            [],
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__longitude_query_bad_param_single(self) -> None:
        "[test_search.py] longitude_query: bad param single column"
        selections = {'obs_type_image.duration1': [20.0], 'obs_type_image.duration2': [30.0]}
        sql, params = get_longitude_query(selections, 'obs_type_image.duration3', [], [])
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__longitude_query_bad_qtype_single(self) -> None:
        "[test_search.py] longitude_query: bad qtype single column"
        selections = {
            'obs_type_image.duration1': [20.0, 30.0, 40.0],
            'obs_type_image.duration2': [25.0, 35.0, 45.0],
        }
        sql, params = get_longitude_query(
            selections,
            'obs_type_image.duration1',
            ['any', 'only', 'any'],
            ['degrees', 'degrees', 'degrees'],
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__longitude_query_bad_qtype_single_min(self) -> None:
        "[test_search.py] longitude_query: bad qtype single column"
        selections = {
            'obs_type_image.duration1': [20.0, 30.0, 40.0],
            'obs_type_image.duration2': [25.0, None, 45.0],
        }
        sql, params = get_longitude_query(
            selections,
            'obs_type_image.duration1',
            ['any', 'only', 'any'],
            ['seconds', 'seconds', 'seconds'],
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__longitude_query_bad_unit_single(self) -> None:
        "[test_search.py] longitude_query: bad unit single column"
        selections = {
            'obs_type_image.duration1': [10000000.0, 40000.0, 8000000000.0],
            'obs_type_image.duration2': [40000000.0, 50000.0, None],
        }
        sql, params = get_longitude_query(
            selections,
            'obs_type_image.duration1',
            ['any', 'any', 'any'],
            ['seconds', 'km', 'seconds'],
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__longitude_query_bad_unit_single_min(self) -> None:
        "[test_search.py] longitude_query: bad unit single column min"
        selections = {
            'obs_type_image.duration1': [10000000.0, 40000.0, 8000000000.0],
            'obs_type_image.duration2': [40000000.0, None, 9000000000.0],
        }
        sql, params = get_longitude_query(
            selections,
            'obs_type_image.duration1',
            ['any', 'any', 'any'],
            ['seconds', 'km', 'seconds'],
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__longitude_query_bad_none(self) -> None:
        "[test_search.py] longitude_query: no selections"
        # The checker is right that this argument does not fit the signature,
        # and that is the case under test: the builder is called from code that
        # can hand it one, and answering rather than raising is the behavior
        # this pins.
        selections = None
        sql, params = get_longitude_query(
            selections,  # type: ignore[arg-type]
            'obs_ring_geometry.J2000_longitude1',
            [],
            [],
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__longitude_query_bad_param(self) -> None:
        "[test_search.py] longitude_query: bad param"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [20.0],
            'obs_ring_geometry.J2000_longitude2': [30.0],
        }
        sql, params = get_longitude_query(selections, 'obs_ring_geometry.J2000_longitude3', [], [])
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__longitude_query_clause_bad_length_qtypes(self) -> None:
        "[test_search.py] longitude_query: inconsistent length qtypes"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [20.0, 30.0, 40.0],
            'obs_ring_geometry.J2000_longitude2': [25.0, 35.0, 45.0],
        }
        sql, params = get_longitude_query(
            selections,
            'obs_ring_geometry.J2000_longitude1',
            ['only', 'all'],
            ['degrees', 'degrees', 'degrees'],
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__longitude_query_clause_bad_length_units(self) -> None:
        "[test_search.py] longitude_query: inconsistent length units"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [20.0, 30.0, 40.0],
            'obs_ring_geometry.J2000_longitude2': [25.0, 35.0, 45.0],
        }
        sql, params = get_longitude_query(
            selections,
            'obs_ring_geometry.J2000_longitude1',
            ['only', 'all', 'all'],
            ['degrees', 'degrees'],
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__longitude_query_bad_qtype(self) -> None:
        "[test_search.py] longitude_query: bad qtype"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [20.0, 30.0, 40.0],
            'obs_ring_geometry.J2000_longitude2': [25.0, 35.0, 45.0],
        }
        sql, params = get_longitude_query(
            selections,
            'obs_ring_geometry.J2000_longitude1',
            ['only', 'many', 'all'],
            ['degrees', 'degrees', 'degrees'],
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__longitude_query_bad_qtype_max(self) -> None:
        "[test_search.py] longitude_query: bad qtype max"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [20.0, None, 40.0],
            'obs_ring_geometry.J2000_longitude2': [25.0, 35.0, 45.0],
        }
        sql, params = get_longitude_query(
            selections,
            'obs_ring_geometry.J2000_longitude1',
            ['only', 'many', 'all'],
            ['degrees', 'degrees', 'degrees'],
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__longitude_query_bad_unit(self) -> None:
        "[test_search.py] longitude_query: bad unit"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [10000000.0, None, 8000000000.0],
            'obs_ring_geometry.J2000_longitude2': [40000000.0, 50000.0, None],
        }
        sql, params = get_range_query(
            selections,
            'obs_ring_geometry.J2000_longitude1',
            ['only', 'all', 'all'],
            ['degrees', 'km', 'degrees'],
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__longitude_query_bad_unit_max(self) -> None:
        "[test_search.py] longitude_query: bad unit"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [10000000.0, 50000.0, 8000000000.0],
            'obs_ring_geometry.J2000_longitude2': [40000000.0, None, 9000000000.0],
        }
        sql, params = get_range_query(
            selections,
            'obs_ring_geometry.J2000_longitude1',
            ['only', 'all', 'all'],
            ['degrees', 'km', 'degrees'],
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

        ###############################################
        ######### get_string_query UNIT TESTS #########
        ###############################################

    def test__string_query(self) -> None:
        "[test_search.py] string_query: string query with no qtype"
        selections = {'obs_pds.bundle_id': ['ISS']}
        sql, params = get_string_query(selections, 'obs_pds.bundle_id', [])
        print(sql)
        print(params)
        expected = '`obs_pds`.`bundle_id` LIKE %s'
        expected_params = ['%ISS%']
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__string_query_contains(self) -> None:
        "[test_search.py] string_query: string query with qtype contains"
        selections = {'obs_pds.bundle_id': ['ISS']}
        sql, params = get_string_query(selections, 'obs_pds.bundle_id', ['contains'])
        print(sql)
        print(params)
        expected = '`obs_pds`.`bundle_id` LIKE %s'
        expected_params = ['%ISS%']
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__string_query_begins(self) -> None:
        "[test_search.py] string_query: string query with qtype begins"
        selections = {'obs_pds.bundle_id': ['ISS']}
        sql, params = get_string_query(selections, 'obs_pds.bundle_id', ['begins'])
        print(sql)
        print(params)
        expected = '`obs_pds`.`bundle_id` LIKE %s'
        expected_params = ['ISS%']
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__string_query_ends(self) -> None:
        "[test_search.py] string_query: string query with qtype ends"
        selections = {'obs_pds.bundle_id': ['ISS']}
        sql, params = get_string_query(selections, 'obs_pds.bundle_id', ['ends'])
        print(sql)
        print(params)
        expected = '`obs_pds`.`bundle_id` LIKE %s'
        expected_params = ['%ISS']
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__string_query_matches(self) -> None:
        "[test_search.py] string_query: string query with qtype matches"
        selections = {'obs_pds.bundle_id': ['ISS']}
        sql, params = get_string_query(selections, 'obs_pds.bundle_id', ['matches'])
        print(sql)
        print(params)
        expected = '`obs_pds`.`bundle_id` = %s'
        expected_params = ['ISS']
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__string_query_excludes(self) -> None:
        "[test_search.py] string_query: string query with qtype excludes"
        selections = {'obs_pds.bundle_id': ['ISS']}
        sql, params = get_string_query(selections, 'obs_pds.bundle_id', ['excludes'])
        print(sql)
        print(params)
        expected = '`obs_pds`.`bundle_id` NOT LIKE %s'
        expected_params = ['%ISS%']
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__string_query_regex(self) -> None:
        "[test_search.py] string_query: string query with qtype regex"
        selections = {'obs_pds.bundle_id': [r'^COISS.\d\d\d\d$']}
        sql, params = get_string_query(selections, 'obs_pds.bundle_id', ['regex'])
        print(sql)
        print(params)
        expected = '`obs_pds`.`bundle_id` RLIKE %s'
        # PostgreSQL's regular expressions have no `.` that stops at a line break and `$`
        # that allows one, so the application writes each out.
        expected_params = (
            [r'^COISS.\d\d\d\d$']
            if ON_MYSQL
            else [
                r'^COISS[^\n\v\f\r\u0085\u2028\u2029]\d\d\d\d'
                r'(?=(?:\r\n|(?<!\r)\n|[\v\f\r\u0085\u2028\u2029])?\Z)'
            ]
        )
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__string_query_regex_on_a_column_not_held_in_ascii(self) -> None:
        "[test_search.py] string_query: a regex on a column not held in ASCII is bound as given"
        selections = {'obs_pds.note': [r'^Images of [A-Z]']}
        sql, params = get_string_query(selections, 'obs_pds.note', ['regex'])
        print(sql)
        print(params)
        expected = '`obs_pds`.`note` RLIKE %s'
        expected_params = [r'^Images of [A-Z]']
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__string_query_regex_bad(self) -> None:
        "[test_search.py] string_query: string query with qtype regex bad"
        selections = {'obs_pds.bundle_id': [r'^COISS.\d\d\d\d($']}
        sql, params = get_string_query(selections, 'obs_pds.bundle_id', ['regex'])
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__string_query_ends_special_chars(self) -> None:
        "[test_search.py] string_query: string query with qtype matches special chars"
        selections = {'obs_pds.bundle_id': ['ISS_\\%\\X\\']}
        sql, params = get_string_query(selections, 'obs_pds.bundle_id', ['ends'])
        print(sql)
        print(params)
        expected = '`obs_pds`.`bundle_id` LIKE %s'
        expected_params = ['%ISS\\_\\\\\\%\\\\X\\\\']
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__string_query_matches_special_chars(self) -> None:
        "[test_search.py] string_query: string query with qtype matches special chars"
        selections = {'obs_pds.bundle_id': ['ISS_\\%\\X\\']}
        sql, params = get_string_query(selections, 'obs_pds.bundle_id', ['matches'])
        print(sql)
        print(params)
        expected = '`obs_pds`.`bundle_id` = %s'
        expected_params = ['ISS_\\\\%\\\\X\\\\']
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__string_query_clause(self) -> None:
        "[test_search.py] string_query: string query with qtype clause"
        selections = {'obs_pds.bundle_id': ['ISS', 'COUVIS']}
        sql, params = get_string_query(selections, 'obs_pds.bundle_id', ['excludes', 'matches'])
        print(sql)
        print(params)
        expected = '(`obs_pds`.`bundle_id` NOT LIKE %s) OR (`obs_pds`.`bundle_id` = %s)'
        expected_params = ['%ISS%', 'COUVIS']
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__string_query_bad_none(self) -> None:
        "[test_search.py] string_query: no selections"
        # The checker is right that this argument does not fit the signature,
        # and that is the case under test: the builder is called from code that
        # can hand it one, and answering rather than raising is the behavior
        # this pins.
        selections = None
        sql, params = get_string_query(
            selections,  # type: ignore[arg-type]
            'obs_pds.bundle_id',
            [],
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__string_query_bad_param(self) -> None:
        "[test_search.py] string_query: bad param"
        selections = {'obs_pds.bundle_id': ['ISS', 'COUVIS']}
        sql, params = get_string_query(selections, 'obs_pds.note', [])
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__string_query_bad_param_2(self) -> None:
        "[test_search.py] string_query: bad param 2"
        selections = {'obs_pds.bundle_idXX': ['ISS']}
        sql, params = get_string_query(selections, 'obs_pds.bundle_id', [])
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__string_query_bad_param_3(self) -> None:
        "[test_search.py] string_query: bad param 3"
        selections = {'obs_pds.bundle_id': ['ISS', 'COUVIS']}
        sql, params = get_string_query(selections, 'obs_pds.noteXXX', [])
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__string_query_clause_bad_length(self) -> None:
        "[test_search.py] string_query: string query with qtype clause inconsistent length"
        selections = {'obs_pds.bundle_id': ['ISS', 'COUVIS']}
        sql, params = get_string_query(
            selections, 'obs_pds.bundle_id', ['excludes', 'matches', 'excludes']
        )
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__string_query_bad_qtype(self) -> None:
        "[test_search.py] string_query: string query with bad qtype"
        selections = {'obs_pds.bundle_id': ['ISS']}
        sql, params = get_string_query(selections, 'obs_pds.bundle_id', ['excludesXXX'])
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

        #####################################################
        ######### construct_query_string UNIT TESTS #########
        #####################################################

    def test__construct_query_string_bad_paraminfo(self) -> None:
        "[test_search.py] construct_query_string: unknown param name"
        selections = {'obs_general.observation_durationx': [20]}
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = None
        expected_params = None
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_bad_paraminfo_2(self) -> None:
        "[test_search.py] construct_query_string: unknown param name #2"
        selections = {'obs_general_observation_durationx': [20]}
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = None
        expected_params = None
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_bad_paraminfo_3(self) -> None:
        "[test_search.py] construct_query_string: unknown param name #3"
        selections = {'obs_general.': [20]}
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = None
        expected_params = None
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_bad_paraminfo_4(self) -> None:
        "[test_search.py] construct_query_string: unknown param name #4"
        selections = {'.observation_duration': [20]}
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = None
        expected_params = None
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_regex_bad(self) -> None:
        "[test_search.py] construct_query_string: qtype regex bad"
        selections = {'obs_pds.bundle_id': [r'^COISS.\d\d\d\d($']}
        extras = {'qtypes': {'obs_pds.bundle_id': ['regex']}}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__construct_query_string_nojoin(self) -> None:
        "[test_search.py] construct_query_string: just obs_general"
        selections = {
            'obs_general.observation_duration1': [20],
            'obs_general.observation_duration2': [None],
        }
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` WHERE `obs_general`.`observation_duration` >= %s'
        expected_params = [20]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_nojoin_unit_overflow(self) -> None:
        "[test_search.py] construct_query_string: just obs_general, unit overflow"
        selections = {
            'obs_general.observation_duration1': [1e307],
            'obs_general.observation_duration2': [None],
        }
        extras = {'units': {'obs_general.observation_duration': 'days'}}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__construct_query_string_string(self) -> None:
        "[test_search.py] construct_query_string: a string"
        selections = {'obs_pds.primary_filespec': ['C11399XX']}
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` LEFT JOIN `obs_pds` ON `obs_general`.`id`=`obs_pds`.`obs_general_id` WHERE `obs_pds`.`primary_filespec` LIKE %s'
        expected_params = ['%C11399XX%']
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_single_column_range(self) -> None:
        "[test_search.py] construct_query_string: a single column range"
        selections = {'obs_type_image.duration1': [20.0], 'obs_type_image.duration2': [180.0]}
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` LEFT JOIN `obs_type_image` ON `obs_general`.`id`=`obs_type_image`.`obs_general_id` WHERE `obs_type_image`.`duration` >= %s AND `obs_type_image`.`duration` <= %s'
        expected_params = [20.0, 180.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_single_column_range_unit_overflow(self) -> None:
        "[test_search.py] construct_query_string: a single column range, unit overflow"
        selections = {'obs_type_image.duration1': [20.0], 'obs_type_image.duration2': [1e307]}
        extras = {'units': {'obs_type_image.duration': 'msecs'}}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__construct_query_string_longitude_range(self) -> None:
        "[test_search.py] construct_query_string: a single column range"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [240.0],
            'obs_ring_geometry.J2000_longitude2': [310.5],
        }
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        # 240 to 310.5
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` LEFT JOIN `obs_ring_geometry` ON `obs_general`.`id`=`obs_ring_geometry`.`obs_general_id` WHERE ABS(MOD(%s - `obs_ring_geometry`.`j2000_longitude` + 540., 360.) - 180.) <= %s + `obs_ring_geometry`.`d_j2000_longitude`'
        expected_params = [275.25, 35.25]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, _longitude_params(expected_params))

    def test__construct_query_string_longitude_range_bad_qtype(self) -> None:
        "[test_search.py] construct_query_string: a single column range"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [240.0],
            'obs_ring_geometry.J2000_longitude2': [310.5],
        }
        extras = {'qtypes': {'obs_ring_geometry.J2000_longitude': ['fred']}}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    # The overflow is what this test drives: converting 1e307 degrees to radians
    # multiplies by opus_support's numpy DEG_RAD, numpy warns that the result went to
    # infinity, and convert_to_default_unit's math.isfinite check is what turns that
    # into the rejection asserted below. `filterwarnings = ["error"]` would otherwise
    # make the warning itself the failure. Scoped to this test rather than to the
    # suite, so an unintended overflow anywhere else still fails.
    @pytest.mark.filterwarnings('ignore:overflow encountered in scalar multiply:RuntimeWarning')
    def test__construct_query_string_longitude_range_unit_overflow(self) -> None:
        "[test_search.py] construct_query_string: a single column range, unit overflow"
        selections = {
            'obs_ring_geometry.J2000_longitude1': [1e307],
            'obs_ring_geometry.J2000_longitude2': [310.5],
        }
        extras = {'units': {'obs_ring_geometry.J2000_longitude': ['radians']}}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__construct_query_string_single_column_range_clause(self) -> None:
        "[test_search.py] construct_query_string: a single column range clause"
        selections = {
            'obs_type_image.duration1': [20.0, 200.0],
            'obs_type_image.duration2': [180.0, 300.0],
        }
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` LEFT JOIN `obs_type_image` ON `obs_general`.`id`=`obs_type_image`.`obs_general_id` WHERE (`obs_type_image`.`duration` >= %s AND `obs_type_image`.`duration` <= %s) OR (`obs_type_image`.`duration` >= %s AND `obs_type_image`.`duration` <= %s)'
        expected_params = [20.0, 180.0, 200.0, 300.0]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_string_with_qtype(self) -> None:
        "[test_search.py] construct_query_string: a string and qtype"
        selections = {'obs_pds.primary_filespec': ['C11399XX']}
        extras = {'qtypes': {'obs_pds.primary_filespec': ['begins']}}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` LEFT JOIN `obs_pds` ON `obs_general`.`id`=`obs_pds`.`obs_general_id` WHERE `obs_pds`.`primary_filespec` LIKE %s'
        expected_params = ['C11399XX%']
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_string_with_qtype_clause(self) -> None:
        "[test_search.py] construct_query_string: a string and qtype clause"
        selections = {'obs_pds.primary_filespec': ['C11399XX', 'C11399YY']}
        extras = {'qtypes': {'obs_pds.primary_filespec': ['begins', 'ends']}}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` LEFT JOIN `obs_pds` ON `obs_general`.`id`=`obs_pds`.`obs_general_id` WHERE (`obs_pds`.`primary_filespec` LIKE %s) OR (`obs_pds`.`primary_filespec` LIKE %s)'
        expected_params = ['C11399XX%', '%C11399YY']
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_mults_planet(self) -> None:
        "[test_search.py] construct_query_string: planet_id"
        selections = {'obs_general.planet_id': ['Saturn']}
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = (
            'SELECT `obs_general`.`id` FROM `obs_general` WHERE `obs_general`.`planet_id` IN (%s)'
        )
        expected_params = [4]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_mults_planet_uc(self) -> None:
        "[test_search.py] construct_query_string: planet_id in upper case"
        selections = {'obs_general.planet_id': ['SATURN']}
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = (
            'SELECT `obs_general`.`id` FROM `obs_general` WHERE `obs_general`.`planet_id` IN (%s)'
        )
        expected_params = [4]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_mults_empty(self) -> None:
        "[test_search.py] construct_query_string: planet_id empty"
        selections: dict[str, Any] = {'obs_general.planet_id': []}
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general`'
        expected_params: list[Any] = []
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_mults_planet_bad(self) -> None:
        "[test_search.py] construct_query_string: planet_id unknown planet"
        selections = {'obs_general.planet_id': ['Jupiter', 'SaturnX']}
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = None
        expected_params = None
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_mults_planet_instrument_coiss(self) -> None:
        "[test_search.py] construct_query_string: two mults"
        selections = {'obs_general.planet_id': ['Saturn'], 'obs_general.instrument_id': ['COISS']}
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` WHERE (`obs_general`.`instrument_id` IN (%s)) AND (`obs_general`.`planet_id` IN (%s))'
        expected_params = [1, 4]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_mults_with_join(self) -> None:
        "[test_search.py] construct_query_string: obs_general and obs_instrument_coiss"
        selections = {
            'obs_general.planet_id': ['Saturn'],
            'obs_instrument_coiss.camera': ['Wide Angle'],
        }
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` LEFT JOIN `obs_instrument_coiss` ON `obs_general`.`id`=`obs_instrument_coiss`.`obs_general_id` WHERE (`obs_general`.`planet_id` IN (%s)) AND (`obs_instrument_coiss`.`camera` IN (%s))'
        expected_params = [4, 1]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_mults_with_3_table_join(self) -> None:
        "[test_search.py] construct_query_string: three tables"
        selections = {
            'obs_general.planet_id': ['Saturn'],
            'obs_instrument_coiss.camera': ['Narrow Angle'],
            'obs_mission_cassini.rev_no': ['00A', '00C'],
        }
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` LEFT JOIN `obs_instrument_coiss` ON `obs_general`.`id`=`obs_instrument_coiss`.`obs_general_id` LEFT JOIN `obs_mission_cassini` ON `obs_general`.`id`=`obs_mission_cassini`.`obs_general_id` WHERE (`obs_general`.`planet_id` IN (%s)) AND (`obs_instrument_coiss`.`camera` IN (%s)) AND (`obs_mission_cassini`.`rev_no` IN (%s,%s))'
        expected_params = [
            4,
            0,
            _mult_id('obs_mission_cassini.rev_no', '00A'),
            _mult_id('obs_mission_cassini.rev_no', '00C'),
        ]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_order_existing_table(self) -> None:
        "[test_search.py] construct_query_string: sort order already joined"
        selections = {
            'obs_general.observation_duration1': [20],
            'obs_general.observation_duration2': [None],
        }
        extras = {'order': (['obs_general.time1'], [False])}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` WHERE `obs_general`.`observation_duration` >= %s ORDER BY `obs_general`.`time1` ASC'
        expected_params = [20]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_order_existing_table_2(self) -> None:
        "[test_search.py] construct_query_string: sort order already joined #2"
        selections = {
            'obs_general.observation_duration1': [20],
            'obs_general.observation_duration2': [None],
            'obs_pds.bundle_id': ['COISS'],
        }
        extras = {
            'qtypes': {'obs_pds.bundle_id': ['begins']},
            'order': (['obs_pds.data_set_id'], [True]),
        }
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` LEFT JOIN `obs_pds` ON `obs_general`.`id`=`obs_pds`.`obs_general_id` WHERE (`obs_general`.`observation_duration` >= %s) AND (`obs_pds`.`bundle_id` LIKE %s) ORDER BY `obs_pds`.`data_set_id` DESC'
        expected_params = [20, 'COISS%']
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_order_existing_table_multi(self) -> None:
        "[test_search.py] construct_query_string: complex sort order already joined"
        selections = {
            'obs_general.observation_duration1': [20],
            'obs_general.observation_duration2': [None],
        }
        extras = {'order': (['obs_general.time1', 'obs_general.time2'], [False, True])}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` WHERE `obs_general`.`observation_duration` >= %s ORDER BY `obs_general`.`time1` ASC,`obs_general`.`time2` DESC'
        expected_params = [20]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_order_new_table(self) -> None:
        "[test_search.py] construct_query_string: sort order not already joined"
        selections = {
            'obs_general.observation_duration1': [20],
            'obs_general.observation_duration2': [None],
        }
        extras = {'order': (['obs_pds.bundle_id'], [False])}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` LEFT JOIN `obs_pds` ON `obs_general`.`id`=`obs_pds`.`obs_general_id` WHERE `obs_general`.`observation_duration` >= %s ORDER BY `obs_pds`.`bundle_id` ASC'
        expected_params = [20]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_order_new_table_2(self) -> None:
        "[test_search.py] construct_query_string: sort order not already joined 2"
        selections = {
            'obs_general.observation_duration1': [20],
            'obs_general.observation_duration2': [None],
        }
        extras = {'order': (['obs_instrument_coiss.data_conversion_type'], [False])}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` LEFT JOIN `obs_instrument_coiss` ON `obs_general`.`id`=`obs_instrument_coiss`.`obs_general_id` LEFT JOIN `mult` AS `mult_obs_instrument_coiss_data_conversion_type` ON `mult_obs_instrument_coiss_data_conversion_type`.`field_id` = %s AND `mult_obs_instrument_coiss_data_conversion_type`.`id`=`obs_instrument_coiss`.`data_conversion_type` WHERE `obs_general`.`observation_duration` >= %s ORDER BY `mult_obs_instrument_coiss_data_conversion_type`.`label` ASC'
        expected_params = [mult_field_id('obs_instrument_coiss.data_conversion_type'), 20]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_order_bad(self) -> None:
        "[test_search.py] construct_query_string: sort order bad"
        selections = {
            'obs_general.observation_duration1': [20],
            'obs_general.observation_duration2': [None],
        }
        extras = {'order': (['obs_general.time3'], [False])}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        self.assertIsNone(sql)
        self.assertIsNone(params)

    def test__construct_query_string_mults_multigroup_target_single(self) -> None:
        "[test_search.py] construct_query_string: obs_general intended_target single"
        selections = {'obs_general.target_name': ['Saturn']}
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` WHERE EXISTS (SELECT 1 FROM `obs_general_target_name` WHERE `obs_general_target_name`.`obs_general_id`=`obs_general`.`id` AND `obs_general_target_name`.`mult_id` IN (%s))'
        expected_params = [_mult_id('obs_general.target_name', 'SATURN')]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_mults_multigroup_target_dual(self) -> None:
        "[test_search.py] construct_query_string: obs_general intended_target dual"
        selections = {'obs_general.target_name': ['Saturn', 'Jupiter']}
        extras: dict[str, Any] = {}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` WHERE EXISTS (SELECT 1 FROM `obs_general_target_name` WHERE `obs_general_target_name`.`obs_general_id`=`obs_general`.`id` AND `obs_general_target_name`.`mult_id` IN (%s,%s))'
        expected_params = [
            _mult_id('obs_general.target_name', 'SATURN'),
            _mult_id('obs_general.target_name', 'JUPITER'),
        ]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__construct_query_string_mults_multigroup_target_order(self) -> None:
        "[test_search.py] construct_query_string: obs_general intended_target sort"
        selections: dict[str, Any] = {}
        extras = {'order': (['obs_general.target_name'], [False])}
        sql, params = construct_query_string(selections, extras)
        print(sql)
        print(params)
        expected = 'SELECT `obs_general`.`id` FROM `obs_general` LEFT JOIN `mult` AS `mult_obs_general_target_name` ON `mult_obs_general_target_name`.`field_id` = %s AND `mult_obs_general_target_name`.`id`=JSON_EXTRACT(`obs_general`.`target_name`, "$[0]") ORDER BY `mult_obs_general_target_name`.`label` ASC'
        expected_params: list[Any] = [mult_field_id('obs_general.target_name')]
        print(expected)
        print(expected_params)
        self._assert_sql(sql, expected)
        self.assertEqual(params, expected_params)

    def test__results_sorted_by_a_mult_column_follow_its_labels_not_its_ranks(self) -> None:
        "[test_search.py] construct_query_string: a mult sort is by label text"
        # The planet field's ranks follow its pins (Venus, Earth, Mars, ...), which is
        # not the alphabetical order of its labels, so the two orders tell apart.
        planets = Mult.objects.filter(field_id=mult_field_id('obs_general.planet_id'))
        by_rank = [row.label for row in planets.order_by('disp_rank')]
        self.assertNotEqual(by_rank, sorted(by_rank, key=str.casefold))

        sql, params = construct_query_string({}, {'order': (['obs_general.planet_id'], [False])})
        assert sql is not None
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            ids = [row[0] for row in cursor.fetchall()]
        label_of = {row.id: row.label for row in planets}
        planet_of = dict(ObsGeneral.objects.filter(id__in=ids).values_list('id', 'planet_id'))
        labels = [label_of[planet_of[obs_id]] for obs_id in ids]
        self.assertGreater(len(set(labels)), 1)
        self.assertEqual(labels, sorted(labels, key=str.casefold))

    def test__the_server_runs_djangos_connection_at_read_committed(self) -> None:
        "[test_search.py] the search build's isolation level, as the server reports it"
        with connection.cursor() as cursor:
            self.assertEqual(transaction_isolation(cursor), 'READ-COMMITTED')

        #####################################################
        ######### set_user_search_number UNIT TESTS #########
        #####################################################

    def test__set_user_search_number_no_extras(self) -> None:
        "[test_search.py] set_user_search_number: no extras"
        selections = {'obs_pds.bundle_id': ['FRED']}
        extras: dict[str, Any] = {}
        num1 = set_user_search_number(selections, extras)
        extras = {'qtypes': {}, 'units': {}, 'order': ([], [])}
        num2 = set_user_search_number(selections, extras)
        self.assertEqual(num1, 1)
        self.assertEqual(num2, 1)

    def test__set_user_search_number_dead_qtype_str(self) -> None:
        "[test_search.py] set_user_search_number: dead qtype string"
        selections = {'obs_pds.bundle_id': ['FRED']}
        extras = {
            'qtypes': {'obs_pds.bundle_id': ['excludes']},
            'units': {},
            'order': (['obs_pds.bundle_id'], [False]),
        }
        num1 = set_user_search_number(selections, extras)
        extras = {
            'qtypes': {
                'obs_pds.bundle_id': ['excludes'],
                'obs_pds.data_set_id': ['matches'],
            },  # goes away
            'units': {},
            'order': (['obs_pds.bundle_id'], [False]),
        }
        num2 = set_user_search_number(selections, extras)
        self.assertEqual(num1, 1)
        self.assertEqual(num2, 1)

    def test__set_user_search_number_dead_qtype_num_1(self) -> None:
        "[test_search.py] set_user_search_number: dead qtype numeric 1"
        selections = {'obs_general.declination1': ['1']}
        extras = {
            'qtypes': {'obs_general.declination1': ['any']},
            'units': {'obs_general.declination1': ['degrees']},
            'order': (['obs_general.time1'], [False]),
        }
        num1 = set_user_search_number(selections, extras)
        extras = {
            'qtypes': {
                'obs_general.declination1': ['any'],
                'obs_general.right_asc1': ['only'],
            },  # goes away
            'units': {'obs_general.declination1': ['degrees']},
            'order': (['obs_general.time1'], [False]),
        }
        num2 = set_user_search_number(selections, extras)
        self.assertEqual(num1, 1)
        self.assertEqual(num2, 1)

    def test__set_user_search_number_dead_qtype_num_2(self) -> None:
        "[test_search.py] set_user_search_number: dead qtype numeric 2"
        selections = {'obs_general.declination2': ['1']}
        extras = {
            'qtypes': {'obs_general.declination1': ['any']},
            'units': {'obs_general.declination1': ['degrees']},
            'order': (['obs_general.time1'], [False]),
        }
        num1 = set_user_search_number(selections, extras)
        extras = {
            'qtypes': {
                'obs_general.declination1': ['any'],
                'obs_general.right_asc1': ['only'],
            },  # goes away
            'units': {'obs_general.declination1': ['degrees']},
            'order': (['obs_general.time1'], [False]),
        }
        num2 = set_user_search_number(selections, extras)
        self.assertEqual(num1, 1)
        self.assertEqual(num2, 1)

    def test__set_user_search_number_dead_unit_num_1(self) -> None:
        "[test_search.py] set_user_search_number: dead unit numeric 1"
        selections = {'obs_general.declination1': ['1']}
        extras = {
            'qtypes': {'obs_general.declination1': ['any']},
            'units': {'obs_general.declination1': ['degrees']},
            'order': (['obs_general.time1'], [False]),
        }
        num1 = set_user_search_number(selections, extras)
        extras = {
            'qtypes': {'obs_general.declination1': ['any']},
            'units': {
                'obs_general.declination1': ['degrees'],
                'obs_general.right_asc1': ['degrees'],
            },  # goes away
            'order': (['obs_general.time1'], [False]),
        }
        num2 = set_user_search_number(selections, extras)
        self.assertEqual(num1, 1)
        self.assertEqual(num2, 1)

    def test__set_user_search_number_dead_unit_num_2(self) -> None:
        "[test_search.py] set_user_search_number: dead unit numeric 2"
        selections = {'obs_general.declination2': ['1']}
        extras = {
            'qtypes': {'obs_general.declination1': ['any']},
            'units': {'obs_general.declination1': ['degrees']},
            'order': (['obs_general.time1'], [False]),
        }
        num1 = set_user_search_number(selections, extras)
        extras = {
            'qtypes': {'obs_general.declination1': ['any']},
            'units': {
                'obs_general.declination1': ['degrees'],
                'obs_general.right_asc1': ['degrees'],
            },  # goes away
            'order': (['obs_general.time1'], [False]),
        }
        num2 = set_user_search_number(selections, extras)
        self.assertEqual(num1, 1)
        self.assertEqual(num2, 1)

    def test__set_user_search_number_qtype_num_1(self) -> None:
        "[test_search.py] set_user_search_number: qtype numeric 1"
        # No qtype vs. used qtype means different search
        selections = {'obs_general.declination1': ['1']}
        extras = {
            'qtypes': {},
            'units': {'obs_general.declination1': ['degrees']},
            'order': (['obs_general.time1'], [False]),
        }
        num1 = set_user_search_number(selections, extras)
        extras = {
            'qtypes': {'obs_general.declination1': ['any']},
            'units': {'obs_general.declination1': ['degrees']},
            'order': (['obs_general.time1'], [False]),
        }
        num2 = set_user_search_number(selections, extras)
        self.assertEqual(num1, 1)
        self.assertEqual(num2, 2)

    def test__set_user_search_number_qtype_num_2(self) -> None:
        "[test_search.py] set_user_search_number: qtype numeric 2"
        # No qtype vs. used qtype means different search
        selections = {'obs_general.declination2': ['1']}
        extras = {
            'qtypes': {},
            'units': {'obs_general.declination1': ['degrees']},
            'order': (['obs_general.time1'], [False]),
        }
        num1 = set_user_search_number(selections, extras)
        extras = {
            'qtypes': {'obs_general.declination1': ['any']},
            'units': {'obs_general.declination1': ['degrees']},
            'order': (['obs_general.time1'], [False]),
        }
        num2 = set_user_search_number(selections, extras)
        self.assertEqual(num1, 1)
        self.assertEqual(num2, 2)

    def test__set_user_search_number_unit_num_1(self) -> None:
        "[test_search.py] set_user_search_number: unit numeric 1"
        # No units vs. used units means different search
        selections = {'obs_general.declination1': ['1']}
        extras = {
            'qtypes': {'obs_general.declination1': ['any']},
            'units': {},
            'order': (['obs_general.time1'], [False]),
        }
        num1 = set_user_search_number(selections, extras)
        extras = {
            'qtypes': {'obs_general.declination1': ['any']},
            'units': {'obs_general.declination1': ['degrees']},
            'order': (['obs_general.time1'], [False]),
        }
        num2 = set_user_search_number(selections, extras)
        self.assertEqual(num1, 1)
        self.assertEqual(num2, 2)

    def test__set_user_search_number_unit_num_2(self) -> None:
        "[test_search.py] set_user_search_number: unit numeric 2"
        # No units vs. used units means different search
        selections = {'obs_general.declination2': ['1']}
        extras = {
            'qtypes': {'obs_general.declination1': ['any']},
            'units': {},
            'order': (['obs_general.time1'], [False]),
        }
        num1 = set_user_search_number(selections, extras)
        extras = {
            'qtypes': {'obs_general.declination1': ['any']},
            'units': {'obs_general.declination1': ['degrees']},
            'order': (['obs_general.time1'], [False]),
        }
        num2 = set_user_search_number(selections, extras)
        self.assertEqual(num1, 1)
        self.assertEqual(num2, 2)
